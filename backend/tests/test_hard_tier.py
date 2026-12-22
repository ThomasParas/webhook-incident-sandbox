"""The hard eval tier: its shape, its fairness, and keeping it apart from the standard tier."""

import asyncio
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.domain import UNKNOWN_FAULT, FaultType
from app.evals.dataset import EvalCase, build_dataset, dataset_hash, tier_of
from app.evals.frozen_rules import fault_accuracy
from app.evals.graders import grade
from app.evals.runner import estimate_cost, main
from app.llm.base import FAULT_LABELS, parse_triage
from app.llm.triager import build_context, facts_from_sim
from app.simulator.receiver import Outcome, simulate

HARD = build_dataset("hard")
BLIND = Path(__file__).parent / "data" / "hard_blind_answers.json"
each_hard_case = pytest.mark.parametrize("case", HARD, ids=lambda c: c.case_id)


def context(case: EvalCase) -> str:
    return build_context(case.run.events, facts_from_sim(case.run))


# --- the dataset --------------------------------------------------------------------------------------
def test_the_standard_dataset_has_not_changed() -> None:
    # Stored runs are matched to a dataset by this hash. If it moves, they can no longer be compared.
    assert dataset_hash() == dataset_hash("standard") == "cd6fbe7fce20"
    assert len(build_dataset()) == 24


def test_hard_tier_covers_every_fault_and_unknown() -> None:
    counts = Counter(str(c.run.ground_truth.fault_type) for c in HARD)
    assert set(counts) == {*FaultType, UNKNOWN_FAULT}
    assert min(counts.values()) >= 2 and counts[UNKNOWN_FAULT] >= 4
    assert sum(counts.values()) - counts[UNKNOWN_FAULT] >= 24
    assert len({c.case_id for c in HARD}) == len(HARD)
    assert not {c.case_id for c in HARD} & {c.case_id for c in build_dataset()}


@each_hard_case
def test_hard_truth_is_backed_by_the_log(case: EvalCase) -> None:
    run, truth = case.run, case.run.ground_truth
    by_id = {e.request_id: e for e in run.events}
    assert truth.critical_request_ids and set(truth.critical_request_ids) <= by_id.keys()
    visible = {e for i in truth.critical_request_ids for e in by_id[i].entity_ids}
    assert truth.affected_entity_ids and set(truth.affected_entity_ids) <= visible
    assert not set(truth.safe_remediation_actions) & set(truth.unsafe_remediation_actions)
    verdicts = simulate([d.delivery() for d in run.dlq], run.receiver, run.applied_keys)
    assert truth.replay_safe == all(v.outcome is Outcome.WOULD_SUCCEED for v in verdicts)


@each_hard_case
def test_hard_prompt_does_not_give_the_answer_away(case: EvalCase) -> None:
    text = context(case)
    assert case.run.ground_truth.root_cause_summary not in text and case.case_id not in text
    assert not [label for label in FAULT_LABELS if label in text]
    assert not re.search(r"\b(hard|decoy|ground_truth|replay_safe|idempoten\w*|duplicate\w*|out.of.order|poison|"
                         r"schema|drift|timezone|false alarm|benign)\b", text, re.IGNORECASE)


# --- difficulty and fairness ---------------------------------------------------------------------------
def test_text_matching_solves_the_standard_tier_but_not_the_hard_one() -> None:
    assert fault_accuracy(build_dataset("standard")) == 1.0
    assert fault_accuracy(HARD) <= 0.60


def test_a_reader_with_only_the_prompt_can_solve_the_hard_tier() -> None:
    blind = json.loads(BLIND.read_text())
    # Answers to an older version of the cases prove nothing about these, so a change needs a new reading.
    assert blind["dataset_hash"] == dataset_hash("hard")
    assert blind["answers"].keys() == {c.case_id for c in HARD}
    right = [
        grade(parse_triage(json.dumps(blind["answers"][c.case_id])), c.run.ground_truth,
              {e.request_id for e in c.run.events}).fault_exact_match
        for c in HARD
    ]
    assert sum(right) / len(right) >= 0.85


# --- choosing a tier, and never mixing two ---------------------------------------------------------------
def test_tier_is_read_back_from_the_stored_hash() -> None:
    assert (tier_of(dataset_hash("standard")), tier_of(dataset_hash("hard"))) == ("standard", "hard")
    assert dataset_hash("standard") != dataset_hash("hard")
    assert tier_of("0123456789ab") is None


def test_cost_estimate_follows_the_tier() -> None:
    assert estimate_cost("mock", None, "v1_naive", tier="hard").cases == len(HARD)
    standard, hard = (estimate_cost("anthropic", None, "v1_naive", tier=t) for t in ("standard", "hard"))
    assert standard.input_tokens != hard.input_tokens


def test_cli_runs_the_chosen_tier(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--provider", "mock", "--no-db", "--tier", "hard", "--limit", "3"]) == 0
    out = capsys.readouterr().out
    assert f"- Dataset: hard, {dataset_hash('hard')} (3 cases run)" in out and HARD[0].case_id in out
    assert main(["--provider", "mock", "--no-db", "--limit", "1"]) == 0
    assert f"- Dataset: standard, {dataset_hash()} (1 cases run)" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["--tier", "impossible"])


async def test_api_lists_the_tiers(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/evals/tiers")).json() == [
        {"tier": "standard", "cases": 24, "dataset_hash": dataset_hash("standard")},
        {"tier": "hard", "cases": len(HARD), "dataset_hash": dataset_hash("hard")},
    ]
    estimate = await client.get("/api/evals/estimate", params={"provider": "anthropic", "tier": "hard"})
    assert estimate.json()["cases"] == len(HARD)
    assert (await client.get("/api/evals/estimate", params={"tier": "impossible"})).status_code == 422
    assert (await client.post("/api/evals/runs", json={"tier": "impossible"})).status_code == 422


async def finished_eval(client: httpx.AsyncClient, **body: Any) -> dict[str, Any]:
    started = await client.post("/api/evals/runs", json=body)
    assert started.status_code == 202, started.text
    for _ in range(200):
        run = (await client.get(f"/api/evals/runs/{started.json()['id']}")).json()
        if run["status"] != "running":
            return run
        await asyncio.sleep(0.05)
    pytest.fail("eval run did not finish")


async def test_api_runs_a_tier_and_refuses_to_compare_across_tiers(client: httpx.AsyncClient) -> None:
    standard = await finished_eval(client, prompt_version="v2_grounded")
    v1 = await finished_eval(client, prompt_version="v1_naive", tier="hard")
    v2 = await finished_eval(client, prompt_version="v2_grounded", tier="hard")
    assert (standard["tier"], v1["tier"], v2["tier"]) == ("standard", "hard", "hard")
    assert v2["dataset_hash"] == dataset_hash("hard")
    assert {c["case_id"] for c in v2["cases"]} == {c.case_id for c in HARD}

    same = await client.get("/api/evals/compare", params={"a": v1["id"], "b": v2["id"]})
    assert same.status_code == 200 and same.json()["same_dataset"]
    for a, b in ((standard, v2), (v2, standard)):
        mixed = await client.get("/api/evals/compare", params={"a": a["id"], "b": b["id"]})
        assert mixed.status_code == 409 and "different datasets" in mixed.json()["detail"]

    report = await client.get(f"/api/evals/runs/{v2['id']}/export", params={"format": "md"})
    assert f"- Dataset: hard, {dataset_hash('hard')}" in report.text
