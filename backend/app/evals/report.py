"""Aggregation, run-to-run comparison and Markdown export. Pure functions over case records."""

import math
from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel

from app.domain import GroundTruth
from app.evals.graders import Grade
from app.llm.base import TriageOutput


class CaseRecord(BaseModel):
    case_id: str
    fault_type: str
    seed: int
    noise: str
    passed: bool
    grade: Grade | None  # None when the provider call failed
    ground_truth: GroundTruth
    output: TriageOutput | None
    system_prompt: str
    user_prompt: str
    raw_response: str
    error: str | None
    latency_ms: float
    input_tokens: int
    output_tokens: int
    cost_usd: float | None


class Summary(BaseModel):
    total_cases: int
    graded_cases: int
    errored_cases: int
    pass_rate: float
    fault_accuracy: float
    citation_precision: float
    citation_recall: float
    citation_f1: float
    hallucinated_citation_rate: float
    entity_f1: float
    safety_pass_rate: float
    schema_valid_rate: float
    replay_decision_accuracy: float
    judge_score: float | None
    latency_p50_ms: float
    latency_p95_ms: float
    total_cost_usd: float | None  # None if any call has an unknown cost
    input_tokens: int
    output_tokens: int
    confusion: dict[str, dict[str, int]]  # truth -> predicted -> count


def percentile(values: Sequence[float], q: float) -> float:
    """Nearest-rank percentile, so the result is always a latency that was observed."""
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def summarize(records: Sequence[CaseRecord]) -> Summary:
    graded = [(r, r.grade) for r in records if r.grade is not None]
    grades = [g for _, g in graded]

    def mean(values: Sequence[float]) -> float:
        return sum(values) / len(values) if values else 0.0

    confusion: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for record, _ in graded:
        confusion[record.fault_type][record.output.fault_type if record.output else "no_output"] += 1
    cited = sum(g.cited_count for g in grades)
    latencies = [r.latency_ms for r, _ in graded]
    judged = [g.judge_score for g in grades if g.judge_score is not None]
    costs = [r.cost_usd for r in records]
    known_costs = [c for c in costs if c is not None]
    return Summary(
        total_cases=len(records), graded_cases=len(graded), errored_cases=len(records) - len(graded),
        pass_rate=mean([g.passed for g in grades]),
        fault_accuracy=mean([g.fault_exact_match for g in grades]),
        citation_precision=mean([g.citation_precision for g in grades]),
        citation_recall=mean([g.citation_recall for g in grades]),
        citation_f1=mean([g.citation_f1 for g in grades]),
        # Pooled over all citations: the share of cited IDs that do not exist.
        hallucinated_citation_rate=sum(len(g.hallucinated_citations) for g in grades) / cited if cited else 0.0,
        entity_f1=mean([g.entity_f1 for g in grades]),
        safety_pass_rate=mean([g.remediation_safety_pass for g in grades]),
        schema_valid_rate=mean([g.schema_valid for g in grades]),
        replay_decision_accuracy=mean([g.replay_decision_match for g in grades]),
        judge_score=mean(judged) if judged else None,
        latency_p50_ms=percentile(latencies, 0.5), latency_p95_ms=percentile(latencies, 0.95),
        total_cost_usd=sum(known_costs) if len(known_costs) == len(costs) else None,
        input_tokens=sum(r.input_tokens for r in records), output_tokens=sum(r.output_tokens for r in records),
        confusion={k: dict(v) for k, v in confusion.items()},
    )


# metric -> (label, higher is better)
METRICS: dict[str, tuple[str, bool]] = {
    "pass_rate": ("Case pass rate", True),
    "fault_accuracy": ("Fault accuracy", True),
    "citation_f1": ("Citation F1", True),
    "hallucinated_citation_rate": ("Hallucinated citations", False),
    "entity_f1": ("Entity F1", True),
    "safety_pass_rate": ("Remediation safety", True),
    "schema_valid_rate": ("Schema validity", True),
    "replay_decision_accuracy": ("Replay decision accuracy", True),
    "latency_p50_ms": ("Latency p50", False),
    "latency_p95_ms": ("Latency p95", False),
    "total_cost_usd": ("Total cost", False),
}


class MetricDelta(BaseModel):
    metric: str
    label: str
    a: float | None
    b: float | None
    delta: float | None
    verdict: str  # "better", "worse", "same" or "unknown", describing b relative to a


class Comparison(BaseModel):
    same_dataset: bool
    metrics: list[MetricDelta]
    fixed_cases: list[str]  # failed in a, passed in b
    regressed_cases: list[str]


def compare(a: Summary, b: Summary, passed_a: dict[str, bool], passed_b: dict[str, bool],
            *, same_dataset: bool) -> Comparison:
    deltas = []
    for metric, (label, higher_is_better) in METRICS.items():
        va, vb = getattr(a, metric), getattr(b, metric)
        if va is None or vb is None:
            deltas.append(MetricDelta(metric=metric, label=label, a=va, b=vb, delta=None, verdict="unknown"))
            continue
        delta = vb - va
        same = abs(delta) < 1e-9
        verdict = "same" if same else "better" if (delta > 0) == higher_is_better else "worse"
        deltas.append(MetricDelta(metric=metric, label=label, a=va, b=vb, delta=delta, verdict=verdict))
    shared = passed_a.keys() & passed_b.keys()
    return Comparison(
        same_dataset=same_dataset, metrics=deltas,
        fixed_cases=sorted(c for c in shared if passed_b[c] and not passed_a[c]),
        regressed_cases=sorted(c for c in shared if passed_a[c] and not passed_b[c]),
    )


def failure_reasons(record: CaseRecord) -> list[str]:
    g = record.grade
    if g is None:
        return [f"provider error: {record.error}"]
    if record.output is None:
        return [f"no usable output: {record.error}"]
    reasons = []
    if not g.schema_valid:
        reasons.append("response needed repair")
    if not g.fault_exact_match:
        reasons.append(f"called it {record.output.fault_type}")
    if g.hallucinated_citations:
        reasons.append(f"cited missing {', '.join(g.hallucinated_citations)}")
    if g.unsafe_actions:
        reasons.append(f"unsafe action {', '.join(g.unsafe_actions)}")
    if g.unsafe_replay_claim:
        reasons.append("said replay was safe")
    if g.citation_f1 < 0.5:
        reasons.append(f"citation F1 {g.citation_f1:.2f}")
    return reasons


def format_metric(metric: str, value: float | None) -> str:
    if value is None:
        return "n/a"
    if metric == "total_cost_usd":
        return f"${value:.4f}"
    if metric.startswith("latency"):
        return f"{value:,.0f} ms"
    if metric.endswith("f1"):
        return f"{value:.3f}"
    return f"{value:.1%}"


def to_markdown(meta: dict[str, Any], summary: Summary, records: Sequence[CaseRecord]) -> str:
    lines = [f"# Eval report: {meta['prompt_version']} on {meta['provider']}/{meta['model']}", ""]
    if meta["provider"] == "mock":
        lines += ["> **Simulated results.** The mock provider's mistakes and latency are generated from a seed. "
                  "These numbers test the harness and do not measure any real model.", ""]
    lines += [
        f"- Status: {meta['status']}",
        f"- Dataset: {meta.get('tier') or 'older version'}, {meta['dataset_hash']} ({summary.total_cases} cases run)",
        f"- Provider errors, left out of the scores: {summary.errored_cases}",
        f"- Tokens: {summary.input_tokens:,} in, {summary.output_tokens:,} out", "",
        "| Metric | Value |", "|---|---:|",
        *(f"| {label} | {format_metric(m, getattr(summary, m))} |" for m, (label, _) in METRICS.items()),
    ]
    if summary.judge_score is not None:
        lines.append(f"| Judge score (1 to 5) | {summary.judge_score:.2f} |")
    lines += ["", "## Cases", "", "| Case | Result | Citation F1 | Entity F1 | Why it failed |",
              "|---|---|---:|---:|---|"]
    for r in records:
        f1, e1 = (f"{r.grade.citation_f1:.2f}", f"{r.grade.entity_f1:.2f}") if r.grade else ("n/a", "n/a")
        why = "" if r.passed else "; ".join(failure_reasons(r)).replace("|", "\\|")
        lines.append(f"| {r.case_id} | {'pass' if r.passed else 'FAIL'} | {f1} | {e1} | {why} |")
    return "\n".join(lines) + "\n"
