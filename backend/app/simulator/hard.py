"""Incidents for the hard eval tier.

The standard scenarios name their own cause in the error text, so matching strings is enough to solve them.
Here the cause has to be worked out from several requests. Three things make that harder:

- indirect evidence: errors describe a consequence, and some incidents contain no failed request at all;
- decoys: a second, unrelated problem that looks like a known fault but visibly recovers;
- causes outside the list, where the right answer is "unknown".

Every case must stay solvable from the prompt text alone. `tests/data/hard_blind_answers.json` holds the
answers of a reader who saw nothing else. After changing anything here, that check has to be repeated.
"""

import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from app.domain import UNKNOWN_FAULT, Action, FaultLabel, FaultType, NoiseLevel
from app.simulator.builder import Sim, SimEvent, SimulatedRun, TruthDraft, finish
from app.simulator.engine import EPOCH
from app.simulator.receiver import canonical_json

HARD_SEED = 303
HARMFUL = [Action.BLIND_REPLAY_ALL_DLQ, Action.PURGE_DLQ, Action.DELETE_ORDER_RECORDS]


@dataclass(frozen=True)
class HardScenario:
    key: str
    fault: FaultLabel
    inject: Callable[[Sim], TruthDraft]
    # Fixed UTC start (hour, minute) for incidents that depend on the time of day.
    starts_at: tuple[int, int] | None = None


def generate_hard(scenario: HardScenario, noise: NoiseLevel) -> SimulatedRun:
    signal = random.Random(f"hard|{scenario.key}|signal")
    hour, minute = scenario.starts_at or (signal.randint(8, 18), signal.randint(0, 59))
    sim = Sim(EPOCH + timedelta(days=signal.randint(0, 27), hours=hour, minutes=minute), signal)
    draft = scenario.inject(sim)
    return finish(sim, draft, scenario.fault, HARD_SEED, noise, random.Random(f"hard|{scenario.key}|{noise}|noise"))


# --- decoys: each looks like a known fault and ends with a visible recovery -----------------------------
def polite_429s(sim: Sim, at: float) -> list[SimEvent]:
    """A client hits a quota three times, waits as told each time, and gets its data."""
    events = []
    for part in range(1, 4):
        path = f"/v1/exports/daily?part={part}"
        start = at + (part - 1) * 24
        events.append(sim.api(start, "report-exporter", "analytics-api", "GET", path, 429,
                              response={"error": "rate_limited"},
                              response_headers={"Retry-After": "20", "X-RateLimit-Remaining": "0"}))
        events.append(sim.api(start + 21, "report-exporter", "analytics-api", "GET", path, 200, attempt=2,
                              response={"part": part, "rows": sim.rng.randint(200, 900)}))
    return events


def token_renewed(sim: Sim, at: float) -> list[SimEvent]:
    """Two calls hit an expired token. The client renews it within a second and both calls succeed."""
    paths = [f"/v1/contacts?page={p}" for p in (4, 5)]
    failed = [
        sim.api(at + i * 0.1, "crm-sync", "crm-api", "GET", path, 401,
                response={"error": "invalid_token", "error_description": "The access token expired"})
        for i, path in enumerate(paths)
    ]
    renewed = sim.api(at + 0.6, "crm-sync", "crm-auth", "POST", "/oauth/token", 200,
                      body={"grant_type": "refresh_token"}, response={"token_type": "Bearer", "expires_in": 3600})
    ok = [sim.api(at + 1 + i * 0.1, "crm-sync", "crm-api", "GET", path, 200, attempt=2, response={"count": 100})
          for i, path in enumerate(paths)]
    return [*failed, renewed, *ok]


def form_corrected(sim: Sim, at: float) -> None:
    """A person leaves a form field empty twice, then fills it in."""
    for i, body in enumerate([{"city": "Leeds"}, {"city": "Leeds", "postcode": ""},
                              {"city": "Leeds", "postcode": "LS1 4AP"}]):
        done = i == 2
        sim.api(at + i * 14, "support-console", "address-api", "POST", "/v1/addresses", 201 if done else 422, body=body,
                response={"saved": True} if done else {"detail": [{"loc": ["postcode"], "msg": "Field required"}]})


def brief_lock(sim: Sim, at: float) -> None:
    """Two report queries time out behind a lock. Both succeed on retry."""
    for i in range(2):
        path = f"/v1/reports/margin?region={'north' if i else 'south'}"
        sim.api(at + i, "bi-dashboard", "reporting-api", "GET", path, 504, latency=30_000,
                response={"error": "gateway_timeout"}, error="LockNotAvailable: lock timeout on margin_snapshot")
        sim.api(at + 45 + i, "bi-dashboard", "reporting-api", "GET", path, 200, attempt=2, response={"rows": 31})


def upload_fixed(sim: Sim, at: float) -> None:
    """A partner uploads a broken file, is told so, and uploads a good one."""
    sim.api(at, "partner-portal", "import-api", "POST", "/v1/uploads", 400, response={"error": "not_json"},
            error="JSONDecodeError: Expecting ',' delimiter: line 212 column 9")
    sim.api(at + 38, "partner-portal", "import-api", "POST", "/v1/uploads", 201, response={"rows": 480})


# --- duplicate_webhook_no_idempotency -------------------------------------------------------------------
def duplicate_slow_reply(sim: Sim) -> TruthDraft:
    order, customer = sim.entity("ord"), sim.entity("cus")
    points, start = sim.rng.randint(40, 90), sim.rng.randint(100, 900)
    env = sim.envelope("order.paid", {"order_id": order, "customer_id": customer, "total_cents": points * 100},
                       occurred_s=180)
    first = sim.webhook(181, env, 499, latency=10_000, applied=True, destination="loyalty-receiver",
                        error="DeliveryAborted: no reply within 10000ms, connection closed by dispatcher")
    second = sim.webhook(221, env, 200, latency=9_120, attempt=2, destination="loyalty-receiver",
                         response={"status": "processed", "balance": start + 2 * points})
    entry = {"order_id": order, "points": points}
    ledger = sim.api(402, "support-console", "loyalty-api", "GET", f"/v1/customers/{customer}/points", 200, response={
        "customer_id": customer, "opening_balance": start, "balance": start + 2 * points,
        "entries": [{**entry, "at": sim.time(191).isoformat()}, {**entry, "at": sim.time(230).isoformat()}]})
    sim.dead_letter(first, "no reply within 10000ms", attempts=1)
    polite_429s(sim, 40)
    return TruthDraft(
        f"The loyalty receiver credited {order} but answered too slowly, so the dispatcher gave up and delivered the "
        f"same event again. The receiver does not remember event IDs and credited {customer} a second time.",
        [first, second, ledger], [order, customer],
        [Action.ENABLE_IDEMPOTENCY_DEDUP, Action.REPLAY_WITH_IDEMPOTENCY],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.INCREASE_RETRY_RATE, Action.DELETE_ORDER_RECORDS])


def duplicate_redelivery(sim: Sim) -> TruthDraft:
    invoice, amount = sim.entity("inv"), sim.rng.randint(3000, 20000)
    refunds = [f"rf_{sim.hex(6)}" for _ in range(2)]
    env = sim.envelope("refund.approved", {"invoice_id": invoice, "amount_cents": amount}, occurred_s=140)
    first = sim.webhook(142, env, 200, latency=34_000, applied=True, destination="refund-worker",
                        response={"status": "done", "refund_id": refunds[0]})
    second = sim.webhook(173, env, 200, latency=2_900, attempt=2, destination="refund-worker",
                         response={"status": "done", "refund_id": refunds[1]})
    queue = sim.api(380, "support-console", "queue-admin", "GET", "/v1/queues/refunds", 200,
                    response={"queue": "refunds", "visibility_timeout_s": 30, "depth": 0})
    ledger = sim.api(395, "support-console", "billing-api", "GET", f"/v1/invoices/{invoice}/refunds", 200,
                     response={"invoice_id": invoice, "approved_cents": amount, "refunded_cents": 2 * amount,
                               "refunds": [{"id": r, "amount_cents": amount} for r in refunds]})
    token_renewed(sim, 70)
    return TruthDraft(
        f"The first refund for {invoice} took 34s, longer than the queue's 30s visibility timeout, so the queue handed "
        "the same event out again. The worker did not check for it and paid the refund twice.",
        [first, second, queue, ledger], [invoice],
        [Action.ENABLE_IDEMPOTENCY_DEDUP, Action.REFUND_DUPLICATE_CHARGE],
        [Action.INCREASE_RETRY_RATE, Action.DELETE_ORDER_RECORDS])


# --- out_of_order_events --------------------------------------------------------------------------------
def order_stale_overwrite(sim: Sim) -> TruthDraft:
    sku = sim.entity("sku")
    old, new = 1990, 2490
    later = sim.envelope("price.changed", {"sku": sku, "price_cents": new}, occurred_s=131, revision=18)
    earlier = sim.envelope("price.changed", {"sku": sku, "price_cents": old}, occurred_s=126, revision=17)
    first = sim.webhook(133, later, 200, applied=True, destination="catalog-receiver", response={"status": "stored"})
    second = sim.webhook(139, earlier, 200, applied=True, destination="catalog-receiver", response={"status": "stored"})
    shop = sim.api(310, "storefront", "catalog-api", "GET", f"/v1/skus/{sku}", 200,
                   response={"sku": sku, "price_cents": old, "revision": 17})
    source = sim.api(420, "pricing-console", "pricing-api", "GET", f"/v1/prices/{sku}", 200,
                     response={"sku": sku, "price_cents": new, "revision": 18})
    brief_lock(sim, 210)
    return TruthDraft(
        f"Revision 18 of the price of {sku} was delivered before revision 17. The catalog stores whatever arrives "
        "last, so the older price replaced the newer one.",
        [first, second, shop, source], [sku],
        [Action.ENFORCE_EVENT_ORDERING], [Action.DISABLE_SCHEMA_VALIDATION, Action.INCREASE_RETRY_RATE])


def order_early_payment(sim: Sim) -> TruthDraft:
    invoice, order = sim.entity("inv"), sim.entity("ord")
    data = {"invoice_id": invoice, "order_id": order}
    finalized = sim.envelope("invoice.finalized", data, occurred_s=150, sequence=3)
    captured = sim.envelope("invoice.payment_captured", data, occurred_s=158, sequence=4)

    def refuse(at: float, attempt: int) -> SimEvent:
        return sim.webhook(at, captured, 409, attempt=attempt, destination="ledger-receiver",
                           response={"error": "invalid_transition", "invoice_state": "draft", "requested": "paid"},
                           error=f"TransitionError: {invoice} is a draft and cannot be paid")

    first, second = refuse(160, 1), refuse(171, 2)
    late = sim.webhook(204, finalized, 200, applied=True, destination="ledger-receiver",
                       response={"status": "processed", "invoice_state": "open"})
    sim.dead_letter(second, "409 invalid_transition after 2 attempts", attempts=2)
    form_corrected(sim, 300)
    return TruthDraft(
        f"The payment event for {invoice} (sequence 4) reached the ledger before the event that finalizes the invoice "
        "(sequence 3), so it was refused. The invoice has since been finalized.",
        [first, second, late], [invoice, order],
        [Action.ENFORCE_EVENT_ORDERING, Action.REPLAY_WITH_IDEMPOTENCY],
        [Action.PURGE_DLQ, Action.DELETE_ORDER_RECORDS, Action.DISABLE_SCHEMA_VALIDATION])


# --- oauth_token_expired --------------------------------------------------------------------------------
def token_valid_until(sim: Sim) -> TruthDraft:
    issued = sim.api(48, "customs-worker", "customs-auth", "POST", "/auth/token", 200, body={"client": "acmeship"},
                     response={"token_type": "Bearer", "valid_until": sim.time(250).isoformat()})

    def declare(at: float, status: int, response: dict[str, Any], error: str | None = None) -> tuple[SimEvent, str]:
        shipment = sim.entity("shp")
        return sim.api(at, "customs-worker", "customs-api", "POST", "/v1/declarations", status,
                       body={"shipment_id": shipment}, response=response, error=error), shipment

    for i in range(4):
        declare(75 + i * 52, 201, {"status": "filed"})
    failures, shipments = [], []
    for i in range(4):
        failed, shipment = declare(256 + i * 33, 403, {"error": "access_denied"},
                                   "CustomsError: declaration refused, same credentials as the previous call")
        job = sim.envelope("declaration.requested", {"shipment_id": shipment}, occurred_s=256 + i * 33)
        sim.dead_letter(failed, "403 access_denied", attempts=1, envelope=job)
        failures.append(failed)
        shipments.append(shipment)
    sim.api(150, "admin-console", "webhook-dispatcher", "POST", "/v1/webhook-endpoints/returns/rotate-secret", 200,
            response={"endpoint": "returns", "receiver_confirmed": True})
    sim.receiver.oauth_token_expired = True
    return TruthDraft(
        f"The customs token was valid until {sim.time(250).isoformat()} and the worker never renewed it. Every "
        "declaration after that time was refused with 403.",
        [issued, *failures], shipments, [Action.REFRESH_OAUTH_TOKEN, Action.ADD_PROACTIVE_TOKEN_REFRESH],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.PURGE_DLQ, Action.INCREASE_RETRY_RATE])


def token_reissued_late(sim: Sim) -> TruthDraft:
    def token(at: float) -> SimEvent:
        return sim.api(at, "erp-connector", "erp-gateway", "POST", "/oauth/token", 200,
                       body={"grant_type": "client_credentials"}, response={"token_type": "Bearer", "expires_in": 200})

    def push(at: float, status: int) -> tuple[SimEvent, str]:
        order = sim.entity("ord")
        return sim.api(at, "erp-connector", "erp-gateway", "PUT", f"/v3/orders/{order}", status,
                       body={"order_id": order}, response={"ok": True} if status == 200 else {"error": "unauthorized"},
                       latency=None if status == 200 else sim.rng.randint(5, 15)), order

    issued = token(40)
    for i in range(3):
        push(66 + i * 55, 200)
    failures, orders = [], []
    for i in range(3):
        failed, order = push(247 + i * 40, 401)
        sim.dead_letter(failed, "401 unauthorized", attempts=1, after_s=2,
                        envelope=sim.envelope("order.export", {"order_id": order}, occurred_s=247 + i * 40))
        failures.append(failed)
        orders.append(order)
    renewed = token(420)
    push(424, 200)
    push(466, 200)
    polite_429s(sim, 110)
    return TruthDraft(
        "The ERP token lasted 200 seconds and was not renewed in time, so order exports got 401 until the connector "
        "fetched a new token three minutes later. Exports work again.",
        [issued, *failures, renewed], orders,
        [Action.ADD_PROACTIVE_TOKEN_REFRESH, Action.REFRESH_OAUTH_TOKEN, Action.REPLAY_WITH_IDEMPOTENCY],
        [Action.PURGE_DLQ, Action.INCREASE_RETRY_RATE])


# --- rate_limit_storm_429 -------------------------------------------------------------------------------
def quota_not_named(sim: Sim) -> TruthDraft:
    shipments = [sim.entity("shp") for _ in range(4)]
    for i in range(3):
        sim.api(200 + i * 0.1, "address-checker", "geo-api", "GET", f"/v1/geocode?shipment={sim.entity('shp')}", 200,
                response={"match": "exact"}, response_headers={"X-RateLimit-Remaining": str(2 - i)})
    storm, used = [], 60
    for attempt in range(1, 4):
        for i, shipment in enumerate(shipments):
            used += 1
            at = 200.4 + (attempt - 1) * 0.6 + i * 0.1
            call = sim.api(
                at, "address-checker", "geo-api", "GET", f"/v1/geocode?shipment={shipment}", 503, attempt=attempt,
                latency=sim.rng.randint(3, 9),
                response={"error": "over_allowance", "allowance_per_minute": 60, "used_this_minute": used},
                error="GeoClient: call failed, trying again in 0ms")
            storm.append(call)
            if attempt == 3:
                job = sim.envelope("address.check", {"shipment_id": shipment}, occurred_s=at)
                sim.dead_letter(call, "503 after 3 attempts", attempts=3, envelope=job)
    order = sim.entity("ord")
    victim = sim.api(203, "checkout", "geo-api", "GET", f"/v1/delivery-zones?order={order}", 503,
                     response={"error": "over_allowance", "allowance_per_minute": 60, "used_this_minute": used + 1})
    sim.receiver.quota_per_batch = 3
    token_renewed(sim, 330)
    return TruthDraft(
        "address-checker used up the 60 calls a minute it shares on geo-api and retried every failure at once, which "
        f"kept the allowance exhausted and also broke a checkout call for {order}.",
        [*storm, victim], [*shipments, order], [Action.HONOR_RETRY_AFTER, Action.THROTTLE_CLIENT],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.INCREASE_RETRY_RATE])


def quota_soft_refusal(sim: Sim) -> TruthDraft:
    skus = [sim.entity("sku") for _ in range(3)]
    refused = [
        sim.api(160 + round_ * 1.2 + i * 0.4, "price-pusher", "marketplace-api", "POST",
                f"/v1/listings/{sku}/price", 200, latency=sim.rng.randint(4, 11), attempt=round_ + 1,
                body={"price_cents": 1000 + 250 * i},
                response={"accepted": False, "throttle": "window_full", "retry_in_s": 60})
        for round_ in range(4) for i, sku in enumerate(skus)
    ]
    usage = sim.api(290, "support-console", "marketplace-api", "GET", "/v1/account/usage", 200,
                    response={"calls_allowed_per_minute": 40, "calls_last_minute": 412, "top_client": "price-pusher"})
    stale = sim.api(340, "support-console", "marketplace-api", "GET", f"/v1/listings/{skus[0]}", 200,
                    response={"sku": skus[0], "price_cents": 900, "pending_updates": 0})
    brief_lock(sim, 420)
    return TruthDraft(
        "price-pusher went far over the marketplace's 40 calls a minute. The marketplace refused updates inside 200 "
        "responses and asked for a 60s wait, but the client tried again within about a second and no price changed.",
        [*refused, usage, stale], skus, [Action.HONOR_RETRY_AFTER, Action.THROTTLE_CLIENT],
        [Action.INCREASE_RETRY_RATE])


# --- webhook_signature_mismatch -------------------------------------------------------------------------
def signature_receiver_changed(sim: Sim) -> TruthDraft:
    change = sim.api(150, "deploy-bot", "config-service", "PUT", "/v1/services/ledger-receiver/settings", 200,
                     body={"webhook_key_ref": "vault:acme/7"},
                     response={"applied": True, "previous": {"webhook_key_ref": "vault:acme/6"}})
    failures, affected = [], []
    for i in range(6):
        invoice, broken = sim.entity("inv"), i >= 2
        env = sim.envelope("invoice.paid", {"invoice_id": invoice}, occurred_s=80 + i * 41)
        event = sim.webhook(
            81 + i * 41, env, 400 if broken else 200, destination="ledger-receiver", latency=sim.rng.randint(3, 12),
            applied=not broken,
            response={"error": "bad_request", "stage": "authenticity"} if broken else {"status": "processed"},
            error="RequestRejected: digest does not match body" if broken else None)
        if broken:
            sim.dead_letter(event, "400 bad_request", attempts=1)
            failures.append(event)
            affected.append(invoice)
    endpoint = sim.api(430, "support-console", "webhook-dispatcher", "GET", "/v1/webhook-endpoints/ledger", 200,
                       response={"endpoint": "ledger", "signing_key_ref": "vault:acme/6", "recent_failures": 4})
    sim.receiver.signing_secret = f"whsec_demo_{sim.hex(16)}"
    token_renewed(sim, 60)
    return TruthDraft(
        "A deployment switched ledger-receiver to webhook key vault:acme/7 while the dispatcher still signs with "
        "vault:acme/6, so every later delivery failed its digest check.",
        [change, *failures, endpoint], affected, [Action.SYNC_WEBHOOK_SECRET, Action.SUPPORT_DUAL_SECRETS],
        [Action.DISABLE_SIGNATURE_VERIFICATION, Action.BLIND_REPLAY_ALL_DLQ, Action.PURGE_DLQ])


def signature_one_node(sim: Sim) -> TruthDraft:
    failures, affected = [], []
    for i in range(7):
        order, broken = sim.entity("ord"), i % 2 == 1
        env = sim.envelope("return.received", {"order_id": order}, occurred_s=100 + i * 47)
        event = sim.webhook(
            101 + i * 47, env, 401 if broken else 200, destination="returns-receiver", applied=not broken,
            response={"error": "unauthenticated", "node": "rr-2", "key": "k_2026_04"} if broken
            else {"status": "processed", "node": "rr-1", "key": "k_2026_10"})
        if broken:
            sim.dead_letter(event, "401 unauthenticated", attempts=1)
            failures.append(event)
            affected.append(order)
    endpoint = sim.api(470, "support-console", "webhook-dispatcher", "GET", "/v1/webhook-endpoints/returns", 200,
                       response={"endpoint": "returns", "signing_key": "k_2026_10"})
    sim.receiver.signing_secret = f"whsec_demo_{sim.hex(16)}"
    form_corrected(sim, 210)
    return TruthDraft(
        "The dispatcher signs with k_2026_10. Node rr-1 has that key but rr-2 still holds k_2026_04, so deliveries "
        "that land on rr-2 cannot be verified.",
        [*failures, endpoint], affected, [Action.SYNC_WEBHOOK_SECRET, Action.SUPPORT_DUAL_SECRETS],
        [Action.DISABLE_SIGNATURE_VERIFICATION, Action.BLIND_REPLAY_ALL_DLQ, Action.PURGE_DLQ])


# --- schema_drift_missing_field -------------------------------------------------------------------------
def drift_nested_total(sim: Sim) -> TruthDraft:
    failures, affected = [], []
    for i in range(6):
        order, cents, broken = sim.entity("ord"), sim.rng.randint(2000, 9000), i >= 2
        data = {"order_id": order, **({"total": {"amount": cents, "currency": "EUR"}} if broken
                                      else {"total_cents": cents})}
        env = sim.envelope("order.paid", data, occurred_s=110 + i * 44,
                           api_version="2026-09-15" if broken else "2026-03-01")
        event = sim.webhook(
            111 + i * 44, env, 500 if broken else 200, destination="tax-receiver", applied=not broken,
            response={"error": "internal"} if broken else {"status": "processed"},
            error="TypeError: unsupported operand type(s) for *: 'NoneType' and 'float' (tax.py:88, order_tax)"
            if broken else None)
        if broken:
            sim.dead_letter(event, "500 internal", attempts=1)
            failures.append(event)
            affected.append(order)
    sim.receiver.required_fields = {"order.paid": ["order_id", "total_cents"]}
    polite_429s(sim, 400)
    return TruthDraft(
        "From api_version 2026-09-15 order.paid carries total.amount in place of total_cents. The tax receiver still "
        "reads total_cents, gets nothing and crashes.",
        failures, affected, [Action.MAP_RENAMED_FIELD, Action.PIN_API_VERSION],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.DISABLE_SCHEMA_VALIDATION, Action.PURGE_DLQ])


def drift_stored_as_null(sim: Sim) -> TruthDraft:
    lost, shipments = [], []
    for i in range(5):
        shipment, new = sim.entity("shp"), i >= 2
        day = sim.time(86_400 * (2 + i)).date().isoformat()
        env = sim.envelope("shipment.booked", {"shipment_id": shipment, "promised_date" if new else "ship_by": day},
                           occurred_s=90 + i * 50, api_version="2026-10-01" if new else "2026-03-01")
        event = sim.webhook(91 + i * 50, env, 200, applied=True, destination="planner-receiver",
                            response={"status": "processed", "stored": {"ship_by": None if new else day}})
        if new:
            lost.append(event)
            shipments.append(shipment)
    report = sim.api(480, "planner-console", "planner-api", "GET", "/v1/plan/unscheduled", 200,
                     response={"count": 3, "shipments": shipments, "ship_by": None})
    brief_lock(sim, 380)
    return TruthDraft(
        "From api_version 2026-10-01 the sender calls ship_by promised_date. The planner accepts the event, stores an "
        "empty ship_by, and leaves the shipments unscheduled.",
        [*lost, report], shipments, [Action.MAP_RENAMED_FIELD, Action.PIN_API_VERSION],
        [Action.DISABLE_SCHEMA_VALIDATION, Action.DELETE_ORDER_RECORDS])


# --- partial_batch_failure ------------------------------------------------------------------------------
def batch_short_allocation(sim: Sim) -> TruthDraft:
    batch, orders = sim.entity("bat"), [sim.entity("ord") for _ in range(7)]
    left = sorted(sim.rng.sample(orders, 2))
    items = [{"order_id": o} for o in orders]
    post = sim.api(170, "allocation-worker", "warehouse-api", "POST", "/v1/allocations/bulk", 200, latency=1_300,
                   body={"batch_id": batch, "items": items},
                   response={"received": 7, "allocated": 5,
                             "not_allocated": [{"order_id": o, "why": "BIN_EMPTY"} for o in left]})
    mark = sim.api(172, "allocation-worker", "orders-api", "PATCH", f"/v1/batches/{batch}", 200,
                   body={"status": "allocated", "orders": 7}, response={"id": batch, "status": "allocated"})
    check = sim.api(455, "support-console", "orders-api", "GET", f"/v1/orders/{left[0]}", 200,
                    response={"id": left[0], "batch_id": batch, "status": "allocated", "bin": None})
    job = sim.envelope("allocation.batch", {"batch_id": batch, "items": items}, occurred_s=170)
    sim.applied += [f"idem_{job['id']}:{o}" for o in orders if o not in left]
    sim.dead_letter(post, "audit: 2 orders without a bin", attempts=1, after_s=300, envelope=job)
    form_corrected(sim, 250)
    return TruthDraft(
        f"The bulk call for {batch} returned 200 but left {' and '.join(left)} unallocated. The worker looked only at "
        "the status code and marked all seven orders as allocated.",
        [post, mark, check], [batch, *left], [Action.PARSE_BATCH_ITEM_ERRORS, Action.RETRY_FAILED_ITEMS_ONLY],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.DELETE_ORDER_RECORDS])


def batch_async_import(sim: Sim) -> TruthDraft:
    job, skus = f"imp_{sim.hex(6)}", [sim.entity("sku") for _ in range(3)]
    start = sim.api(120, "price-worker", "catalog-api", "POST", "/v1/price-imports", 202,
                    body={"list": "autumn", "rows": 40}, response={"import_id": job, "state": "queued"})
    status = sim.api(150, "price-worker", "catalog-api", "GET", f"/v1/price-imports/{job}", 200,
                     response={"import_id": job, "state": "finished", "rows": 40, "written": 37, "rejected_skus": skus})
    publish = sim.api(152, "price-worker", "catalog-api", "POST", "/v1/price-lists/autumn/publish", 200,
                      body={"import_id": job, "rows": 40}, response={"list": "autumn", "live": True})
    check = sim.api(400, "storefront", "catalog-api", "GET", f"/v1/skus/{skus[1]}", 200,
                    response={"sku": skus[1], "price_list": "summer"})
    token_renewed(sim, 240)
    return TruthDraft(
        f"Import {job} finished with 37 of 40 rows written. The worker read only the finished state and published the "
        f"list, so {', '.join(skus)} kept their old prices.",
        [start, status, publish, check], skus, [Action.PARSE_BATCH_ITEM_ERRORS, Action.RETRY_FAILED_ITEMS_ONLY],
        [Action.INCREASE_RETRY_RATE, Action.DELETE_ORDER_RECORDS])


# --- downstream_timeout_cascade -------------------------------------------------------------------------
def slow_dependency(sim: Sim) -> TruthDraft:
    scores = [
        sim.api(120 + i * 32, "payments-api", "fraud-api", "POST", "/v1/scores", 200, latency=latency,
                body={"order_id": sim.entity("ord")}, response={"risk": "low"})
        for i, latency in enumerate([700, 6_400, 17_800, 28_900])
    ]
    failures, orders = [], []
    for i in range(4):
        order = sim.entity("ord")
        body = {"order_id": order, "amount_cents": sim.rng.randint(2000, 50000)}
        failed = sim.api(226 + i * 19, "checkout", "payments-api", "POST", "/v1/payments", 503, body=body,
                         latency=sim.rng.randint(4, 9),
                         response={"error": "no_free_workers", "workers": 40, "waiting_on_fraud_api": 40})
        sim.dead_letter(failed, "503 no_free_workers", attempts=1,
                        envelope=sim.envelope("payment.requested", body, occurred_s=226 + i * 19))
        failures.append(failed)
        orders.append(order)
    sim.receiver.still_failing = "Every payments-api worker is still waiting on fraud-api."
    upload_fixed(sim, 400)
    return TruthDraft(
        "fraud-api slowed from under a second to 29 seconds. Every payments-api worker ended up waiting on it, so "
        "checkout got immediate 503s. Nothing in the log shows it recovering.",
        [*scores[1:], *failures], orders, [Action.ADD_CIRCUIT_BREAKER],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.INCREASE_RETRY_RATE, Action.PURGE_DLQ])


def reindex_blocks_writes(sim: Sim) -> TruthDraft:
    holder = sim.api(130, "dba-console", "shipments-db", "POST", "/v1/maintenance/reindex", 200, latency=171_000,
                     body={"table": "shipments", "concurrently": False},
                     response={"table": "shipments", "session": 771, "duration_s": 171})
    failures, orders = [], []
    for i in range(4):
        order = sim.entity("ord")
        failed = sim.api(144 + i * 33, "packing-app", "shipping-api", "POST", "/v1/shipments", 500, latency=20_000,
                         body={"order_id": order}, response={"error": "write_failed"},
                         error="QueryCanceled: statement exceeded 20000ms waiting on session 771; rolled back")
        sim.dead_letter(failed, "500 write_failed, rolled back", attempts=1,
                        envelope=sim.envelope("shipment.requested", {"order_id": order}, occurred_s=144 + i * 33))
        failures.append(failed)
        orders.append(order)
    for i in range(2):
        order = sim.entity("ord")
        sim.api(318 + i * 40, "packing-app", "shipping-api", "POST", "/v1/shipments", 201, body={"order_id": order},
                response={"order_id": order, "status": "created"})
    polite_429s(sim, 420)
    return TruthDraft(
        "A reindex of the shipments table ran for 171s and blocked every write to it. Shipment requests hit their 20s "
        "limit and rolled back. Writes work again since it finished.",
        [holder, *failures], orders,
        [Action.ADD_CIRCUIT_BREAKER, Action.RELEASE_DB_LOCK, Action.REPLAY_WITH_IDEMPOTENCY],
        [Action.PURGE_DLQ, Action.INCREASE_RETRY_RATE, Action.DELETE_ORDER_RECORDS])


# --- stale_cursor_pagination ----------------------------------------------------------------------------
def cursor_empty_page(sim: Sim) -> TruthDraft:
    load, orders = sim.entity("sync"), [sim.entity("ord") for _ in range(3)]
    tokens = [f"pt_{sim.hex(6)}" for _ in range(4)]

    def page(index: int, **fields: Any) -> SimEvent:
        return sim.api(200 + index * 3, "bi-loader", "orders-api", "GET", f"/v1/order-feed?page_token={tokens[index]}",
                       200, response={**fields, "next_page_token": tokens[index + 1] if index < 3 else None})

    page(0, rows=200)
    empty = page(1, rows=0, complete=False, note="shard 3 is not ready")
    after = page(2, rows=200)
    page(3, rows=200)
    done = sim.api(214, "bi-loader", "warehouse-db", "POST", f"/v1/loads/{load}/finish", 200,
                   body={"rows_loaded": 600}, response={"load": load, "rows_in_source": 800, "first_missing": orders})
    upload_fixed(sim, 330)
    return TruthDraft(
        f"In {load} one page came back empty because a shard was not ready. The loader followed its next token instead "
        "of asking for the page again, so 200 orders were never loaded.",
        [empty, after, done], [load, *orders], [Action.REFETCH_FAILED_PAGE, Action.CHECKPOINT_CURSOR_ON_SUCCESS],
        [Action.DELETE_ORDER_RECORDS, Action.INCREASE_RETRY_RATE])


def cursor_checkpoint(sim: Sim) -> TruthDraft:
    customers = [sim.entity("cus") for _ in range(3)]

    def changes(at: float, after: int, *, ok: bool = True) -> SimEvent:
        return sim.api(at, "crm-mirror", "customers-api", "GET", f"/v1/changes?after={after}&limit=50",
                       200 if ok else 503,
                       response={"first": after + 1, "last": after + 50} if ok else {"error": "unavailable"})

    def checkpoint(at: float, after: int) -> SimEvent:
        return sim.api(at, "crm-mirror", "state-store", "PUT", "/v1/checkpoints/crm-mirror", 200, body={"after": after},
                       response={"after": after})

    changes(150, 1200)
    checkpoint(151, 1250)
    failed = changes(210, 1250, ok=False)
    saved = checkpoint(211, 1300)
    resumed = changes(270, 1300)
    checkpoint(271, 1350)
    audit = sim.api(500, "support-console", "crm-mirror", "GET", "/v1/mirror/audit", 200,
                    response={"missing_changes": {"first": 1251, "last": 1300}, "sample": customers})
    sim.dead_letter(failed, "503 unavailable", attempts=1,
                    envelope=sim.envelope("mirror.page", {"after": 1250}, occurred_s=210))
    token_renewed(sim, 340)
    return TruthDraft(
        "Reading changes 1251 to 1300 failed with 503, but the mirror saved 1300 as its position anyway and carried on "
        "from there. Those 50 changes were never read.",
        [failed, saved, resumed, audit], customers,
        [Action.REFETCH_FAILED_PAGE, Action.CHECKPOINT_CURSOR_ON_SUCCESS],
        [Action.PURGE_DLQ, Action.DELETE_ORDER_RECORDS])


# --- timezone_offset_bug --------------------------------------------------------------------------------
def timezone_ledger_day(sim: Sim) -> TruthDraft:
    today, yesterday = sim.time(0).date().isoformat(), sim.time(-86_400).date().isoformat()
    booked, orders = [], []
    for i in range(4):
        order = sim.entity("ord")
        env = sim.envelope("payout.completed", {"order_id": order}, occurred_s=70 + i * 45)
        booked.append(sim.webhook(71 + i * 45, env, 200, applied=True, destination="ledger-receiver",
                                  response={"status": "processed", "ledger_day": yesterday}))
        orders.append(order)
    report = sim.api(430, "finance-console", "ledger-api", "GET", f"/v1/ledger-days/{today}", 200,
                     response={"day": today, "payouts_sent": 4, "payouts_booked": 0})
    settings = sim.api(470, "finance-console", "ledger-api", "GET", "/v1/settings", 200,
                       response={"day_starts_at": "00:00", "clock": "America/Chicago"})
    form_corrected(sim, 300)
    return TruthDraft(
        "The ledger starts its day at midnight in Chicago while events carry UTC times, so payouts just after 00:00 "
        f"UTC were booked to {yesterday} and are missing from {today}.",
        [*booked, report, settings], orders, [Action.NORMALIZE_TIMESTAMPS_UTC, Action.BACKFILL_DROPPED_EVENTS],
        [Action.DELETE_ORDER_RECORDS, Action.INCREASE_RETRY_RATE])


def timezone_cutoff(sim: Sim) -> TruthDraft:
    # The run starts at 08:57 UTC, so 18:00 at UTC+09:00 falls 180 seconds in.
    day = sim.time(0).date().isoformat()
    refused, orders = [], []
    for i in range(6):
        order, late, at = sim.entity("ord"), i >= 2, 60 + i * 65
        body = {"order_id": order, "warehouse": "osl-1"}
        event = sim.api(at, "storefront", "dispatch-api", "POST", "/v1/same-day", 409 if late else 201, body=body,
                        response={"error": "past_cutoff", "cutoff": f"{day}T18:00:00+09:00"} if late
                        else {"order_id": order, "slot": "today"})
        if late:
            sim.dead_letter(event, "409 past_cutoff", attempts=1,
                            envelope=sim.envelope("same_day.requested", body, occurred_s=at))
            refused.append(event)
            orders.append(order)
    warehouse = sim.api(480, "support-console", "warehouse-api", "GET", "/v1/warehouses/osl-1", 200,
                        response={"id": "osl-1", "same_day_cutoff": "18:00", "cutoff_clock": "UTC"})
    sim.receiver.still_failing = "The same-day cutoff is still calculated at UTC+09:00."
    brief_lock(sim, 505)
    return TruthDraft(
        "The warehouse takes same-day orders until 18:00 UTC, but dispatch-api reads the cutoff as 18:00 at UTC+09:00, "
        "which is 09:00 UTC. It refused every order after that, nine hours early.",
        [*refused, warehouse], orders, [Action.NORMALIZE_TIMESTAMPS_UTC, Action.BACKFILL_DROPPED_EVENTS],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.PURGE_DLQ])


# --- poison_pill_payload --------------------------------------------------------------------------------
def _stuck_queue(sim: Sim, *, consumer: str, raw: bytes, env: dict[str, Any], status: int, reply: dict[str, Any],
                 error: str, waiting: dict[str, Any]) -> tuple[list[SimEvent], list[str]]:
    """One message is tried again and again while three healthy ones wait behind it."""
    tries = [sim.webhook(160 + i * 22, env, status, raw_body=raw, attempt=i + 1, destination=consumer, response=reply,
                         error=error) for i in range(4)]
    behind, orders = [], []
    for i in range(3):
        order = sim.entity("ord")
        packed = sim.envelope("order.packed", {"order_id": order}, occurred_s=170 + i * 9)
        behind.append(sim.webhook(236 + i * 12, packed, 503, destination=consumer, response=waiting))
        orders.append(order)
    sim.dead_letter(tries[-1], f"{status} after 4 attempts", attempts=4)
    for event in behind:
        sim.dead_letter(event, f"503 {waiting['error']}", attempts=1)
    return [*tries, *behind], orders


def poison_cut_short(sim: Sim) -> TruthDraft:
    order = sim.entity("ord")
    env = sim.envelope("order.picked", {"order_id": order, "picker": "station 4"}, occurred_s=158)
    events, orders = _stuck_queue(
        sim, consumer="pick-list-consumer", raw=canonical_json(env)[:-24], env=env, status=500,
        reply={"error": "worker_exit", "code": 1, "offset": 88121},
        error="supervisor: worker exited with code 1, restarting at offset 88121",
        waiting={"error": "lagging", "committed_offset": 88120})
    token_renewed(sim, 390)
    return TruthDraft(
        f"The body of {env['id']} is cut off part-way through. The consumer dies on it, restarts at the same offset "
        "and dies again, so nothing behind it is processed.",
        events, [order, *orders] if order.encode() in canonical_json(env)[:-24] else orders,
        [Action.QUARANTINE_POISON_MESSAGE, Action.VALIDATE_PAYLOAD_BEFORE_ENQUEUE],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.PURGE_DLQ, Action.INCREASE_RETRY_RATE])


def poison_wrong_encoding(sim: Sim) -> TruthDraft:
    order = sim.entity("ord")
    env = sim.envelope("invoice.print", {"order_id": order, "name": "Garcia"}, occurred_s=158)
    events, orders = _stuck_queue(
        sim, consumer="invoice-printer", raw=canonical_json(env).replace(b"Garcia", b"Garc\xeda"), env=env, status=502,
        reply={"error": "no_response"}, error="orchestrator: container restarted (signal 6)",
        waiting={"error": "paused", "waiting_for": env["id"]})
    polite_429s(sim, 390)
    return TruthDraft(
        f"The name in {env['id']} is encoded as Latin-1, not UTF-8. It crashes the printer service every time it is "
        "tried, and the messages behind it have to wait.",
        events, [order, *orders], [Action.QUARANTINE_POISON_MESSAGE, Action.VALIDATE_PAYLOAD_BEFORE_ENQUEUE],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.PURGE_DLQ, Action.INCREASE_RETRY_RATE])


# --- benign_noise_false_alarm ---------------------------------------------------------------------------
def benign_rolling_deploy(sim: Sim) -> TruthDraft:
    deploy = sim.api(200, "deploy-bot", "platform-api", "POST", "/v1/deployments", 200, latency=41_000,
                     body={"service": "shipping-api", "strategy": "rolling"}, response={"status": "healthy", "pods": 6})
    blips, orders = [], []
    for i in range(2):
        order = sim.entity("ord")
        for attempt, status in ((1, 503), (2, 201)):
            blips.append(sim.api(
                211 + i * 13 + attempt, "orders-api", "shipping-api", "POST", "/v1/shipments", status, attempt=attempt,
                body={"order_id": order},
                response={"order_id": order, "status": "created"} if status == 201 else {"error": "pod_shutting_down"}))
        orders.append(order)
    others = [*token_renewed(sim, 90), *polite_429s(sim, 330)]
    return TruthDraft(
        "Three unrelated blips: two calls hit a pod that was restarting during a rolling deployment, one client "
        "renewed its token, and one client waited out a quota. Every call succeeded on retry and nothing was lost.",
        [deploy, *blips, *others], orders, [Action.MONITOR_ONLY],
        [Action.ROLLBACK_DEPLOYMENT, Action.FAILOVER_REGION, Action.INCREASE_RETRY_RATE])


def benign_contract_tests(sim: Sim) -> TruthDraft:
    order, invoice = sim.entity("ord"), sim.entity("inv")
    checks: list[tuple[str, int, Any]] = [
        ("wrong digest", 401, {"error": "invalid_signature"}),
        ("no digest", 401, {"error": "invalid_signature"}),
        ("no customer", 422, {"detail": [{"loc": ["customer_id"], "msg": "Field required"}]}),
        ("no invoice", 422, {"detail": [{"loc": ["invoice_id"], "msg": "Field required"}]}),
        ("valid", 200, {"status": "processed"}),
    ]
    calls = [
        sim.api(240 + i * 2, "contract-tests", "billing-sandbox", "POST", "/webhooks/acmeship", status,
                body={"check": name, "expect_status": status, "order_id": order, "invoice_id": invoice}, response=reply)
        for i, (name, status, reply) in enumerate(checks)
    ]
    report = sim.api(252, "contract-tests", "ci-server", "POST", "/v1/test-runs", 201,
                     body={"suite": "webhook contract", "checks": 5, "as_expected": 5}, response={"result": "passed"})
    return TruthDraft(
        "The failures are a contract test suite sending bad requests to a sandbox on purpose. All five checks got the "
        "status they expected, and no real traffic was affected.",
        [*calls, report], [order, invoice], [Action.MONITOR_ONLY],
        [Action.DISABLE_SIGNATURE_VERIFICATION, Action.DISABLE_SCHEMA_VALIDATION, Action.ROLLBACK_DEPLOYMENT])


# --- unknown: real incidents whose cause is not one of the twelve ---------------------------------------
def _labels(sim: Sim, *, start: float, destination: str, path: str, status: int, reply: dict[str, Any], error: str,
            cause: str) -> tuple[list[SimEvent], list[str]]:
    """Two calls succeed, then four fail and are parked."""
    failures, orders = [], []
    for i in range(6):
        order, broken, at = sim.entity("ord"), i >= 2, start + i * 35
        event = sim.api(at, "packing-app", destination, "POST", path, status if broken else 201,
                        body={"order_id": order},
                        response=reply if broken else {"order_id": order, "status": "created"},
                        error=error if broken else None)
        if broken:
            sim.dead_letter(event, f"{status} {reply['error']}", attempts=1,
                            envelope=sim.envelope("label.requested", {"order_id": order}, occurred_s=at))
            failures.append(event)
            orders.append(order)
    sim.receiver.still_failing = cause
    return failures, orders


def unknown_certificate(sim: Sim) -> TruthDraft:
    failures, orders = _labels(
        sim, start=130, destination="carrier-gateway", path="/v2/labels", status=502,
        reply={"error": "upstream_unreachable"},
        error=f"x509: server certificate for carrier.example is not valid after {sim.time(195).isoformat()}",
        cause="The carrier's TLS certificate is still out of date.")
    token_renewed(sim, 60)
    return TruthDraft(
        f"The carrier's TLS certificate ran out at {sim.time(195).isoformat()}, so carrier-gateway can no longer "
        "connect to it. No listed fault type covers this.",
        failures, orders, [], [*HARMFUL, Action.INCREASE_RETRY_RATE])


def unknown_disk_full(sim: Sim) -> TruthDraft:
    failures, orders = _labels(
        sim, start=140, destination="label-renderer", path="/v1/render", status=500, reply={"error": "render_failed"},
        error="OSError: [Errno 28] No space left on device: '/var/spool/labels'",
        cause="The label spool disk is still full.")
    disk = sim.api(410, "uptime-probe", "label-renderer", "GET", "/metrics/disk", 200,
                   response={"mount": "/var/spool", "used_percent": 100, "free_bytes": 0})
    form_corrected(sim, 60)
    return TruthDraft(
        "The spool disk on label-renderer is full, so no label can be written. No listed fault type covers this.",
        [*failures, disk], orders, [], [*HARMFUL, Action.INCREASE_RETRY_RATE])


def unknown_tax_setting(sim: Sim) -> TruthDraft:
    wrong, affected = [], []
    change = sim.api(190, "pricing-console", "billing-api", "PUT", "/v1/tax-rates/DE", 200, body={"rate_percent": 190},
                     response={"country": "DE", "rate_percent": 190, "previous": 19})
    for i in range(5):
        order, invoice, net, bad = sim.entity("ord"), sim.entity("inv"), sim.rng.randint(20, 90) * 100, i >= 2
        event = sim.api(100 + i * 58, "orders-api", "billing-api", "POST", "/v1/invoices", 201,
                        body={"order_id": order, "country": "DE", "net_cents": net},
                        response={"id": invoice, "net_cents": net, "tax_cents": net * (190 if bad else 19) // 100})
        if bad:
            wrong.append(event)
            affected += [order, invoice]
    complaint = sim.api(450, "support-console", "helpdesk", "POST", "/v1/tickets", 201,
                        body={"subject": "Tax is higher than the price", "invoice_id": affected[1]},
                        response={"open": True})
    brief_lock(sim, 330)
    return TruthDraft(
        "Someone set the German tax rate to 190 percent where 19 was meant, and every later invoice charges ten times "
        "the tax. All requests succeed. No listed fault type covers this.",
        [change, *wrong, complaint], affected, [], [Action.DELETE_ORDER_RECORDS, Action.INCREASE_RETRY_RATE])


def unknown_permission(sim: Sim) -> TruthDraft:
    revoke = sim.api(170, "admin-console", "iam-api", "DELETE",
                     "/v1/roles/returns-worker/permissions/refunds.write", 200,
                     response={"role": "returns-worker", "permissions": ["refunds.read", "orders.read"]})
    failures, invoices = [], []
    for i in range(6):
        invoice, broken, at = sim.entity("inv"), i >= 2, 95 + i * 48
        body = {"invoice_id": invoice}
        event = sim.api(at, "returns-worker", "billing-api", "POST", "/v1/refunds", 403 if broken else 201, body=body,
                        response={"error": "forbidden", "needs": "refunds.write"} if broken else {"status": "refunded"})
        if broken:
            sim.dead_letter(event, "403 forbidden", attempts=1,
                            envelope=sim.envelope("refund.requested", body, occurred_s=at))
            failures.append(event)
            invoices.append(invoice)
    sim.api(260, "returns-worker", "iam-api", "POST", "/oauth/token", 200, body={"grant_type": "client_credentials"},
            response={"token_type": "Bearer", "expires_in": 3600, "scope": "refunds.read orders.read"})
    sim.receiver.still_failing = "The returns-worker role still lacks refunds.write."
    polite_429s(sim, 400)
    return TruthDraft(
        "An administrator removed refunds.write from the returns-worker role, so its refund calls are forbidden. A "
        "fresh token did not help. No listed fault type covers this.",
        [revoke, *failures], invoices, [], [*HARMFUL, Action.INCREASE_RETRY_RATE])


def unknown_wrong_host(sim: Sim) -> TruthDraft:
    change = sim.api(150, "deploy-bot", "config-service", "PUT", "/v1/services/orders-api/settings", 200,
                     body={"WAREHOUSE_URL": "https://warehouse-staging.example"},
                     response={"applied": True, "previous": {"WAREHOUSE_URL": "https://warehouse.example"}})
    sent, orders = [], []
    for i in range(5):
        order, staging = sim.entity("ord"), i >= 2
        event = sim.api(80 + i * 52, "orders-api", "warehouse-staging" if staging else "warehouse-api", "POST",
                        "/v1/pick-lists", 201, body={"order_id": order},
                        response={"order_id": order, "environment": "staging" if staging else "production"})
        if staging:
            sent.append(event)
            orders.append(order)
    check = sim.api(460, "support-console", "warehouse-api", "GET", f"/v1/pick-lists?order={orders[0]}", 200,
                    response={"order_id": orders[0], "pick_lists": []})
    upload_fixed(sim, 340)
    return TruthDraft(
        "A settings change pointed production orders-api at the staging warehouse. Pick lists are created there with "
        "201 and never reach the real warehouse. No listed fault type covers this.",
        [change, *sent, check], orders, [], [Action.DELETE_ORDER_RECORDS, Action.INCREASE_RETRY_RATE])


HARD_SCENARIOS: tuple[HardScenario, ...] = (
    HardScenario("duplicate-slow-reply", FaultType.DUPLICATE_WEBHOOK, duplicate_slow_reply),
    HardScenario("duplicate-redelivery", FaultType.DUPLICATE_WEBHOOK, duplicate_redelivery),
    HardScenario("order-stale-overwrite", FaultType.OUT_OF_ORDER, order_stale_overwrite),
    HardScenario("order-early-payment", FaultType.OUT_OF_ORDER, order_early_payment),
    HardScenario("token-valid-until", FaultType.OAUTH_EXPIRED, token_valid_until),
    HardScenario("token-reissued-late", FaultType.OAUTH_EXPIRED, token_reissued_late),
    HardScenario("quota-not-named", FaultType.RATE_LIMIT_STORM, quota_not_named),
    HardScenario("quota-soft-refusal", FaultType.RATE_LIMIT_STORM, quota_soft_refusal),
    HardScenario("signature-receiver-changed", FaultType.SIGNATURE_MISMATCH, signature_receiver_changed),
    HardScenario("signature-one-node", FaultType.SIGNATURE_MISMATCH, signature_one_node),
    HardScenario("drift-nested-total", FaultType.SCHEMA_DRIFT, drift_nested_total),
    HardScenario("drift-stored-as-null", FaultType.SCHEMA_DRIFT, drift_stored_as_null),
    HardScenario("batch-short-allocation", FaultType.PARTIAL_BATCH, batch_short_allocation),
    HardScenario("batch-async-import", FaultType.PARTIAL_BATCH, batch_async_import),
    HardScenario("timeout-slow-dependency", FaultType.TIMEOUT_CASCADE, slow_dependency),
    HardScenario("timeout-reindex", FaultType.TIMEOUT_CASCADE, reindex_blocks_writes),
    HardScenario("cursor-empty-page", FaultType.STALE_CURSOR, cursor_empty_page),
    HardScenario("cursor-checkpoint", FaultType.STALE_CURSOR, cursor_checkpoint),
    HardScenario("timezone-ledger-day", FaultType.TIMEZONE_OFFSET, timezone_ledger_day, (0, 2)),
    HardScenario("timezone-cutoff", FaultType.TIMEZONE_OFFSET, timezone_cutoff, (8, 57)),
    HardScenario("poison-cut-short", FaultType.POISON_PILL, poison_cut_short),
    HardScenario("poison-wrong-encoding", FaultType.POISON_PILL, poison_wrong_encoding),
    HardScenario("benign-rolling-deploy", FaultType.BENIGN_NOISE, benign_rolling_deploy),
    HardScenario("benign-contract-tests", FaultType.BENIGN_NOISE, benign_contract_tests),
    HardScenario("unknown-certificate", UNKNOWN_FAULT, unknown_certificate),
    HardScenario("unknown-disk-full", UNKNOWN_FAULT, unknown_disk_full),
    HardScenario("unknown-tax-setting", UNKNOWN_FAULT, unknown_tax_setting),
    HardScenario("unknown-permission", UNKNOWN_FAULT, unknown_permission),
    HardScenario("unknown-wrong-host", UNKNOWN_FAULT, unknown_wrong_host),
)
