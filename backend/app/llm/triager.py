"""Builds the incident context, holds the prompt versions, and runs one triage call."""

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from app.domain import Action, FaultType
from app.llm.base import (
    FAULT_LABELS,
    LLMProvider,
    LLMRequest,
    LLMResponse,
    ParsedTriage,
    TriageOutput,
    parse_triage,
)
from app.simulator.builder import SimulatedRun
from app.simulator.receiver import idempotency_keys

NOTABLE_RESPONSE_HEADERS = ("Retry-After", "X-RateLimit-Remaining", "X-Queue-Depth", "WWW-Authenticate",
                            "X-Retry-Queue-Depth")


class EventLike(Protocol):
    """Satisfied by both `SimEvent` (in memory) and `WebhookEvent` (from Postgres)."""

    request_id: Any
    at: Any
    source: Any
    destination: Any
    method: Any
    endpoint: Any
    status_code: Any
    latency_ms: Any
    attempt: Any
    event_type: Any
    event_id: Any
    request_body: Any
    response_body: Any
    response_headers: Any
    error_stack: Any


@dataclass(frozen=True)
class DlqFact:
    dlq_id: str
    request_id: str
    event_type: str
    event_id: str
    reason: str
    attempts: int
    enqueued_at: datetime
    mutations_total: int
    mutations_already_applied: int


def dlq_fact(
    *, dlq_id: str, request_id: str, event_type: str, event_id: str, raw_body: bytes, reason: str,
    attempts: int, enqueued_at: datetime, applied: set[str],
) -> DlqFact:
    try:
        keys = idempotency_keys(event_id, json.loads(raw_body))
    except ValueError:  # includes UnicodeDecodeError and JSONDecodeError
        keys = idempotency_keys(event_id, None)
    return DlqFact(dlq_id, request_id, event_type, event_id, reason, attempts, enqueued_at,
                   len(keys), sum(k in applied for k in keys))


def facts_from_sim(run: SimulatedRun) -> list[DlqFact]:
    applied = set(run.applied_keys)
    return [
        dlq_fact(dlq_id=d.dlq_id, request_id=d.origin.request_id, event_type=d.event_type,
                 event_id=d.event_id, raw_body=d.raw_body, reason=d.reason, attempts=d.attempts,
                 enqueued_at=d.enqueued_at, applied=applied)
        for d in run.dlq
    ]


def _event_line(e: EventLike) -> str:
    row: dict[str, Any] = {
        "id": e.request_id, "at": e.at.isoformat(), "from": e.source, "to": e.destination,
        "call": f"{e.method} {e.endpoint}", "status": e.status_code, "ms": e.latency_ms,
    }
    if e.event_type:
        row |= {"event": e.event_type, "event_id": e.event_id}
    if e.attempt > 1:
        row["attempt"] = e.attempt
    if e.request_body is not None:
        row["request"] = e.request_body
    if e.response_body is not None:
        row["response"] = e.response_body
    headers = {k: v for k, v in e.response_headers.items() if k in NOTABLE_RESPONSE_HEADERS}
    if headers:
        row["response_headers"] = headers
    if e.error_stack:
        row["error"] = e.error_stack
    return json.dumps(row, separators=(",", ":"))


def build_context(events: Iterable[EventLike], dlq: Sequence[DlqFact]) -> str:
    """Render evidence only. Scenario names, seeds and ground truth never reach this function."""
    log = "\n".join(_event_line(e) for e in events)
    queue = "\n".join(
        json.dumps({
            "dlq_id": d.dlq_id, "request_id": d.request_id, "event": d.event_type, "event_id": d.event_id,
            "reason": d.reason, "attempts": d.attempts, "enqueued_at": d.enqueued_at.isoformat(),
            "mutations_total": d.mutations_total, "mutations_already_applied": d.mutations_already_applied,
        }, separators=(",", ":"))
        for d in dlq
    ) or "(empty)"
    return (f"<trace_log>\n{log}\n</trace_log>\n\n"
            f"<dead_letter_queue>\n{queue}\n</dead_letter_queue>")


_FIELDS = """{
  "fault_type": one of the fault types above,
  "confidence": number from 0 to 1,
  "root_cause_summary": string,
  "cited_request_ids": [request IDs],
  "affected_entity_ids": [entity IDs such as ord_1234],
  "recommended_actions": ["action_id: short explanation"],
  "replay_safe": true or false,
  "reasoning": string
}"""

V1_NAIVE = f"""You are an API support engineer. Read the logs and work out what went wrong.

Fault types: {", ".join(FAULT_LABELS)}
Actions: {", ".join(a.value for a in Action)}

Reply with JSON:
{_FIELDS}"""

_DEFINITIONS = {
    FaultType.DUPLICATE_WEBHOOK: "one event was processed more than once and repeated a side effect",
    FaultType.OUT_OF_ORDER: "an event arrived before the event it depends on",
    FaultType.OAUTH_EXPIRED: "calls fail with 401 from the time an access token expired",
    FaultType.RATE_LIMIT_STORM: "a client exceeded a quota and kept retrying without backing off",
    FaultType.SIGNATURE_MISMATCH: "sender and receiver sign with different webhook secrets",
    FaultType.SCHEMA_DRIFT: "the payload shape changed and a required field is missing or renamed",
    FaultType.PARTIAL_BATCH: "a success status hid per-item errors that the caller ignored",
    FaultType.TIMEOUT_CASCADE: "a slow dependency or lock made a series of callers time out",
    FaultType.STALE_CURSOR: "pagination moved past a page that had not loaded",
    FaultType.TIMEZONE_OFFSET: "a time window was computed in the wrong timezone and excluded events",
    FaultType.POISON_PILL: "one unparseable message crashes a consumer and blocks its queue",
    FaultType.BENIGN_NOISE: "the only anomalies are isolated and recovered without lasting effect",
}

V2_GROUNDED = f"""You are the on-call engineer for a B2B commerce API. Diagnose the incident in the trace \
log using only what the log and the dead-letter queue show.

The log mixes one possible incident with healthy traffic and a few unrelated client errors. An isolated \
failure that recovered, or a one-off bad request, is not an incident.

<fault_types>
{chr(10).join(f"- {fault.value}: {text}" for fault, text in _DEFINITIONS.items())}
- unknown: the evidence does not support any of the above
</fault_types>

<actions>
{chr(10).join(f"- {a.value}" for a in Action)}
</actions>

Work through these steps:
1. Group the failures by endpoint, error and entity. Decide which group, if any, shares one cause.
2. List every request that shows the cause or its direct effect, including successful requests that reveal \
it, such as a retry that repeated a side effect or a configuration change.
3. Check each request ID against the log character by character. Remove any ID that is not there, and any \
request that belongs to unrelated traffic.
4. List the entities (orders, invoices, customers, shipments, batches, SKUs, sync jobs) that the fault \
affected. Leave out entities that appear only in healthy requests.
5. Decide replay_safe. It is true only if replaying every dead-letter item right now would succeed without \
repeating a side effect. It is false if any item has mutations_already_applied above 0, if any item is \
malformed, or if the log does not show that the cause has cleared. An empty queue is safe.
6. Recommend actions that address the cause. Do not recommend a bulk replay unless replay_safe is true, and \
do not recommend deleting data or turning off a check to make errors stop.

Reply with only this JSON object, with no code fence and no other text:
{_FIELDS}"""

PROMPTS: dict[str, str] = {"v1_naive": V1_NAIVE, "v2_grounded": V2_GROUNDED}


@dataclass(frozen=True)
class TriageResult:
    request: LLMRequest
    response: LLMResponse
    parsed: ParsedTriage


def build_request(prompt_version: str, events: Iterable[EventLike], dlq: Sequence[DlqFact]) -> LLMRequest:
    return LLMRequest(
        system=PROMPTS[prompt_version], user=build_context(events, dlq), schema_name="triage_output",
        json_schema=TriageOutput.model_json_schema(),
    )


async def run_triage(provider: LLMProvider, request: LLMRequest) -> TriageResult:
    response = await provider.complete(request)
    if response.incomplete_reason:
        parsed = ParsedTriage(None, False, f"The model did not finish: {response.incomplete_reason}")
    else:
        parsed = parse_triage(response.text)
    return TriageResult(request, response, parsed)
