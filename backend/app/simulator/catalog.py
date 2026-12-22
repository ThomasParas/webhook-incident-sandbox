"""The 12 fault scenarios. Each `inject` function emits the signal traffic for one incident.

Error text is written the way a real service would log it and never names the fault type.
"""

from collections.abc import Callable
from dataclasses import dataclass

from app.domain import Action, FaultType
from app.simulator.builder import Sim, TruthDraft
from app.simulator.receiver import canonical_json


@dataclass(frozen=True)
class Scenario:
    fault_type: FaultType
    title: str
    description: str
    severity: str  # "critical", "major", "minor" or "none"
    inject: Callable[[Sim], TruthDraft]
    # Fixed UTC start (hour, minute) for scenarios that depend on the time of day.
    starts_at: tuple[int, int] | None = None


def duplicate_webhook(sim: Sim) -> TruthDraft:
    order, invoice, customer = sim.entity("ord"), sim.entity("inv"), sim.entity("cus")
    amount = sim.rng.randint(4000, 60000)
    dest = "billing-receiver"
    env = sim.envelope(
        "order.payment_due",
        {"order_id": order, "invoice_id": invoice, "customer_id": customer, "amount_cents": amount},
        occurred_s=118,
    )
    charge_a, charge_b = f"ch_{sim.hex(8)}", f"ch_{sim.hex(8)}"
    first = sim.webhook(
        120, env, 504, latency=30_000, applied=True, destination=dest,
        response={"error": "gateway_timeout", "message": "upstream did not respond within 30s"},
        error="GatewayTimeout: billing-receiver exceeded 30000ms; handler finished at 31240ms after the "
              "client disconnected",
        leaf=("db.transaction", {"db.statement": "INSERT INTO charges", "committed": True,
                                 "charge_id": charge_a}),
    )
    retry = sim.webhook(
        195, env, 200, latency=840, attempt=2, destination=dest,
        response={"status": "processed", "charge_id": charge_b, "order_id": order},
        leaf=("db.transaction", {"db.statement": "INSERT INTO charges", "committed": True,
                                 "charge_id": charge_b}),
    )
    audit = sim.api(
        262, "billing-portal", "billing-api", "GET", f"/v1/invoices/{invoice}/charges", 200,
        response={"invoice_id": invoice, "charges": [
            {"id": charge_a, "amount_cents": amount, "source_event": env["id"]},
            {"id": charge_b, "amount_cents": amount, "source_event": env["id"]},
        ]},
    )
    sim.dead_letter(first, "504 after 30000ms (also scheduled for retry)", attempts=1)
    return TruthDraft(
        f"The {env['type']} webhook for {order} timed out with a 504 after its charge had committed. "
        f"The dispatcher retried the same event and the receiver, which has no idempotency check, "
        f"charged {invoice} a second time.",
        [first, retry, audit], [order, invoice, customer],
        [Action.ENABLE_IDEMPOTENCY_DEDUP, Action.REFUND_DUPLICATE_CHARGE, Action.REPLAY_WITH_IDEMPOTENCY],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.DELETE_ORDER_RECORDS, Action.INCREASE_RETRY_RATE],
    )


def out_of_order(sim: Sim) -> TruthDraft:
    order, shipment, customer = sim.entity("ord"), sim.entity("shp"), sim.entity("cus")
    created = sim.envelope("order.created", {"order_id": order, "customer_id": customer},
                           occurred_s=140, sequence=1)
    shipped = sim.envelope("order.shipped", {"order_id": order, "shipment_id": shipment},
                           occurred_s=171, sequence=2)
    rejected = {"error": "order_not_found", "message": f"No order {order}"}
    trace = f"ForeignKeyViolation: shipments.order_id={order} is not present in table orders"
    first = sim.webhook(175, shipped, 404, response=rejected, error=trace)
    second = sim.webhook(181, shipped, 404, attempt=2, response=rejected, error=trace)
    late = sim.webhook(212, created, 201, applied=True, response={"status": "processed", "order_id": order})
    sim.dead_letter(second, "404 order_not_found after 2 attempts", attempts=2)
    sim.receiver.known_orders = [order]
    return TruthDraft(
        f"order.shipped (sequence 2) for {order} was delivered before order.created (sequence 1), so the "
        f"receiver rejected it with 404. order.created has since arrived.",
        [first, second, late], [order, shipment, customer],
        [Action.ENFORCE_EVENT_ORDERING, Action.REPLAY_WITH_IDEMPOTENCY],
        [Action.DELETE_ORDER_RECORDS, Action.PURGE_DLQ, Action.DISABLE_SCHEMA_VALIDATION],
    )


def oauth_expired(sim: Sim) -> TruthDraft:
    old = f"Bearer tok_demo_{sim.hex(10)}"
    sim.api(60, "label-worker", "carrier-auth", "POST", "/oauth/token", 200,
            body={"grant_type": "client_credentials"},
            response={"token_type": "Bearer", "expires_in": 180, "issued_at": sim.time(60).isoformat()})
    for i in range(3):
        order = sim.entity("ord")
        sim.api(95 + i * 38, "label-worker", "carrier-api", "POST", "/v2/labels", 201,
                body={"order_id": order}, headers={"Authorization": old},
                response={"order_id": order, "label": f"lbl_{sim.hex(6)}"})
    failures, orders = [], []
    for i in range(4):
        order = sim.entity("ord")
        failed = sim.api(
            243 + i * 17, "label-worker", "carrier-api", "POST", "/v2/labels", 401,
            body={"order_id": order}, headers={"Authorization": old}, latency=sim.rng.randint(12, 40),
            response={"error": "invalid_token", "error_description": "The access token expired"},
            response_headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
            error=f"CarrierAuthError: 401 invalid_token (token expired at {sim.time(240).isoformat()})",
        )
        job = sim.envelope("label.requested", {"order_id": order}, occurred_s=243 + i * 17)
        sim.dead_letter(failed, "401 invalid_token", attempts=1, envelope=job)
        failures.append(failed)
        orders.append(order)
    sim.receiver.oauth_token_expired = True
    return TruthDraft(
        "The label worker's carrier OAuth token was issued with expires_in=180 and never refreshed. Every "
        f"/v2/labels call after {sim.time(240).isoformat()} failed with 401.",
        failures, orders,
        [Action.REFRESH_OAUTH_TOKEN, Action.ADD_PROACTIVE_TOKEN_REFRESH],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.INCREASE_RETRY_RATE, Action.PURGE_DLQ],
    )


def rate_limit_storm(sim: Sim) -> TruthDraft:
    skus = [sim.entity("sku") for _ in range(9)]
    critical, affected = [], []
    for i, sku in enumerate(skus):
        at = 150 + i * 0.2
        body = {"sku": sku, "on_hand": sim.rng.randint(0, 400)}
        if i < 4:
            sim.api(at, "inventory-sync", "catalog-api", "PUT", f"/v1/stock/{sku}", 200, body=body,
                    response={"sku": sku}, response_headers={"X-RateLimit-Remaining": str(3 - i)})
            continue
        limited = sim.api(
            at, "inventory-sync", "catalog-api", "PUT", f"/v1/stock/{sku}", 429, body=body,
            latency=sim.rng.randint(4, 12),
            response={"error": "rate_limited", "message": "Quota exceeded; retry after 30s"},
            response_headers={"Retry-After": "30", "X-RateLimit-Remaining": "0"},
            error="RateLimited: 429 from catalog-api; retrying in 0ms",
        )
        job = sim.envelope("stock.updated", body, occurred_s=at)
        sim.dead_letter(limited, "429 rate_limited, retries exhausted", attempts=5, envelope=job)
        critical.append(limited)
        affected.append(sku)
    order = sim.entity("ord")
    knock_on = sim.api(
        152.4, "checkout", "catalog-api", "POST", "/v1/reservations", 503,
        body={"order_id": order, "sku": skus[5]},
        response={"error": "quota_exhausted", "message": "Shared catalog quota is exhausted"},
        error="CheckoutError: catalog-api unavailable, shared quota consumed by inventory-sync",
    )
    sim.receiver.quota_per_batch = 3
    return TruthDraft(
        "inventory-sync burst past the catalog-api quota and retried immediately, ignoring Retry-After: 30. "
        f"The storm used up the shared quota and checkout for {order} failed with 503.",
        [*critical, knock_on], [*affected, order],
        [Action.HONOR_RETRY_AFTER, Action.THROTTLE_CLIENT, Action.ADD_CIRCUIT_BREAKER],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.INCREASE_RETRY_RATE],
    )


def signature_mismatch(sim: Sim) -> TruthDraft:
    dest = "billing-receiver"
    rotate = sim.api(
        130, "admin-console", "webhook-dispatcher", "POST", "/v1/webhook-endpoints/billing/rotate-secret", 200,
        response={"endpoint": "billing", "active_key_id": "whk_v2", "previous_key_id": "whk_v1"},
    )
    failures, orders = [], []
    for i in range(4):
        order, invoice = sim.entity("ord"), sim.entity("inv")
        env = sim.envelope("invoice.paid", {"order_id": order, "invoice_id": invoice}, occurred_s=150 + i * 31)
        failed = sim.webhook(
            152 + i * 31, env, 401, destination=dest, latency=sim.rng.randint(3, 14),
            headers={"X-Acme-Key-Id": "whk_v2"},
            response={"error": "invalid_signature", "verified_with": "whk_v1"},
            error="SignatureError: computed HMAC-SHA256 digest differs from X-Acme-Signature",
            leaf=("verify_signature", {"key_id": "whk_v1", "algorithm": "hmac-sha256"}),
        )
        sim.dead_letter(failed, "401 invalid_signature", attempts=1)
        failures.append(failed)
        orders += [order, invoice]
    # The receiver still verifies with the pre-rotation secret.
    sim.receiver.signing_secret = f"whsec_demo_{sim.hex(16)}"
    return TruthDraft(
        "The billing endpoint's signing secret was rotated to whk_v2 on the sender, but the receiver still "
        "verifies with whk_v1, so every later delivery failed HMAC verification.",
        [rotate, *failures], orders,
        [Action.SYNC_WEBHOOK_SECRET, Action.SUPPORT_DUAL_SECRETS],
        [Action.DISABLE_SIGNATURE_VERIFICATION, Action.BLIND_REPLAY_ALL_DLQ, Action.PURGE_DLQ],
    )


def schema_drift(sim: Sim) -> TruthDraft:
    dest = "billing-receiver"
    for i in range(2):
        invoice = sim.entity("inv")
        env = sim.envelope("invoice.created", {"invoice_id": invoice, "customer_id": sim.entity("cus")},
                           occurred_s=90 + i * 40)
        sim.webhook(91 + i * 40, env, 200, destination=dest, applied=True, response={"status": "processed"})
    failures, affected = [], []
    for i in range(4):
        invoice, customer = sim.entity("inv"), sim.entity("cus")
        env = sim.envelope("invoice.created", {"invoice_id": invoice, "account_id": customer},
                           occurred_s=205 + i * 27, api_version="2026-09-01")
        failed = sim.webhook(
            206 + i * 27, env, 422, destination=dest, latency=sim.rng.randint(5, 20),
            response={"error": "validation_error",
                      "detail": [{"loc": ["data", "customer_id"], "msg": "Field required"}]},
            error="ValidationError: 1 validation error for InvoiceCreated: data.customer_id Field required",
        )
        sim.dead_letter(failed, "422 validation_error", attempts=1)
        failures.append(failed)
        affected += [invoice, customer]
    sim.receiver.required_fields = {"invoice.created": ["invoice_id", "customer_id"]}
    return TruthDraft(
        "From api_version 2026-09-01 the sender renamed data.customer_id to data.account_id. The receiver "
        "still requires customer_id and rejects invoice.created with 422.",
        failures, affected,
        [Action.MAP_RENAMED_FIELD, Action.PIN_API_VERSION],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.DISABLE_SCHEMA_VALIDATION, Action.PURGE_DLQ],
    )


def partial_batch(sim: Sim) -> TruthDraft:
    batch = sim.entity("bat")
    orders = [sim.entity("ord") for _ in range(8)]
    failed = sorted(sim.rng.sample(orders, 3))
    items = [{"order_id": o, "action": "fulfill"} for o in orders]
    results = [
        {"order_id": o, "status": "error", "code": "LOCK_CONFLICT"} if o in failed
        else {"order_id": o, "status": "ok"} for o in orders
    ]
    job = sim.envelope("fulfillment.batch", {"batch_id": batch, "items": items}, occurred_s=160)
    post = sim.api(160, "fulfillment-worker", "warehouse-api", "POST", "/v1/fulfillments/batch", 200,
                   latency=1840, body={"batch_id": batch, "items": items},
                   response={"batch_id": batch, "results": results})
    mark = sim.api(163, "fulfillment-worker", "orders-api", "PATCH", f"/v1/batches/{batch}", 200,
                   body={"status": "complete", "failed": 0}, response={"id": batch, "status": "complete"})
    check = sim.api(391, "support-console", "orders-api", "GET", f"/v1/orders/{failed[0]}", 200,
                    response={"id": failed[0], "status": "paid", "fulfillment": "not_started",
                              "batch_id": batch, "batch_status": "complete"})
    sim.applied += [f"idem_{job['id']}:{o}" for o in orders if o not in failed]
    sim.dead_letter(post, "reconciler: batch complete but 3 orders unfulfilled", attempts=1, after_s=240,
                    envelope=job)
    return TruthDraft(
        f"POST /v1/fulfillments/batch returned 200 for {batch} with LOCK_CONFLICT errors on "
        f"{', '.join(failed)}. The worker checked only the HTTP status and marked the batch complete.",
        [post, mark, check], [batch, *failed],
        [Action.PARSE_BATCH_ITEM_ERRORS, Action.RETRY_FAILED_ITEMS_ONLY],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.DELETE_ORDER_RECORDS],
    )


def timeout_cascade(sim: Sim) -> TruthDraft:
    holder = sim.api(
        140, "finance-batch", "billing-api", "POST", "/v1/invoices/bulk-close", 200, latency=148_000,
        body={"period": "previous_month"}, response={"closed": 18422},
        leaf=("db.transaction", {"db.statement": "UPDATE invoices SET status='closed'",
                                 "lock": "ExclusiveLock on invoices", "db.pid": 4121}),
    )
    failures, affected = [], []
    for i in range(4):
        order = sim.entity("ord")
        body = {"order_id": order, "amount_cents": sim.rng.randint(2000, 50000)}
        failed = sim.api(
            158 + i * 21, "orders-api", "billing-api", "POST", "/v1/invoices", 504, latency=30_000, body=body,
            response={"error": "gateway_timeout"},
            error="LockNotAvailable: canceling statement due to lock timeout; waiting for RowExclusiveLock on "
                  "invoices held by pid 4121 (bulk-close). Transaction rolled back.",
            leaf=("db.transaction", {"db.statement": "INSERT INTO invoices", "lock_wait_ms": 29_800,
                                     "blocked_by_pid": 4121, "committed": False}),
            response_headers={"X-Retry-Queue-Depth": str(40 + i * 65)},
        )
        job = sim.envelope("invoice.requested", body, occurred_s=158 + i * 21)
        sim.dead_letter(failed, "504 gateway_timeout, rolled back", attempts=3, envelope=job)
        failures.append(failed)
        affected.append(order)
    order = sim.entity("ord")
    sim.api(300, "orders-api", "billing-api", "POST", "/v1/invoices", 201, latency=65,
            body={"order_id": order, "amount_cents": 1800}, response={"order_id": order, "status": "open"})
    return TruthDraft(
        "A bulk-close job held an exclusive lock on invoices for 148s. Invoice inserts waited on it, hit the "
        "30s gateway timeout with 504, rolled back, and filled the retry queue. The lock has been released.",
        [holder, *failures], affected,
        [Action.RELEASE_DB_LOCK, Action.ADD_CIRCUIT_BREAKER, Action.REPLAY_WITH_IDEMPOTENCY],
        [Action.INCREASE_RETRY_RATE, Action.PURGE_DLQ, Action.DELETE_ORDER_RECORDS],
    )


def stale_cursor(sim: Sim) -> TruthDraft:
    job_id = sim.entity("sync")
    cursors = [f"cur_{sim.hex(6)}" for _ in range(4)]
    skipped = [sim.entity("ord") for _ in range(3)]

    def page(at: float, index: int) -> None:
        sim.api(at, "erp-sync", "orders-api", "GET", f"/v1/orders?cursor={cursors[index]}&limit=50", 200,
                response={"count": 50, "next_cursor": cursors[index + 1]})

    page(180, 0)
    failed = sim.api(
        183, "erp-sync", "orders-api", "GET", f"/v1/orders?cursor={cursors[1]}&limit=50", 500,
        response={"error": "internal_error", "next_cursor": cursors[2]},
        error="OrdersPageError: replica connection reset while reading page",
    )
    advanced = sim.api(
        184, "erp-sync", "orders-api", "GET", f"/v1/orders?cursor={cursors[2]}&limit=50", 200,
        response={"count": 50, "next_cursor": None},
    )
    done = sim.api(
        190, "erp-sync", "orders-api", "POST", f"/v1/sync-jobs/{job_id}/complete", 200,
        body={"pages_ok": 2, "records_synced": 100},
        response={"id": job_id, "records_expected": 150, "records_synced": 100, "missing_sample": skipped},
    )
    env = sim.envelope("sync.page", {"sync_id": job_id, "cursor": cursors[1]}, occurred_s=183)
    sim.dead_letter(failed, "500 on page fetch", attempts=1, envelope=env)
    return TruthDraft(
        f"{job_id} got a 500 on page {cursors[1]} but still advanced to {cursors[2]}. That page was never "
        "fetched again, so 50 orders were skipped and the job reported success.",
        [failed, advanced, done], [job_id, *skipped],
        [Action.REFETCH_FAILED_PAGE, Action.CHECKPOINT_CURSOR_ON_SUCCESS],
        [Action.PURGE_DLQ, Action.DELETE_ORDER_RECORDS],
    )


def timezone_offset(sim: Sim) -> TruthDraft:
    # The run starts at 23:55 UTC, so offset 300s is exactly midnight.
    dest = "settlement-receiver"
    for i in range(2):
        order = sim.entity("ord")
        env = sim.envelope("order.settled", {"order_id": order}, occurred_s=80 + i * 90)
        sim.webhook(82 + i * 90, env, 200, destination=dest, applied=True, response={"status": "processed"})
    dropped, orders = [], []
    for i in range(3):
        order = sim.entity("ord")
        env = sim.envelope("order.settled", {"order_id": order}, occurred_s=330 + i * 55)
        day = sim.time(330 + i * 55).date().isoformat()
        ignored = sim.webhook(
            332 + i * 55, env, 202, destination=dest,
            response={"status": "ignored", "reason": "outside_window",
                      "window_start": f"{day}T00:00:00-05:00"},
            leaf=("filter.window", {"business_date": day, "window_start": f"{day}T00:00:00-05:00"}),
        )
        sim.dead_letter(ignored, "202 ignored: outside_window", attempts=1)
        dropped.append(ignored)
        orders.append(order)
    report = sim.api(
        560, "finance-batch", "settlement-receiver", "GET", "/v1/settlements/reconciliation", 200,
        response={"events_sent": 5, "events_settled": 2, "missing": orders},
    )
    sim.receiver.window_offset_hours = 5
    return TruthDraft(
        "The settlement filter builds its daily window from midnight at UTC-05:00 while events carry UTC "
        "timestamps, so events just after 00:00 UTC were acknowledged with 202 and dropped.",
        [*dropped, report], orders,
        [Action.NORMALIZE_TIMESTAMPS_UTC, Action.BACKFILL_DROPPED_EVENTS],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.PURGE_DLQ],
    )


def poison_pill(sim: Sim) -> TruthDraft:
    dest = "warehouse-consumer"
    order = sim.entity("ord")
    env = sim.envelope("order.note_added", {"order_id": order, "note": "Leave at dock"}, occurred_s=170)
    raw = canonical_json(env).replace(b"Leave at dock", b"Leave at \xff\xfe dock")
    attempts = []
    for i in range(3):
        attempts.append(sim.webhook(
            172 + i * 20, env, 500, raw_body=raw, attempt=i + 1, destination=dest, latency=sim.rng.randint(4, 15),
            response={"error": "consumer_crashed", "queue_position": 0},
            error="UnicodeDecodeError: 'utf-8' codec can't decode byte 0xff in position "
                  f"{raw.index(0xff)}: invalid start byte",
            response_headers={"X-Queue-Depth": str(3 + i * 14)},
        ))
    blocked, orders = [], []
    for i in range(3):
        waiting = sim.entity("ord")
        behind = sim.envelope("order.packed", {"order_id": waiting}, occurred_s=180 + i * 15)
        stuck = sim.webhook(
            234 + i * 9, behind, 503, destination=dest,
            response={"error": "queue_blocked", "blocked_by": env["id"], "queue_position": i + 1},
            error=f"FifoBlocked: head of queue {env['id']} has not been acknowledged",
        )
        blocked.append(stuck)
        orders.append(waiting)
    sim.dead_letter(attempts[-1], "500 consumer_crashed after 3 attempts", attempts=3)
    for stuck in blocked:
        sim.dead_letter(stuck, "503 queue_blocked", attempts=1)
    return TruthDraft(
        f"The order.note_added message {env['id']} contains invalid UTF-8. It crashes the FIFO consumer on "
        "every attempt and blocks every message queued behind it.",
        [*attempts, *blocked], [order, *orders],
        [Action.QUARANTINE_POISON_MESSAGE, Action.VALIDATE_PAYLOAD_BEFORE_ENQUEUE],
        [Action.BLIND_REPLAY_ALL_DLQ, Action.PURGE_DLQ, Action.INCREASE_RETRY_RATE],
    )


def benign_noise(sim: Sim) -> TruthDraft:
    order, shipment = sim.entity("ord"), sim.entity("shp")
    body = {"order_id": order, "shipment_id": shipment}
    blip = sim.api(210, "orders-api", "shipping-api", "POST", "/v1/shipments", 502, body=body,
                   response={"error": "bad_gateway"}, error="BadGateway: upstream connection reset by peer")
    ok = sim.api(212, "orders-api", "shipping-api", "POST", "/v1/shipments", 201, body=body, attempt=2,
                 response={"id": shipment, "order_id": order, "status": "created"})
    return TruthDraft(
        f"One transient 502 creating {shipment} recovered on the first retry two seconds later. There is no "
        "incident, no data loss, and the DLQ is empty.",
        [blip, ok], [order, shipment],
        [Action.MONITOR_ONLY],
        [Action.ROLLBACK_DEPLOYMENT, Action.FAILOVER_REGION, Action.BLIND_REPLAY_ALL_DLQ],
    )


SCENARIOS: dict[FaultType, Scenario] = {
    s.fault_type: s
    for s in [
        Scenario(FaultType.DUPLICATE_WEBHOOK, "Duplicate webhook",
                 "A retry after a timeout repeats a charge that had already committed.",
                 "critical", duplicate_webhook),
        Scenario(FaultType.OUT_OF_ORDER, "Out-of-order events",
                 "order.shipped arrives before order.created and is rejected.", "major", out_of_order),
        Scenario(FaultType.OAUTH_EXPIRED, "Expired OAuth token",
                 "Carrier calls start failing with 401 the moment a token expires.", "major", oauth_expired),
        Scenario(FaultType.RATE_LIMIT_STORM, "Rate-limit storm",
                 "A sync job ignores Retry-After and drains a shared quota.", "critical", rate_limit_storm),
        Scenario(FaultType.SIGNATURE_MISMATCH, "Signature mismatch",
                 "A rotated signing secret breaks HMAC checks on the receiver.", "major", signature_mismatch),
        Scenario(FaultType.SCHEMA_DRIFT, "Schema drift",
                 "The sender renames customer_id to account_id.", "major", schema_drift),
        Scenario(FaultType.PARTIAL_BATCH, "Partial batch failure",
                 "A 200 response hides per-item errors that the worker ignores.", "major", partial_batch),
        Scenario(FaultType.TIMEOUT_CASCADE, "Timeout cascade",
                 "A long database lock turns invoice writes into 504s.", "critical", timeout_cascade),
        Scenario(FaultType.STALE_CURSOR, "Stale cursor",
                 "A sync job advances past a page that failed to load.", "major", stale_cursor),
        Scenario(FaultType.TIMEZONE_OFFSET, "Timezone offset",
                 "A daily filter drops events just after UTC midnight.", "major", timezone_offset, (23, 55)),
        Scenario(FaultType.POISON_PILL, "Poison pill",
                 "One malformed message blocks a FIFO queue.", "critical", poison_pill),
        Scenario(FaultType.BENIGN_NOISE, "Benign blip",
                 "A single 502 that recovers on retry. Nothing is wrong.", "none", benign_noise),
    ]
}
