"""Persist a simulated run."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AppliedMutation, DLQItem, ScenarioRun, TraceSpan, WebhookEvent
from app.simulator.builder import SimulatedRun


async def save_run(session: AsyncSession, sim: SimulatedRun) -> ScenarioRun:
    run = ScenarioRun(
        fault_type=sim.fault_type, seed=sim.seed, noise=sim.noise, started_at=sim.started_at,
        ground_truth=sim.ground_truth.model_dump(mode="json"), receiver_config=sim.receiver.model_dump(),
    )
    session.add(run)
    await session.flush()
    for e in sim.events:
        session.add(WebhookEvent(
            run_id=run.id, request_id=e.request_id, at=e.at, kind=e.kind, source=e.source,
            destination=e.destination, method=e.method, endpoint=e.endpoint, status_code=e.status_code,
            latency_ms=e.latency_ms, attempt=e.attempt, event_type=e.event_type, event_id=e.event_id,
            trace_id=e.trace_id, entity_ids=e.entity_ids, request_headers=e.request_headers,
            request_body=e.request_body, response_headers=e.response_headers,
            response_body=e.response_body, error_stack=e.error_stack,
        ))
        session.add_all(
            TraceSpan(run_id=run.id, request_id=e.request_id, trace_id=e.trace_id, **vars(span))
            for span in e.spans
        )
    session.add_all(
        DLQItem(
            run_id=run.id, dlq_id=d.dlq_id, request_id=d.origin.request_id, event_type=d.event_type,
            event_id=d.event_id, raw_body=d.raw_body, headers=d.headers, reason=d.reason,
            attempts=d.attempts, enqueued_at=d.enqueued_at,
        )
        for d in sim.dlq
    )
    session.add_all(
        AppliedMutation(run_id=run.id, idempotency_key=key, source="traffic") for key in sim.applied_keys
    )
    await session.commit()
    return run
