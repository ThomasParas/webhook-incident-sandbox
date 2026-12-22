"""Dead-letter replay: a dry run that predicts, and a safe replay that applies.

Both load the same state and call `receiver.deliver`. Only `execute` writes.
"""

from datetime import UTC, datetime

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AppliedMutation, DLQItem, ScenarioRun
from app.simulator.receiver import Delivery, Outcome, ReceiverConfig, ReplayBatch, deliver


class RunNotFound(LookupError):
    pass


class UnknownDlqItems(LookupError):
    def __init__(self, missing: list[str]) -> None:
        super().__init__(f"No such DLQ items: {', '.join(missing)}")


class ReplayResult(BaseModel):
    dlq_id: str
    outcome: Outcome
    reason: str
    detail: str
    # What `execute` did: "applied", "deduplicated", "blocked" or "already_resolved". None on a dry run.
    result: str | None = None
    applied_keys: list[str] = []
    duplicate_keys: list[str] = []


async def _load(
    session: AsyncSession, run_id: str, dlq_ids: list[str], *, lock: bool
) -> tuple[ReceiverConfig, list[DLQItem], ReplayBatch]:
    query = select(ScenarioRun).where(ScenarioRun.id == run_id)
    run = await session.scalar(query.with_for_update() if lock else query)
    if run is None:
        raise RunNotFound(run_id)
    wanted = set(dlq_ids)
    # Queue order, whatever order the caller listed them in.
    items = list(await session.scalars(
        select(DLQItem).where(DLQItem.run_id == run_id, DLQItem.dlq_id.in_(wanted)).order_by(DLQItem.dlq_id)
        .execution_options(populate_existing=True)
    ))
    if missing := sorted(wanted - {i.dlq_id for i in items}):
        raise UnknownDlqItems(missing)
    applied = await session.scalars(
        select(AppliedMutation.idempotency_key).where(AppliedMutation.run_id == run_id)
    )
    return ReceiverConfig.model_validate(run.receiver_config), items, ReplayBatch(applied=set(applied))


def _delivery(item: DLQItem) -> Delivery:
    return Delivery(item.event_type, item.event_id, item.raw_body, item.headers)


async def dry_run(session: AsyncSession, run_id: str, dlq_ids: list[str]) -> list[ReplayResult]:
    config, items, batch = await _load(session, run_id, dlq_ids, lock=False)
    results = []
    for item in items:
        v = deliver(_delivery(item), config, batch)
        results.append(ReplayResult(
            dlq_id=item.dlq_id, outcome=v.outcome, reason=v.reason, detail=v.detail,
            applied_keys=list(v.new_keys), duplicate_keys=list(v.duplicate_keys),
        ))
    return results


async def execute(session: AsyncSession, run_id: str, dlq_ids: list[str]) -> list[ReplayResult]:
    """Replay with idempotency enforced.

    Deliveries the receiver would reject are blocked and stay pending. Mutations already in the ledger
    are skipped, so a partly applied batch only gets its missing items.
    """
    config, items, batch = await _load(session, run_id, dlq_ids, lock=True)
    results = []
    for item in items:
        if item.status != "pending":
            results.append(ReplayResult(
                dlq_id=item.dlq_id, outcome=Outcome.WOULD_DUPLICATE, reason="already_resolved",
                detail=f"Item was already {item.status}.", result="already_resolved",
            ))
            continue
        v = deliver(_delivery(item), config, batch)
        inserted: list[str] = []
        if v.new_keys:
            inserted = list(await session.scalars(
                insert(AppliedMutation)
                .values([{"run_id": run_id, "idempotency_key": k, "source": "replay"} for k in v.new_keys])
                .on_conflict_do_nothing(index_elements=["run_id", "idempotency_key"])
                .returning(AppliedMutation.idempotency_key)
            ))
        if v.outcome is Outcome.WOULD_FAIL_VALIDATION:
            result = "blocked"
        else:
            result = "applied" if inserted else "deduplicated"
            item.status = "replayed" if inserted else "deduplicated"
            item.replayed_at = datetime.now(UTC)
        item.last_result = f"{result}: {v.detail}"
        results.append(ReplayResult(
            dlq_id=item.dlq_id, outcome=v.outcome, reason=v.reason, detail=v.detail, result=result,
            applied_keys=inserted, duplicate_keys=list(v.duplicate_keys),
        ))
    await session.commit()
    return results
