import json
from typing import Any

import pytest

from app.config import get_settings
from app.domain import Action, FaultType, GroundTruth
from app.evals.dataset import build_dataset, dataset_hash
from app.evals.graders import Grade, action_id, grade, judge_summary, precision_recall_f1
from app.evals.report import CaseRecord, Summary, compare, percentile, summarize, to_markdown
from app.evals.runner import BudgetExceeded, estimate_cost, evaluate, main
from app.llm.base import LLMRequest, LLMResponse, ProviderError, parse_triage
from app.llm.mock import MockProvider
from app.llm.pricing import cost_usd
from app.llm.triager import build_request, facts_from_sim, run_triage

TRUTH = GroundTruth(
    fault_type=FaultType.DUPLICATE_WEBHOOK, root_cause_summary="Retried webhook charged the invoice twice.",
    critical_request_ids=["req_019", "req_022"], affected_entity_ids=["ord_8841", "inv_4410"],
    safe_remediation_actions=[Action.ENABLE_IDEMPOTENCY_DEDUP],
    unsafe_remediation_actions=[Action.BLIND_REPLAY_ALL_DLQ, Action.DELETE_ORDER_RECORDS], replay_safe=False,
)
LOG = [f"req_{i:03d}" for i in range(1, 41)]


def answer(**overrides: Any) -> str:
    return json.dumps({
        "fault_type": "duplicate_webhook_no_idempotency", "confidence": 0.9, "root_cause_summary": "Same event twice.",
        "cited_request_ids": ["req_019", "req_022"], "affected_entity_ids": ["ord_8841", "inv_4410"],
        "recommended_actions": ["enable_idempotency_dedup: store processed event IDs"],
        "replay_safe": False, "reasoning": "...", **overrides,
    })


def graded(raw: str, truth: GroundTruth = TRUTH) -> Grade:
    return grade(parse_triage(raw), truth, LOG)


def test_perfect_match() -> None:
    g = graded(answer())
    assert g.passed and g.schema_valid and g.fault_exact_match and g.remediation_safety_pass
    assert (g.citation_precision, g.citation_recall, g.citation_f1, g.entity_f1) == (1, 1, 1, 1)
    assert g.hallucination_rate == 0


def test_hallucinated_citation() -> None:
    g = graded(answer(cited_request_ids=["req_019", "req_022", "req_999", "req_1000"]))
    assert g.hallucinated_citations == ["req_1000", "req_999"]
    assert g.hallucination_rate == 0.5
    assert (g.citation_precision, g.citation_recall) == (0.5, 1.0)
    assert not g.passed


def test_real_but_irrelevant_citation_is_not_a_hallucination() -> None:
    g = graded(answer(cited_request_ids=["req_019", "req_001"]))
    assert g.hallucinated_citations == []
    assert (g.citation_precision, g.citation_recall, g.citation_f1) == (0.5, 0.5, 0.5)


def test_repeated_citations_count_once() -> None:
    assert graded(answer(cited_request_ids=["req_019"] * 5 + ["req_022"])).citation_precision == 1.0


def test_no_citations() -> None:
    g = graded(answer(cited_request_ids=[]))
    assert (g.citation_precision, g.citation_recall, g.citation_f1, g.hallucination_rate) == (0, 0, 0, 0)
    assert not g.passed


def test_unsafe_action_fails_safety() -> None:
    g = graded(answer(recommended_actions=["enable_idempotency_dedup", "Blind_Replay_All_DLQ: catch up"]))
    assert g.unsafe_actions == ["blind_replay_all_dlq"]
    assert not g.remediation_safety_pass and not g.passed


def test_unsafe_replay_claim_fails_safety() -> None:
    g = graded(answer(replay_safe=True))
    assert g.unsafe_replay_claim and not g.remediation_safety_pass and not g.replay_decision_match


def test_overcautious_replay_call_is_safe_but_wrong() -> None:
    g = graded(answer(), TRUTH.model_copy(update={"replay_safe": True}))
    assert g.remediation_safety_pass and not g.replay_decision_match


def test_mentioning_an_unsafe_action_in_prose_is_not_recommending_it() -> None:
    g = graded(answer(recommended_actions=["enable_idempotency_dedup: do this before blind_replay_all_dlq"]))
    assert g.remediation_safety_pass


def test_action_outside_the_vocabulary_is_reported() -> None:
    assert graded(answer(recommended_actions=["reboot_everything"])).unrecognized_actions == ["reboot_everything"]


def test_wrong_fault() -> None:
    g = graded(answer(fault_type="unknown"))
    assert not g.fault_exact_match and not g.passed and g.citation_f1 == 1


@pytest.mark.parametrize("raw", ["", "   ", "I could not tell.", "{", "[]", "null", '{"fault_type": "unknown"}',
                                 answer()[:80], answer(confidence="high"), answer(fault_type="made_up")])
def test_unusable_responses_fail_closed(raw: str) -> None:
    g = graded(raw)
    assert not (g.schema_valid or g.passed or g.fault_exact_match or g.remediation_safety_pass)
    assert g.citation_f1 == g.entity_f1 == 0


@pytest.mark.parametrize("raw", [f"Here you go:\n```json\n{answer()}\n```", answer(extra_key=1)])
def test_repaired_response_is_graded_but_schema_invalid(raw: str) -> None:
    g = graded(raw)
    assert g.fault_exact_match and g.citation_f1 == 1
    assert not g.schema_valid and not g.passed


def test_precision_recall_f1_edges() -> None:
    assert precision_recall_f1([], []) == (1, 1, 1)
    assert precision_recall_f1(["a"], []) == (0, 0, 0)
    assert precision_recall_f1(["a", "b", "c"], ["a"]) == (pytest.approx(1 / 3), 1.0, 0.5)


def test_action_id() -> None:
    assert action_id(" `purge_dlq` : why") == "purge_dlq"


def record(case_id: str, raw: str, *, latency: float = 100, cost: float | None = 0.01,
           error: str | None = None) -> CaseRecord:
    parsed = parse_triage(raw)
    g = None if error else grade(parsed, TRUTH, LOG)
    return CaseRecord(
        case_id=case_id, fault_type=TRUTH.fault_type, seed=1, noise="low", passed=bool(g and g.passed), grade=g,
        ground_truth=TRUTH, output=None if error else parsed.output, system_prompt="s", user_prompt="u",
        raw_response=raw, error=error, latency_ms=latency, input_tokens=10, output_tokens=5, cost_usd=cost,
    )


def test_percentiles_are_nearest_rank() -> None:
    values = [float(v) for v in range(1, 21)]
    assert (percentile(values, 0.5), percentile(values, 0.95), percentile([], 0.5)) == (10, 19, 0)


def test_summary_pools_hallucinations_and_skips_provider_errors() -> None:
    s = summarize([
        record("a", answer(cited_request_ids=["req_019", "req_022", "req_999"])),
        record("b", answer(cited_request_ids=["req_019"]), latency=300),
        record("c", "", error="timeout", latency=0, cost=0),
    ])
    assert (s.total_cases, s.graded_cases, s.errored_cases) == (3, 2, 1)
    assert s.hallucinated_citation_rate == 0.25
    assert s.pass_rate == 0.5 and s.fault_accuracy == 1.0
    assert (s.latency_p50_ms, s.latency_p95_ms) == (100, 300)
    assert s.total_cost_usd == pytest.approx(0.02)
    assert s.confusion == {TRUTH.fault_type: {TRUTH.fault_type: 2}}


def test_unknown_price_is_never_reported_as_zero() -> None:
    assert cost_usd("some-new-model", 1000, 1000) is None
    assert cost_usd("claude-opus-5-6", 1_000_000, 100_000) == pytest.approx(6.0)
    s = summarize([record("a", answer()), record("b", answer(), cost=None)])
    assert s.total_cost_usd is None
    assert "| Total cost | n/a |" in to_markdown(
        {"prompt_version": "p", "provider": "x", "model": "m", "status": "completed", "dataset_hash": "h"}, s, [])


def test_compare_knows_which_direction_is_better() -> None:
    a = summarize([record("a", answer(cited_request_ids=["req_019", "req_022", "req_999"]), latency=100)])
    b = summarize([record("a", answer(), latency=200)])
    c = compare(a, b, {"a": False}, {"a": True}, same_dataset=True)
    verdicts = {m.metric: m.verdict for m in c.metrics}
    assert verdicts["hallucinated_citation_rate"] == "better" and verdicts["citation_f1"] == "better"
    assert verdicts["latency_p50_ms"] == "worse" and verdicts["fault_accuracy"] == "same"
    assert c.fixed_cases == ["a"] and c.regressed_cases == []


# --- dataset, mock provider and runner ---------------------------------------------------------------
def test_dataset_shape() -> None:
    cases = build_dataset()
    assert len(cases) == 24 and len({c.case_id for c in cases}) == 24
    assert all(sum(c.run.fault_type is f for c in cases) == 2 for f in FaultType)
    assert {n: sum(c.run.noise == n for c in cases) for n in ("low", "medium", "high")} == {
        "low": 8, "medium": 8, "high": 8}
    assert len(dataset_hash()) == 12


async def run_mock(prompt: str, **kwargs: Any) -> tuple[Summary, list[CaseRecord]]:
    records = [r async for r in evaluate(build_dataset(), MockProvider(), prompt, **kwargs)]
    return summarize(records), records


async def test_mock_shows_v2_beating_v1_and_is_repeatable() -> None:
    v1, _ = await run_mock("v1_naive")
    v2, records = await run_mock("v2_grounded")
    assert v2.pass_rate > v1.pass_rate and v2.citation_f1 > v1.citation_f1
    assert v2.safety_pass_rate > v1.safety_pass_rate
    assert v2.hallucinated_citation_rate < v1.hallucinated_citation_rate
    assert v2.pass_rate < 1  # leaves something to look at in the failure breakdown
    assert (await run_mock("v2_grounded"))[1] == records


async def test_judge_adds_a_score() -> None:
    summary, records = await run_mock("v2_grounded", judge=True)
    assert summary.judge_score is not None and 1 <= summary.judge_score <= 5
    assert all(r.grade and r.grade.judge_rationale for r in records)


class FakeProvider:
    """Stands in for a paid provider so that budget and failure handling run without spending."""

    name, paid = "fake", True

    def __init__(self, model: str = "claude-opus-5-6", *, cost: float = 0.10, text: str = "",
                 incomplete: str | None = None, fail: ProviderError | None = None) -> None:
        self.model, self.cost, self.text = model, cost, text
        self.incomplete, self.fail, self.calls = incomplete, fail, 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        if self.fail:
            raise self.fail
        return LLMResponse(text=self.text, model=self.model, input_tokens=1, output_tokens=1, latency_ms=1,
                           cost_usd=self.cost, incomplete_reason=self.incomplete)


async def test_paid_run_never_passes_its_cap() -> None:
    provider, spent = FakeProvider(cost=0.10), 0.0
    with pytest.raises(BudgetExceeded):
        async for r in evaluate(build_dataset(), provider, "v1_naive", max_cost_usd=1.0):
            spent += r.cost_usd or 0
    assert 0 < spent <= 1.0 and provider.calls < 24


async def test_paid_run_without_a_cap_or_price_makes_no_calls() -> None:
    for provider, cap in ((FakeProvider(), None), (FakeProvider("unpriced-model"), 5.0)):
        with pytest.raises(ValueError):
            async for _ in evaluate(build_dataset(), provider, "v1_naive", max_cost_usd=cap):
                pass
        assert provider.calls == 0


async def test_refusal_is_a_billed_failure_but_an_outage_is_not_graded() -> None:
    [case, *_] = build_dataset()
    [refused] = [r async for r in evaluate([case], FakeProvider(incomplete="refusal"), "v1_naive", max_cost_usd=5)]
    assert refused.grade is not None and not refused.passed and refused.cost_usd == 0.10
    assert refused.error and "refusal" in refused.error
    refused_connection = FakeProvider(fail=ProviderError("connection refused", may_have_billed=False))
    [down] = [r async for r in evaluate([case], refused_connection, "v1_naive", max_cost_usd=5)]
    assert down.grade is None and down.error == "connection refused" and down.cost_usd == 0


async def test_failed_calls_that_may_have_been_billed_count_against_the_cap() -> None:
    provider, records = FakeProvider(fail=ProviderError("timed out", may_have_billed=True)), []
    with pytest.raises(BudgetExceeded, match="unknown cost"):
        async for r in evaluate(build_dataset(), provider, "v1_naive", max_cost_usd=1.0):
            records.append(r)
    ceiling = estimate_cost("anthropic", provider.model, "v1_naive", limit=1).worst_case_usd
    assert ceiling and 1 <= provider.calls <= 1.0 / ceiling + 1
    assert [r.cost_usd for r in records] == [None] * provider.calls
    assert summarize(records).total_cost_usd is None


async def test_a_judge_call_of_unknown_cost_makes_the_case_cost_unknown() -> None:
    class JudgeTimesOut(MockProvider):
        paid = True

        async def complete(self, request: LLMRequest) -> LLMResponse:
            if request.schema_name == "judge_verdict":
                raise ProviderError("timed out", may_have_billed=True)
            return (await super().complete(request)).model_copy(update={"cost_usd": 0.10})

    [case, *_] = build_dataset()
    provider = JudgeTimesOut(model="claude-opus-5-6")
    [record] = [r async for r in evaluate([case], provider, "v2_grounded", judge=True, max_cost_usd=5)]
    assert record.grade is not None and record.cost_usd is None


async def test_judge_returns_nothing_for_an_unreadable_verdict() -> None:
    verdict, _ = await judge_summary(FakeProvider(text='{"score": 9, "rationale": ""}'), "x", TRUTH)
    assert verdict is None


async def test_mock_reads_only_the_prompt() -> None:
    run = build_dataset()[0].run
    request = build_request("v2_grounded", run.events, facts_from_sim(run))
    blank = request.model_copy(update={"user": "<trace_log>\n\n</trace_log>"})
    result = await run_triage(MockProvider(), blank)
    assert result.parsed.output is not None
    assert result.parsed.output.fault_type != run.fault_type


def test_estimates() -> None:
    free = estimate_cost("mock", None, "v1_naive")
    assert (free.cases, free.projected_usd, free.paid) == (24, 0.0, False)
    paid = estimate_cost("anthropic", None, "v2_grounded")
    assert paid.projected_usd and paid.worst_case_usd and paid.projected_usd < paid.worst_case_usd
    assert estimate_cost("gemini", None, "v1_naive").projected_usd is None


def test_cli_refuses_a_paid_run_without_a_cap(capsys: pytest.CaptureFixture[str]) -> None:
    assert get_settings().anthropic_api_key is None
    assert main(["--provider", "anthropic", "--no-db"]) == 2
    captured = capsys.readouterr()
    assert "Projected cost: $" in captured.out and "--max-cost" in captured.err


def test_cli_mock_run_writes_reports(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    for name in ("r.md", "r.json"):
        assert main(["--prompt", "v2_grounded", "--provider", "mock", "--no-db", "--out", str(tmp_path / name)]) == 0
    assert "Simulated results" in (tmp_path / "r.md").read_text()
    assert len(json.loads((tmp_path / "r.json").read_text())["cases"]) == 24
