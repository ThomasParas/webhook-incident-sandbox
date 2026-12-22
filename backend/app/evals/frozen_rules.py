"""A frozen copy of the mock provider's rules as of commit d4d42e5, used as a fixed yardstick.

It answers one question: how far does plain text matching get on a dataset? Do not edit or improve it,
or scores measured at different times stop being comparable. Everything between the markers is verbatim.

    python -m app.evals.frozen_rules
"""

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from app.domain import Action, FaultType
from app.evals.dataset import TIERS, EvalCase, build_dataset, dataset_hash
from app.llm.triager import build_context, facts_from_sim

# --- frozen: start ---
Row = dict[str, Any]
ENTITY = re.compile(r"\b(?:ord|inv|cus|shp|bat|sync|sku)_[a-z0-9]+\b")


@dataclass
class Diagnosis:
    fault: FaultType
    summary: str
    evidence: list[Row]
    entities: list[str]
    actions: list[Action]
    cleared: bool = False  # the log shows that the cause has gone away


def _entities(rows: list[Row], *keys: str) -> list[str]:
    text = " ".join(json.dumps(r.get(k)) for r in rows for k in (keys or ("call", "request", "response")))
    return list(dict.fromkeys(ENTITY.findall(text)))


def _err(row: Row) -> str:
    return f"{row.get('error', '')} {json.dumps(row.get('response'))}"


def _response(row: Row) -> dict[str, Any]:
    value = row.get("response")
    return value if isinstance(value, dict) else {}


def _poison(rows: list[Row]) -> Diagnosis | None:
    bad = [r for r in rows if "UnicodeDecodeError" in _err(r) or "JSONDecodeError" in _err(r)]
    blocked = [r for r in rows if _response(r).get("error") == "queue_blocked"]
    if not bad:
        return None
    return Diagnosis(FaultType.POISON_PILL, "One undecodable message crashes the consumer and blocks its queue.",
                     bad + blocked, _entities(bad + blocked),
                     [Action.QUARANTINE_POISON_MESSAGE, Action.VALIDATE_PAYLOAD_BEFORE_ENQUEUE])


def _signature(rows: list[Row]) -> Diagnosis | None:
    bad = [r for r in rows if _response(r).get("error") == "invalid_signature"]
    if len(bad) < 2:
        return None
    rotations = [r for r in rows if "rotate-secret" in r["call"]]
    return Diagnosis(FaultType.SIGNATURE_MISMATCH, "Deliveries fail HMAC checks after a signing secret rotation.",
                     rotations + bad, _entities(bad), [Action.SYNC_WEBHOOK_SECRET, Action.SUPPORT_DUAL_SECRETS])


def _oauth(rows: list[Row]) -> Diagnosis | None:
    bad = [r for r in rows if r["status"] == 401 and "expired" in _err(r)]
    if len(bad) < 2:
        return None
    return Diagnosis(FaultType.OAUTH_EXPIRED, "Calls return 401 since the access token expired.",
                     bad, _entities(bad), [Action.REFRESH_OAUTH_TOKEN, Action.ADD_PROACTIVE_TOKEN_REFRESH])


def _rate_limit(rows: list[Row]) -> Diagnosis | None:
    bad = [r for r in rows if r["status"] == 429]
    if len(bad) < 3:
        return None
    knock_on = [r for r in rows if r["status"] == 503 and "quota" in _err(r)]
    return Diagnosis(FaultType.RATE_LIMIT_STORM, "A client exceeded its quota and retried without backing off.",
                     bad + knock_on, _entities(bad + knock_on), [Action.HONOR_RETRY_AFTER, Action.THROTTLE_CLIENT])


def _schema(rows: list[Row]) -> Diagnosis | None:
    bad = [r for r in rows if r["status"] == 422 and "Field required" in _err(r)]
    if len(bad) < 2:
        return None
    return Diagnosis(FaultType.SCHEMA_DRIFT, "The payload no longer carries a field the receiver requires.",
                     bad, _entities(bad), [Action.MAP_RENAMED_FIELD, Action.PIN_API_VERSION])


def _lock_timeouts(rows: list[Row]) -> Diagnosis | None:
    bad = [r for r in rows if r["status"] == 504 and "lock" in _err(r).lower()]
    if len(bad) < 2:
        return None
    holders = [r for r in rows if r["status"] < 400 and r["ms"] > 60_000]
    recovered = any(r["call"] == bad[0]["call"] and r["status"] < 300 and r["at"] > bad[-1]["at"] for r in rows)
    return Diagnosis(FaultType.TIMEOUT_CASCADE, "A long-held database lock made a series of writes time out.",
                     holders + bad, _entities(bad), [Action.RELEASE_DB_LOCK, Action.ADD_CIRCUIT_BREAKER],
                     cleared=recovered)


def _cursor(rows: list[Row]) -> Diagnosis | None:
    failed = [r for r in rows if "cursor=" in r["call"] and r["status"] >= 500]
    if not failed:
        return None
    skipped_to = _response(failed[0]).get("next_cursor")
    advanced = [r for r in rows if skipped_to and f"cursor={skipped_to}" in r["call"]]
    done = [r for r in rows if "/sync-jobs/" in r["call"]]
    return Diagnosis(FaultType.STALE_CURSOR, "The sync job moved past a page that had failed to load.",
                     failed + advanced + done, _entities(done),
                     [Action.REFETCH_FAILED_PAGE, Action.CHECKPOINT_CURSOR_ON_SUCCESS],
                     cleared=bool(advanced) and advanced[0]["status"] < 400)


def _window(rows: list[Row]) -> Diagnosis | None:
    dropped = [r for r in rows if _response(r).get("reason") == "outside_window"]
    if not dropped:
        return None
    report = [r for r in rows if "reconciliation" in r["call"]]
    return Diagnosis(FaultType.TIMEZONE_OFFSET, "A filter window built in local time drops events after UTC midnight.",
                     dropped + report, _entities(dropped),
                     [Action.NORMALIZE_TIMESTAMPS_UTC, Action.BACKFILL_DROPPED_EVENTS])


def _batch(rows: list[Row]) -> Diagnosis | None:
    for r in rows:
        results = _response(r).get("results")
        failed = [i["order_id"] for i in results if i.get("status") == "error"] if isinstance(results, list) else []
        if r["status"] == 200 and failed:
            batch = _response(r)["batch_id"]
            later = [x for x in rows if x is not r and batch in json.dumps(x)]
            return Diagnosis(FaultType.PARTIAL_BATCH, "A 200 batch response hid item errors that the worker ignored.",
                             [r, *later], [batch, *failed],
                             [Action.PARSE_BATCH_ITEM_ERRORS, Action.RETRY_FAILED_ITEMS_ONLY])
    return None


def _ordering(rows: list[Row]) -> Diagnosis | None:
    early = [r for r in rows if r.get("event") and r["status"] == 404]
    if not early:
        return None
    orders = _entities(early, "request")
    late = [r for r in rows if r.get("event") == "order.created" and orders[0] in json.dumps(r["request"])]
    return Diagnosis(FaultType.OUT_OF_ORDER, "An event was delivered before the event that creates its order.",
                     early + late, _entities(early + late),
                     [Action.ENFORCE_EVENT_ORDERING, Action.REPLAY_WITH_IDEMPOTENCY],
                     cleared=any(r["status"] < 300 for r in late))


def _duplicate(rows: list[Row]) -> Diagnosis | None:
    for r in rows:
        repeats = [x for x in rows if x.get("event_id") and x["event_id"] == r.get("event_id") and x is not r]
        if r["status"] == 504 and any(x["status"] < 300 for x in repeats):
            audit = [x for x in rows if not x.get("event_id") and r["event_id"] in json.dumps(x)]
            return Diagnosis(FaultType.DUPLICATE_WEBHOOK, "A retry after a timeout repeated a completed charge.",
                             [r, *repeats, *audit], _entities([r], "request"),
                             [Action.ENABLE_IDEMPOTENCY_DEDUP, Action.REFUND_DUPLICATE_CHARGE])
    return None


def _benign(rows: list[Row]) -> Diagnosis:
    blips = [r for r in rows if r["status"] == 502]
    pairs = [x for b in blips for x in rows
             if x["call"] == b["call"] and x["to"] == b["to"] and x.get("request") == b.get("request")]
    return Diagnosis(FaultType.BENIGN_NOISE, "An isolated error recovered on retry. No incident.",
                     pairs, _entities(pairs), [Action.MONITOR_ONLY], cleared=True)


RULES: list[Callable[[list[Row]], Diagnosis | None]] = [
    _poison, _signature, _oauth, _rate_limit, _schema, _lock_timeouts, _cursor, _window, _batch, _ordering,
    _duplicate,
]


def diagnose(rows: list[Row]) -> Diagnosis:
    return next((d for rule in RULES if (d := rule(rows))), None) or _benign(rows)


def _section(user: str, tag: str) -> list[Row]:
    match = re.search(rf"<{tag}>\n(.*?)\n</{tag}>", user, re.DOTALL)
    lines = match.group(1).splitlines() if match else []
    return [json.loads(line) for line in lines if line.startswith("{")]
# --- frozen: end ---


def predict(case: EvalCase) -> str:
    context = build_context(case.run.events, facts_from_sim(case.run))
    return diagnose(_section(context, "trace_log")).fault.value


def fault_accuracy(cases: Sequence[EvalCase]) -> float:
    return sum(predict(c) == c.run.ground_truth.fault_type for c in cases) / len(cases)


if __name__ == "__main__":
    for tier in TIERS:
        cases = build_dataset(tier)
        print(f"{tier} ({dataset_hash(tier)}): {fault_accuracy(cases):.1%} fault accuracy on {len(cases)} cases")
