import asyncio
from collections import Counter

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain import FaultType, NoiseLevel
from app.models import AppliedMutation, DLQItem
from app.simulator.engine import generate
from app.simulator.receiver import (
    SIGNATURE_HEADER,
    Delivery,
    Outcome,
    ReceiverConfig,
    ReplayBatch,
    canonical_json,
    deliver,
    sign,
    simulate,
)
from app.simulator.replay import RunNotFound, UnknownDlqItems, dry_run, execute
from app.simulator.store import save_run

Sessions = async_sessionmaker[AsyncSession]
SECRET = "whsec_test"


def delivery(event_id: str, orders: list[str] | None = None) -> Delivery:
    data = {"items": [{"order_id": o} for o in orders]} if orders else {"order_id": "ord_1"}
    raw = canonical_json({"id": event_id, "type": "order.created", "data": data})
    return Delivery("order.created", event_id, raw, {SIGNATURE_HEADER: sign(SECRET, raw)})


deliveries = st.lists(
    st.builds(
        delivery, st.sampled_from(["evt_a", "evt_b", "evt_c"]),
        st.none() | st.lists(st.sampled_from(["ord_1", "ord_2", "ord_3"]), min_size=1, max_size=4),
    ),
    max_size=25,
)


# --- pure receiver ---------------------------------------------------------------------------------
@given(deliveries)
def test_no_key_is_ever_applied_twice(items: list[Delivery]) -> None:
    verdicts = simulate(items, ReceiverConfig(signing_secret=SECRET), [])
    applied = Counter(k for v in verdicts for k in v.new_keys)
    assert all(n == 1 for n in applied.values())


@given(deliveries)
def test_replaying_everything_again_changes_nothing(items: list[Delivery]) -> None:
    config, batch = ReceiverConfig(signing_secret=SECRET), ReplayBatch()
    for d in items:
        deliver(d, config, batch)
    after_first = set(batch.applied)
    second = [deliver(d, config, batch) for d in items]
    assert batch.applied == after_first
    assert all(v.outcome is Outcome.WOULD_DUPLICATE and not v.new_keys for v in second)


@given(deliveries, st.sets(st.sampled_from(["idem_evt_a", "idem_evt_b:ord_1"])))
def test_simulate_leaves_the_callers_ledger_alone(items: list[Delivery], ledger: set[str]) -> None:
    before = set(ledger)
    simulate(items, ReceiverConfig(signing_secret=SECRET), ledger)
    assert ledger == before


@given(st.binary(max_size=60))
def test_arbitrary_bytes_are_rejected_without_crashing(raw: bytes) -> None:
    d = Delivery("order.created", "evt_x", raw, {SIGNATURE_HEADER: sign(SECRET, raw)})
    [verdict] = simulate([d], ReceiverConfig(signing_secret=SECRET), [])
    assert verdict.outcome is Outcome.WOULD_FAIL_VALIDATION
    assert not verdict.new_keys


def test_tampered_body_fails_the_signature_check() -> None:
    good = delivery("evt_a")
    bad = Delivery(good.event_type, good.event_id, good.raw_body + b" ", good.headers)
    [verdict] = simulate([bad], ReceiverConfig(signing_secret=SECRET), [])
    assert verdict.reason == "signature_mismatch"


# --- against Postgres ------------------------------------------------------------------------------
async def seed_run(sessions: Sessions, fault: FaultType, seed: int = 1) -> tuple[str, list[str]]:
    sim = generate(fault, seed, NoiseLevel.LOW)
    async with sessions() as s:
        run = await save_run(s, sim)
    return run.id, [d.dlq_id for d in sim.dlq]


async def ledger(sessions: Sessions, run_id: str) -> list[str]:
    async with sessions() as s:
        return list(await s.scalars(
            select(AppliedMutation.idempotency_key).where(AppliedMutation.run_id == run_id)
        ))


async def statuses(sessions: Sessions, run_id: str) -> Counter[str]:
    async with sessions() as s:
        return Counter(await s.scalars(select(DLQItem.status).where(DLQItem.run_id == run_id)))


@given(
    fault=st.sampled_from([f for f in FaultType if f is not FaultType.BENIGN_NOISE]),
    seed=st.integers(0, 500), data=st.data(),
)
@settings(max_examples=25, deadline=None)
async def test_any_replay_sequence_applies_each_mutation_once(
    sessions: Sessions, fault: FaultType, seed: int, data: st.DataObject
) -> None:
    run_id, ids = await seed_run(sessions, fault, seed)
    before = await ledger(sessions, run_id)
    applied: list[str] = []
    for _ in range(data.draw(st.integers(1, 4))):
        chosen = data.draw(st.lists(st.sampled_from(ids), min_size=1, max_size=6))
        async with sessions() as s:
            predicted = await dry_run(s, run_id, chosen)
            pending = set(await s.scalars(
                select(DLQItem.dlq_id).where(DLQItem.run_id == run_id, DLQItem.status == "pending")
            ))
        async with sessions() as s:
            actual = await execute(s, run_id, chosen)
        if set(chosen) <= pending:  # the dry run told the truth
            assert [(p.dlq_id, p.outcome, p.applied_keys) for p in predicted] == [
                (a.dlq_id, a.outcome, a.applied_keys) for a in actual
            ]
        applied += [k for r in actual for k in r.applied_keys]
    after = await ledger(sessions, run_id)
    assert len(after) == len(set(after))
    assert not set(applied) & set(before)
    assert sorted(after) == sorted(before + applied)


async def test_dry_run_writes_nothing(sessions: Sessions) -> None:
    run_id, ids = await seed_run(sessions, FaultType.TIMEOUT_CASCADE)
    before = await ledger(sessions, run_id)
    async with sessions() as s:
        assert {r.outcome for r in await dry_run(s, run_id, ids)} == {Outcome.WOULD_SUCCEED}
    assert await ledger(sessions, run_id) == before
    assert await statuses(sessions, run_id) == {"pending": 4}


async def test_concurrent_replays_apply_once(sessions: Sessions) -> None:
    run_id, ids = await seed_run(sessions, FaultType.TIMEOUT_CASCADE)
    before = await ledger(sessions, run_id)

    async def replay() -> list[str]:
        async with sessions() as s:
            return [k for r in await execute(s, run_id, ids) for k in r.applied_keys]

    results = await asyncio.gather(*(replay() for _ in range(5)))
    assert sorted(len(r) for r in results) == [0, 0, 0, 0, len(ids)]
    assert len(await ledger(sessions, run_id)) == len(before) + len(ids)
    # The unique constraint alone would allow a losing request to overwrite "replayed" here. The run
    # lock is what makes the losers see the winner's result.
    assert await statuses(sessions, run_id) == {"replayed": len(ids)}


async def test_duplicate_charge_is_suppressed(sessions: Sessions) -> None:
    run_id, ids = await seed_run(sessions, FaultType.DUPLICATE_WEBHOOK)
    before = await ledger(sessions, run_id)
    async with sessions() as s:
        [result] = await execute(s, run_id, ids)
    assert (result.outcome, result.result) == (Outcome.WOULD_DUPLICATE, "deduplicated")
    assert await ledger(sessions, run_id) == before


async def test_partial_batch_applies_only_the_missing_items(sessions: Sessions) -> None:
    run_id, ids = await seed_run(sessions, FaultType.PARTIAL_BATCH)
    async with sessions() as s:
        [result] = await execute(s, run_id, ids)
    assert result.result == "applied"
    assert (len(result.applied_keys), len(result.duplicate_keys)) == (3, 5)


async def test_poison_message_stays_pending_and_others_go_through(sessions: Sessions) -> None:
    run_id, ids = await seed_run(sessions, FaultType.POISON_PILL)
    async with sessions() as s:
        results = await execute(s, run_id, ids)
    assert Counter(r.result for r in results) == {"blocked": 1, "applied": 3}
    assert await statuses(sessions, run_id) == {"pending": 1, "replayed": 3}


async def test_quota_lets_a_storm_drain_in_batches(sessions: Sessions) -> None:
    run_id, ids = await seed_run(sessions, FaultType.RATE_LIMIT_STORM)
    remaining = []
    for _ in range(2):
        async with sessions() as s:
            pending = list(await s.scalars(
                select(DLQItem.dlq_id).where(DLQItem.run_id == run_id, DLQItem.status == "pending")
            ))
            await execute(s, run_id, pending)
        remaining.append((await statuses(sessions, run_id))["pending"])
    assert remaining == [2, 0]


async def test_unknown_run_and_items_are_errors(sessions: Sessions) -> None:
    run_id, _ = await seed_run(sessions, FaultType.OUT_OF_ORDER)
    async with sessions() as s:
        with pytest.raises(RunNotFound):
            await dry_run(s, "nope", ["dlq_001"])
        with pytest.raises(UnknownDlqItems, match="dlq_999"):
            await execute(s, run_id, ["dlq_001", "dlq_999"])
    assert await statuses(sessions, run_id) == {"pending": 1}
