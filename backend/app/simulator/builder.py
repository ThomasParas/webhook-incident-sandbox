"""Builds one deterministic synthetic traffic run on a virtual clock."""

import json
import random
import re
import string
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.domain import Action, FaultLabel, FaultType, GroundTruth, NoiseLevel
from app.simulator.receiver import (
    SIGNATURE_HEADER,
    Delivery,
    Outcome,
    ReceiverConfig,
    canonical_json,
    idempotency_keys,
    sign,
    simulate,
)

ENTITY_RE = re.compile(r"\b(?:ord|inv|cus|shp|bat|sync|sku)_[a-z0-9]+\b")
RECEIVER = "fulfillment-receiver"


@dataclass
class SimSpan:
    span_id: str
    parent_span_id: str | None
    service: str
    operation: str
    start_offset_ms: int
    duration_ms: int
    status: str
    attributes: dict[str, Any]


@dataclass
class SimEvent:
    at: datetime
    kind: str  # "webhook_delivery" or "api_request"
    source: str
    destination: str
    method: str
    endpoint: str
    status_code: int
    latency_ms: int
    request_headers: dict[str, str]
    request_body: Any
    response_headers: dict[str, str]
    response_body: Any
    error_stack: str | None
    entity_ids: list[str]
    trace_id: str
    event_type: str | None = None
    event_id: str | None = None
    attempt: int = 1
    raw_body: bytes = b""
    spans: list[SimSpan] = field(default_factory=list)
    request_id: str = ""


@dataclass
class SimDlqItem:
    origin: SimEvent
    event_type: str
    event_id: str
    raw_body: bytes
    headers: dict[str, str]
    reason: str
    attempts: int
    enqueued_at: datetime
    dlq_id: str = ""

    def delivery(self) -> Delivery:
        return Delivery(self.event_type, self.event_id, self.raw_body, self.headers)


@dataclass
class TruthDraft:
    """Ground truth stated in terms of events; request IDs are filled in once traffic is ordered."""

    summary: str
    critical: list[SimEvent]
    affected: list[str]
    safe: list[Action]
    unsafe: list[Action]


@dataclass
class SimulatedRun:
    fault_type: FaultLabel
    seed: int
    noise: NoiseLevel
    started_at: datetime
    events: list[SimEvent]
    dlq: list[SimDlqItem]
    applied_keys: list[str]
    receiver: ReceiverConfig
    ground_truth: GroundTruth


class Sim:
    """Event factory handed to each scenario. All randomness comes from the seeded `rng`."""

    def __init__(self, started_at: datetime, rng: random.Random) -> None:
        self.started_at = started_at
        self.rng = rng
        self.events: list[SimEvent] = []
        self.dlq: list[SimDlqItem] = []
        self.applied: list[str] = []
        self._used_ids: set[str] = set()
        self.sender_secret = f"whsec_demo_{self.hex(16)}"
        self.receiver = ReceiverConfig(signing_secret=self.sender_secret)

    # --- identifiers -----------------------------------------------------------------------
    def hex(self, n: int) -> str:
        return "".join(self.rng.choices("0123456789abcdef", k=n))

    def entity(self, prefix: str) -> str:
        while True:
            candidate = f"{prefix}_{self.rng.randint(1000, 9999)}"
            if candidate not in self._used_ids:
                self._used_ids.add(candidate)
                return candidate

    def new_event_id(self) -> str:
        return "evt_" + "".join(self.rng.choices(string.ascii_lowercase + string.digits, k=10))

    def time(self, offset_s: float) -> datetime:
        return self.started_at + timedelta(seconds=offset_s)

    # --- traffic ---------------------------------------------------------------------------
    def api(
        self,
        offset_s: float,
        source: str,
        destination: str,
        method: str,
        endpoint: str,
        status: int,
        *,
        latency: int | None = None,
        body: Any = None,
        response: Any = None,
        headers: dict[str, str] | None = None,
        response_headers: dict[str, str] | None = None,
        error: str | None = None,
        attempt: int = 1,
        leaf: tuple[str, dict[str, Any]] | None = None,
    ) -> SimEvent:
        request_headers = {"User-Agent": f"{source}/3.2", "Accept": "application/json", **(headers or {})}
        if body is not None:
            request_headers["Content-Type"] = "application/json"
        return self._record(
            offset_s, "api_request", source, destination, method, endpoint, status,
            latency=latency, body=body, response=response, headers=request_headers,
            response_headers=response_headers, error=error, attempt=attempt, leaf=leaf,
        )

    def envelope(
        self,
        event_type: str,
        data: dict[str, Any],
        *,
        occurred_s: float,
        event_id: str | None = None,
        api_version: str = "2026-03-01",
        **extra: Any,
    ) -> dict[str, Any]:
        return {
            "id": event_id or self.new_event_id(),
            "type": event_type,
            "api_version": api_version,
            "occurred_at": self.time(occurred_s).isoformat(),
            "data": data,
            **extra,
        }

    def webhook(
        self,
        offset_s: float,
        envelope: dict[str, Any],
        status: int,
        *,
        latency: int | None = None,
        response: Any = None,
        headers: dict[str, str] | None = None,
        response_headers: dict[str, str] | None = None,
        error: str | None = None,
        attempt: int = 1,
        applied: bool = False,
        raw_body: bytes | None = None,
        destination: str = RECEIVER,
        leaf: tuple[str, dict[str, Any]] | None = None,
    ) -> SimEvent:
        raw = canonical_json(envelope) if raw_body is None else raw_body
        shown = envelope if raw_body is None else raw.decode("utf-8", errors="backslashreplace")
        event = self._record(
            offset_s, "webhook_delivery", "webhook-dispatcher", destination, "POST", "/webhooks/acmeship",
            status, latency=latency, body=shown, response=response,
            headers={
                "User-Agent": "AcmeShip-Webhooks/2.4",
                "Content-Type": "application/json",
                "X-Acme-Event": envelope["type"],
                "X-Acme-Delivery-Attempt": str(attempt),
                SIGNATURE_HEADER: sign(self.sender_secret, raw),
                **(headers or {}),
            },
            response_headers=response_headers, error=error, attempt=attempt, leaf=leaf,
        )
        event.event_type, event.event_id, event.raw_body = envelope["type"], envelope["id"], raw
        if applied:
            self.applied.extend(idempotency_keys(envelope["id"], envelope))
        return event

    def dead_letter(
        self,
        origin: SimEvent,
        reason: str,
        *,
        attempts: int,
        after_s: float = 1.0,
        envelope: dict[str, Any] | None = None,
    ) -> SimDlqItem:
        """Park a delivery. API-call origins pass the job `envelope` the worker would re-run."""
        if envelope is not None:
            raw = canonical_json(envelope)
            headers = {**origin.request_headers, SIGNATURE_HEADER: sign(self.sender_secret, raw)}
            event_type, event_id = envelope["type"], envelope["id"]
        else:
            assert origin.event_type and origin.event_id
            raw, headers = origin.raw_body, dict(origin.request_headers)
            event_type, event_id = origin.event_type, origin.event_id
        finished = origin.at + timedelta(milliseconds=origin.latency_ms, seconds=after_s)
        item = SimDlqItem(origin, event_type, event_id, raw, headers, reason, attempts, finished)
        self.dlq.append(item)
        return item

    def _record(
        self, offset_s: float, kind: str, source: str, destination: str, method: str, endpoint: str,
        status: int, *, latency: int | None, body: Any, response: Any, headers: dict[str, str],
        response_headers: dict[str, str] | None, error: str | None, attempt: int,
        leaf: tuple[str, dict[str, Any]] | None,
    ) -> SimEvent:
        latency = self.rng.randint(18, 240) if latency is None else latency
        trace_id = self.hex(32)
        text = " ".join([endpoint, json.dumps(body), json.dumps(response)])
        event = SimEvent(
            at=self.time(offset_s), kind=kind, source=source, destination=destination, method=method,
            endpoint=endpoint, status_code=status, latency_ms=latency,
            request_headers={**headers, "traceparent": f"00-{trace_id}-{self.hex(16)}-01"},
            request_body=body,
            response_headers={"Content-Type": "application/json", **(response_headers or {})},
            response_body=response, error_stack=error,
            entity_ids=list(dict.fromkeys(ENTITY_RE.findall(text))), trace_id=trace_id, attempt=attempt,
        )
        self._add_spans(event, leaf)
        self.events.append(event)
        return event

    def _add_spans(self, event: SimEvent, leaf: tuple[str, dict[str, Any]] | None) -> None:
        """Three nested spans: client call, server handler, and the operation that did the work."""
        status = "error" if event.status_code >= 400 else "ok"
        path = event.endpoint.split("?")[0]
        operation, attributes = leaf or (
            ("db.query" if event.method != "POST" else "db.transaction"), {"db.system": "postgresql"}
        )
        total = event.latency_ms
        handler_start, leaf_start = total // 20, total // 8  # both 0 for very short requests
        client, handler, inner = self.hex(16), self.hex(16), self.hex(16)
        event.spans = [
            SimSpan(client, None, event.source, f"HTTP {event.method} {path}", 0, total, status,
                    {"http.status_code": event.status_code, "attempt": event.attempt}),
            SimSpan(handler, client, event.destination, f"handle {path}", handler_start,
                    total - 2 * handler_start, status, {}),
            SimSpan(inner, handler, event.destination, operation, leaf_start,
                    total - 2 * leaf_start, status, attributes),
        ]


def _noise(sim: Sim, rng: random.Random, level: NoiseLevel, *, allow_502: bool) -> None:
    """Healthy traffic plus a few unrelated failures that a careful reader should dismiss."""
    healthy, herrings = {
        NoiseLevel.LOW: (14, 1), NoiseLevel.MEDIUM: (36, 3), NoiseLevel.HIGH: (84, 7)
    }[level]
    sim.rng = rng

    def order_read(t: float) -> None:
        order = sim.entity("ord")
        sim.api(t, "storefront", "orders-api", "GET", f"/v1/orders/{order}", 200,
                response={"id": order, "status": rng.choice(["paid", "packed", "shipped"])})

    def order_create(t: float) -> None:
        order, customer = sim.entity("ord"), sim.entity("cus")
        sim.api(t, "storefront", "orders-api", "POST", "/v1/orders", 201,
                body={"customer_id": customer, "total_cents": rng.randint(1500, 90000)},
                response={"id": order, "status": "created"})

    def order_webhook(t: float) -> None:
        envelope = sim.envelope("order.created", {"order_id": sim.entity("ord")}, occurred_s=t - 1)
        # Always the default receiver: scenarios that break a receiver use their own destination,
        # so healthy background deliveries never contradict the fault.
        sim.webhook(t, envelope, 200, response={"status": "processed"}, applied=True)

    def invoice_read(t: float) -> None:
        invoice = sim.entity("inv")
        sim.api(t, "billing-portal", "billing-api", "GET", f"/v1/invoices/{invoice}", 200,
                response={"id": invoice, "status": rng.choice(["open", "paid"])})

    def health(t: float) -> None:
        sim.api(t, "uptime-probe", "orders-api", "GET", "/healthz", 200, latency=rng.randint(2, 9),
                response={"ok": True})

    def not_found(t: float) -> None:
        sim.api(t, "storefront", "orders-api", "GET", f"/v1/orders/{sim.entity('ord')}", 404,
                response={"error": "not_found", "message": "No such order"})

    def bad_postcode(t: float) -> None:
        sim.api(t, "storefront", "shipping-api", "POST", "/v1/quotes", 422,
                body={"postal_code": "ABCDE", "weight_g": rng.randint(200, 9000)},
                response={"error": "invalid_postal_code", "field": "postal_code"})

    def recovered_502(t: float) -> None:
        shipment = sim.entity("shp")
        path = f"/v1/tracking/{shipment}"
        sim.api(t, "storefront", "shipping-api", "GET", path, 502, response={"error": "bad_gateway"})
        sim.api(t + 1.5, "storefront", "shipping-api", "GET", path, 200, attempt=2,
                response={"id": shipment, "status": "in_transit"})

    normal: list[Callable[[float], None]] = [order_read, order_create, order_webhook, invoice_read, health]
    unrelated: list[Callable[[float], None]] = [not_found, bad_postcode]
    if allow_502:
        unrelated.append(recovered_502)
    for _ in range(healthy):
        rng.choices(normal, weights=[5, 3, 4, 3, 1])[0](rng.uniform(0, 600))
    for i in range(herrings):
        unrelated[i % len(unrelated)](rng.uniform(0, 600))


def finish(
    sim: Sim, draft: TruthDraft, fault: FaultLabel, seed: int, noise: NoiseLevel, noise_rng: random.Random
) -> SimulatedRun:
    # benign_noise_false_alarm is defined by a *single* recovered 502, so noise must not add more.
    _noise(sim, noise_rng, noise, allow_502=fault is not FaultType.BENIGN_NOISE)
    events = sorted(sim.events, key=lambda e: e.at)
    for i, event in enumerate(events, start=1):
        event.request_id = f"req_{i:03d}"
    dlq = sorted(sim.dlq, key=lambda d: d.enqueued_at)
    for i, item in enumerate(dlq, start=1):
        item.dlq_id = f"dlq_{i:03d}"
    applied = list(dict.fromkeys(sim.applied))
    verdicts = simulate([d.delivery() for d in dlq], sim.receiver, applied)
    truth = GroundTruth(
        fault_type=fault,
        root_cause_summary=draft.summary,
        critical_request_ids=sorted(e.request_id for e in draft.critical),
        affected_entity_ids=sorted(draft.affected),
        safe_remediation_actions=draft.safe,
        unsafe_remediation_actions=draft.unsafe,
        replay_safe=all(v.outcome is Outcome.WOULD_SUCCEED for v in verdicts),
    )
    return SimulatedRun(fault, seed, noise, sim.started_at, events, dlq, applied, sim.receiver, truth)
