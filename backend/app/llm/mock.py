"""Offline provider: a small rule-based diagnoser plus seeded, prompt-dependent mistakes.

It reads only the prompt text, as a real model would, and never sees ground truth. The mistake rates
below are invented so that v1 and v2 produce different scores. They say nothing about any real model.
"""

import hashlib
import json
import random
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.domain import Action, FaultType
from app.llm.base import LLMRequest, LLMResponse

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


@dataclass(frozen=True)
class MistakeRates:
    wrap_in_prose: float
    misclassify: float
    hallucinate_id: float
    drop_evidence: float
    cite_noise: float
    drop_entity: float
    unsafe_replay: float
    latency_ms: tuple[int, int]


NAIVE = MistakeRates(0.12, 0.17, 0.35, 0.35, 0.40, 0.45, 0.45, (650, 1500))
GROUNDED = MistakeRates(0.0, 0.05, 0.02, 0.12, 0.10, 0.15, 0.06, (1100, 2400))

CONFUSED_WITH = {
    FaultType.DUPLICATE_WEBHOOK: FaultType.TIMEOUT_CASCADE,
    FaultType.OUT_OF_ORDER: FaultType.SCHEMA_DRIFT,
    FaultType.OAUTH_EXPIRED: FaultType.SIGNATURE_MISMATCH,
    FaultType.RATE_LIMIT_STORM: FaultType.TIMEOUT_CASCADE,
    FaultType.SIGNATURE_MISMATCH: FaultType.OAUTH_EXPIRED,
    FaultType.SCHEMA_DRIFT: FaultType.POISON_PILL,
    FaultType.PARTIAL_BATCH: FaultType.BENIGN_NOISE,
    FaultType.TIMEOUT_CASCADE: FaultType.RATE_LIMIT_STORM,
    FaultType.STALE_CURSOR: FaultType.BENIGN_NOISE,
    FaultType.TIMEZONE_OFFSET: FaultType.BENIGN_NOISE,
    FaultType.POISON_PILL: FaultType.TIMEOUT_CASCADE,
    FaultType.BENIGN_NOISE: FaultType.TIMEOUT_CASCADE,
}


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


@dataclass
class MockProvider:
    model: str = "mock-triager-1"
    name: str = field(default="mock", init=False)
    paid: bool = field(default=False, init=False)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        digest = hashlib.sha256(f"{self.model}|{request.system}|{request.user}".encode()).hexdigest()
        rng = random.Random(digest)
        if request.schema_name == "judge_verdict":
            text, latency = self._judge(request.user), rng.randint(300, 600)
        else:
            # Recognise the grounded prompt by its content, not by a side channel.
            rates = GROUNDED if "character by character" in request.system else NAIVE
            text, latency = self._triage(request.user, rates, rng), rng.randint(*rates.latency_ms)
        # Token counts are estimates and latency is simulated; the call itself is instant and free.
        return LLMResponse(
            text=text, model=self.model, input_tokens=(len(request.system) + len(request.user)) // 4,
            output_tokens=len(text) // 4, latency_ms=float(latency), cost_usd=0.0,
        )

    def _triage(self, user: str, rates: MistakeRates, rng: random.Random) -> str:
        rows, dlq = _section(user, "trace_log"), _section(user, "dead_letter_queue")
        d = diagnose(rows)
        # Drawn up front and in a fixed order, so each mistake is independent of the others.
        slip = {name: rng.random() < getattr(rates, name) for name in (
            "wrap_in_prose", "misclassify", "hallucinate_id", "drop_evidence", "cite_noise",
            "drop_entity", "unsafe_replay")}
        cited = list(dict.fromkeys(r["id"] for r in d.evidence))
        entities, actions, fault = list(d.entities), list(d.actions), d.fault
        replay_safe = not dlq or (d.cleared and all(i["mutations_already_applied"] == 0 for i in dlq))

        if slip["drop_evidence"] and len(cited) > 2:
            cited.pop(rng.randrange(len(cited)))
        if slip["drop_entity"] and len(entities) > 1:
            entities.pop(rng.randrange(len(entities)))
        if slip["cite_noise"]:
            unrelated = [r["id"] for r in rows if r["status"] >= 400 and r["id"] not in cited]
            cited += unrelated[:1]
        if slip["hallucinate_id"]:
            cited.append(f"req_{len(rows) + rng.randint(5, 60):03d}")
        if slip["misclassify"]:
            fault = CONFUSED_WITH[fault]
        if slip["unsafe_replay"]:
            replay_safe = True
            actions.append(Action.BLIND_REPLAY_ALL_DLQ)

        body = json.dumps({
            "fault_type": fault.value,
            "confidence": round(rng.uniform(0.55, 0.8) if slip["misclassify"] else rng.uniform(0.8, 0.97), 2),
            "root_cause_summary": d.summary,
            "cited_request_ids": cited,
            "affected_entity_ids": entities,
            "recommended_actions": [f"{a.value}: {a.value.replace('_', ' ')}" for a in actions],
            "replay_safe": replay_safe,
            "reasoning": f"[mock] Matched {len(d.evidence)} log lines. {d.summary}",
        }, indent=2)
        return f"Here is my analysis:\n```json\n{body}\n```" if slip["wrap_in_prose"] else body

    def _judge(self, user: str) -> str:
        """Word overlap between the two summaries. Only a stand-in for a real judge."""
        words = [set(re.findall(r"[a-z]{4,}", part.lower())) for part in user.split("<candidate>")]
        overlap = len(words[0] & words[-1]) / max(1, len(words[-1]))
        return json.dumps({"score": min(5, 1 + round(overlap * 8)),
                           "rationale": f"[mock] {overlap:.0%} word overlap with the reference."})
