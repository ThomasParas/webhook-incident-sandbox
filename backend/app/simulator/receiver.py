"""The simulated webhook receiver.

`deliver` is a pure function and the only place that decides what happens to a delivery. Dry-run,
real replay and the ground-truth `replay_safe` label all call it, so they cannot disagree.
"""

import hashlib
import hmac
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

SIGNATURE_HEADER = "X-Acme-Signature"


class Outcome(StrEnum):
    WOULD_SUCCEED = "would_succeed"
    WOULD_DUPLICATE = "would_duplicate"
    WOULD_FAIL_VALIDATION = "would_fail_validation"


class ReceiverConfig(BaseModel):
    """The receiver's current behaviour, including whatever the incident left broken."""

    signing_secret: str
    required_fields: dict[str, list[str]] = Field(default_factory=dict)
    # When set, order.shipped is rejected unless its order is in this list.
    known_orders: list[str] | None = None
    oauth_token_expired: bool = False
    # Max deliveries accepted per replay batch before the upstream answers 429.
    quota_per_batch: int | None = None
    # The timezone bug: the daily window opens this many hours after UTC midnight.
    window_offset_hours: int | None = None
    # A cause that is still present and that the rules above do not model. Every delivery fails with it.
    still_failing: str | None = None


@dataclass(frozen=True)
class Delivery:
    event_type: str
    event_id: str
    raw_body: bytes
    headers: Mapping[str, str]


@dataclass(frozen=True)
class Verdict:
    outcome: Outcome
    reason: str
    detail: str
    # Mutations this delivery would newly apply, and those the ledger already holds.
    new_keys: tuple[str, ...] = ()
    duplicate_keys: tuple[str, ...] = ()


@dataclass
class ReplayBatch:
    """Mutable state threaded through one batch: keys applied so far and quota used."""

    applied: set[str] = field(default_factory=set)
    accepted: int = 0


def canonical_json(body: Any) -> bytes:
    return json.dumps(body, separators=(",", ":"), sort_keys=True).encode()


def sign(secret: str, raw_body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()


def idempotency_keys(event_id: str, body: Any) -> tuple[str, ...]:
    """One key per mutation. A batch carries one mutation per item, so it gets one key per item."""
    data = body.get("data") if isinstance(body, dict) else None
    items = data.get("items") if isinstance(data, dict) else None
    if isinstance(items, list) and items:
        return tuple(dict.fromkeys(f"idem_{event_id}:{item['order_id']}" for item in items))
    return (f"idem_{event_id}",)


def _reject(reason: str, detail: str) -> Verdict:
    return Verdict(Outcome.WOULD_FAIL_VALIDATION, reason, detail)


def deliver(delivery: Delivery, config: ReceiverConfig, batch: ReplayBatch) -> Verdict:
    """Decide the fate of one delivery and record its effects in `batch`."""
    if config.still_failing is not None:
        return _reject("still_failing", config.still_failing)
    if config.quota_per_batch is not None and batch.accepted >= config.quota_per_batch:
        return _reject("rate_limited", f"Upstream accepts {config.quota_per_batch} deliveries per window.")
    if config.oauth_token_expired:
        return _reject("auth_expired", "The stored OAuth access token is still expired.")

    expected = sign(config.signing_secret, delivery.raw_body)
    if not hmac.compare_digest(expected, delivery.headers.get(SIGNATURE_HEADER, "")):
        return _reject("signature_mismatch", "HMAC-SHA256 does not match the receiver's current secret.")

    try:
        body = json.loads(delivery.raw_body.decode("utf-8"))
    except UnicodeDecodeError as exc:
        return _reject("malformed_payload", f"Body is not valid UTF-8 at byte {exc.start}.")
    except json.JSONDecodeError as exc:
        return _reject("malformed_payload", f"Body is not valid JSON: {exc.msg} at char {exc.pos}.")
    if not isinstance(body, dict) or not isinstance(body.get("data"), dict):
        return _reject("malformed_payload", "Body has no data object.")
    data: dict[str, Any] = body["data"]

    missing = [f for f in config.required_fields.get(delivery.event_type, []) if f not in data]
    if missing:
        return _reject("schema_invalid", f"Missing required fields: {', '.join(missing)}.")

    if config.window_offset_hours is not None:
        occurred = datetime.fromisoformat(body["occurred_at"]).astimezone(UTC)
        opens = datetime(occurred.year, occurred.month, occurred.day, tzinfo=UTC) + timedelta(
            hours=config.window_offset_hours
        )
        if occurred < opens:
            return _reject("outside_window", f"Filter window opens at {opens.isoformat()}.")

    if config.known_orders is not None and delivery.event_type == "order.shipped":
        if data.get("order_id") not in config.known_orders:
            return _reject("missing_dependency", f"Order {data.get('order_id')} does not exist yet.")

    keys = idempotency_keys(delivery.event_id, body)
    new = tuple(k for k in keys if k not in batch.applied)
    seen = tuple(k for k in keys if k in batch.applied)
    batch.applied.update(new)
    batch.accepted += 1
    if seen:
        detail = f"Already applied: {len(seen)} of {len(keys)}."
        return Verdict(Outcome.WOULD_DUPLICATE, "already_applied", detail, new, seen)
    return Verdict(Outcome.WOULD_SUCCEED, "ok", f"New changes to apply: {len(new)}.", new)


def simulate(
    deliveries: Iterable[Delivery], config: ReceiverConfig, applied: Iterable[str]
) -> list[Verdict]:
    """Run deliveries in order against a copy of the ledger. Changes nothing outside this call."""
    batch = ReplayBatch(applied=set(applied))
    return [deliver(d, config, batch) for d in deliveries]
