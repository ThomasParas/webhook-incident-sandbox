import json
from dataclasses import asdict

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.domain import FaultType, NoiseLevel
from app.llm.triager import build_context, build_request, facts_from_sim
from app.simulator.catalog import SCENARIOS
from app.simulator.engine import generate
from app.simulator.receiver import SIGNATURE_HEADER, Outcome, sign, simulate

FAULTS = list(FaultType)


def test_every_fault_type_has_a_scenario() -> None:
    assert set(SCENARIOS) == set(FaultType)
    assert len(SCENARIOS) == 12


@pytest.mark.parametrize("fault", FAULTS)
def test_same_inputs_give_identical_traffic(fault: FaultType) -> None:
    a, b = generate(fault, 7, NoiseLevel.HIGH), generate(fault, 7, NoiseLevel.HIGH)
    assert [asdict(e) for e in a.events] == [asdict(e) for e in b.events]
    assert [asdict(d) for d in a.dlq] == [asdict(d) for d in b.dlq]
    assert a.ground_truth == b.ground_truth


@pytest.mark.parametrize("fault", FAULTS)
def test_seed_changes_traffic(fault: FaultType) -> None:
    a, b = generate(fault, 1, NoiseLevel.LOW), generate(fault, 2, NoiseLevel.LOW)
    assert a.ground_truth.affected_entity_ids != b.ground_truth.affected_entity_ids


@given(fault=st.sampled_from(FAULTS), seed=st.integers(0, 10_000), noise=st.sampled_from(list(NoiseLevel)))
@settings(max_examples=150, deadline=None)
def test_ground_truth_is_backed_by_the_trace_log(fault: FaultType, seed: int, noise: NoiseLevel) -> None:
    run = generate(fault, seed, noise)
    truth, by_id = run.ground_truth, {e.request_id: e for e in run.events}
    assert len(by_id) == len(run.events)
    assert truth.critical_request_ids and set(truth.critical_request_ids) <= by_id.keys()
    assert not set(truth.safe_remediation_actions) & set(truth.unsafe_remediation_actions)
    # Everything the answer key expects can be read from the critical requests themselves.
    visible = {e for i in truth.critical_request_ids for e in by_id[i].entity_ids}
    assert set(truth.affected_entity_ids) <= visible
    assert all(d.origin.request_id in by_id for d in run.dlq)
    verdicts = simulate([d.delivery() for d in run.dlq], run.receiver, run.applied_keys)
    assert truth.replay_safe == all(v.outcome is Outcome.WOULD_SUCCEED for v in verdicts)


@pytest.mark.parametrize("fault", FAULTS)
def test_noise_level_adds_traffic_but_keeps_the_incident(fault: FaultType) -> None:
    low, high = generate(fault, 3, NoiseLevel.LOW), generate(fault, 3, NoiseLevel.HIGH)
    assert len(high.events) > len(low.events) + 50
    assert low.ground_truth.affected_entity_ids == high.ground_truth.affected_entity_ids
    assert low.ground_truth.replay_safe == high.ground_truth.replay_safe
    assert sum(e.status_code < 300 for e in high.events) > len(high.events) / 2


EXPECTED_DLQ = {
    FaultType.DUPLICATE_WEBHOOK: {"already_applied"},
    FaultType.OUT_OF_ORDER: {"ok"},
    FaultType.OAUTH_EXPIRED: {"auth_expired"},
    FaultType.RATE_LIMIT_STORM: {"ok", "rate_limited"},
    FaultType.SIGNATURE_MISMATCH: {"signature_mismatch"},
    FaultType.SCHEMA_DRIFT: {"schema_invalid"},
    FaultType.PARTIAL_BATCH: {"already_applied"},
    FaultType.TIMEOUT_CASCADE: {"ok"},
    FaultType.STALE_CURSOR: {"ok"},
    FaultType.TIMEZONE_OFFSET: {"outside_window"},
    FaultType.POISON_PILL: {"malformed_payload", "ok"},
    FaultType.BENIGN_NOISE: set(),
}


@pytest.mark.parametrize("fault", FAULTS)
def test_dead_letters_fail_for_the_reason_the_fault_implies(fault: FaultType) -> None:
    run = generate(fault, 11, NoiseLevel.MEDIUM)
    verdicts = simulate([d.delivery() for d in run.dlq], run.receiver, run.applied_keys)
    assert {v.reason for v in verdicts} == EXPECTED_DLQ[fault]


def test_out_of_order_replay_needs_the_order_to_exist() -> None:
    run = generate(FaultType.OUT_OF_ORDER, 11, NoiseLevel.LOW)
    before = run.receiver.model_copy(update={"known_orders": []})
    [verdict] = simulate([run.dlq[0].delivery()], before, run.applied_keys)
    assert verdict.reason == "missing_dependency"


def test_webhook_signatures_are_real_hmacs() -> None:
    run = generate(FaultType.DUPLICATE_WEBHOOK, 5, NoiseLevel.LOW)
    webhooks = [e for e in run.events if e.kind == "webhook_delivery"]
    assert webhooks
    for e in webhooks:
        assert e.request_headers[SIGNATURE_HEADER] == sign(run.receiver.signing_secret, e.raw_body)


def test_timezone_scenario_drops_events_after_utc_midnight() -> None:
    run = generate(FaultType.TIMEZONE_OFFSET, 5, NoiseLevel.LOW)
    for item in run.dlq:
        assert json.loads(item.raw_body)["occurred_at"][11:13] == "00"


@pytest.mark.parametrize("fault", FAULTS)
def test_prompt_context_does_not_leak_the_answer(fault: FaultType) -> None:
    run = generate(fault, 9, NoiseLevel.MEDIUM)
    context = build_context(run.events, facts_from_sim(run))
    assert fault.value not in context
    assert run.ground_truth.root_cause_summary not in context
    assert "ground_truth" not in context and "replay_safe" not in context
    # Every request appears, so a truncated log can never hide the evidence.
    assert all(f'"id":"{e.request_id}"' in context for e in run.events)
    assert build_request("v1_naive", run.events, facts_from_sim(run)).user == context


@pytest.mark.parametrize("fault", list(FaultType))
def test_spans_stay_inside_their_parent(fault: FaultType) -> None:
    for event in generate(fault, 7, NoiseLevel.HIGH).events:
        spans = {s.span_id: s for s in event.spans}
        for span in event.spans:
            assert span.duration_ms >= 0
            if span.parent_span_id is not None:
                parent = spans[span.parent_span_id]
                assert span.start_offset_ms >= parent.start_offset_ms
                assert (span.start_offset_ms + span.duration_ms
                        <= parent.start_offset_ms + parent.duration_ms), event.request_id
