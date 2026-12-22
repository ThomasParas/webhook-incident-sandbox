"""Runs the eval suite. Used by the API and as a CLI:

    python -m app.evals.runner --prompt v2_grounded --provider mock

Paid providers need --max-cost. Use --dry-run first to see a projection without calling the API.
"""

import argparse
import asyncio
import sys
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.db import eval_run_lock
from app.evals.dataset import TIERS, EvalCase, Tier, build_dataset, dataset_hash, tier_of
from app.evals.graders import grade, judge_summary
from app.evals.report import CaseRecord, Summary, summarize, to_markdown
from app.llm.base import LLMProvider, LLMRequest, ProviderError
from app.llm.pricing import cost_usd
from app.llm.providers import ProviderNotConfigured, get_provider, list_providers
from app.llm.triager import PROMPTS, build_request, facts_from_sim, run_triage
from app.models import EvalCaseResult, EvalRun

TYPICAL_OUTPUT_TOKENS = 1500
JUDGE_INPUT_TOKENS, JUDGE_OUTPUT_TOKENS = 500, 300


class BudgetExceeded(Exception):
    """The next case could go past the cost cap, so the run stopped before it."""


class CostEstimate(BaseModel):
    provider: str
    model: str
    cases: int
    paid: bool
    input_tokens: int
    # Both are None when the model has no known price.
    projected_usd: float | None
    worst_case_usd: float | None


def _estimate_tokens(request: LLMRequest) -> int:
    # JSON-heavy text runs near 3 characters per token. Deliberately on the high side.
    return (len(request.system) + len(request.user)) // 3


def _request(case: EvalCase, prompt: str) -> LLMRequest:
    return build_request(prompt, case.run.events, facts_from_sim(case.run))


def _case_ceiling(model: str, request: LLMRequest, judge: bool) -> float | None:
    """The most one case can cost: every call uses its whole output allowance."""
    limit = get_settings().llm_max_output_tokens
    tokens_in, tokens_out = _estimate_tokens(request), limit
    if judge:
        tokens_in, tokens_out = tokens_in + JUDGE_INPUT_TOKENS, tokens_out + limit
    return cost_usd(model, tokens_in, tokens_out)


def estimate_cost(provider: str, model: str | None, prompt: str, *, judge: bool = False,
                  limit: int | None = None, tier: Tier = "standard") -> CostEstimate:
    """Project the cost of a run without calling the provider. Works with no API key set."""
    info = next((p for p in list_providers() if p.name == provider), None)
    if info is None:
        raise ProviderNotConfigured(f"Unknown provider {provider!r}.")
    model = model or info.default_model
    requests = [_request(c, prompt) for c in build_dataset(tier)[:limit]]
    n = len(requests)
    tokens_in = sum(map(_estimate_tokens, requests)) + (n * JUDGE_INPUT_TOKENS if judge else 0)
    tokens_out = n * (TYPICAL_OUTPUT_TOKENS + (JUDGE_OUTPUT_TOKENS if judge else 0))
    projected: float | None = 0.0
    worst: float | None = 0.0
    if info.paid:
        projected = cost_usd(model, tokens_in, tokens_out)
        ceilings = [_case_ceiling(model, r, judge) for r in requests]
        worst = sum(c for c in ceilings if c is not None) if None not in ceilings else None
    return CostEstimate(provider=provider, model=model, cases=n, paid=info.paid, input_tokens=tokens_in,
                        projected_usd=projected, worst_case_usd=worst)


def _failed_call_cost(provider: LLMProvider, exc: ProviderError) -> float | None:
    return None if provider.paid and exc.may_have_billed else 0.0


async def _run_case(case: EvalCase, request: LLMRequest, provider: LLMProvider, judge: bool) -> CaseRecord:
    truth = case.run.ground_truth
    common: dict[str, Any] = {
        "case_id": case.case_id, "fault_type": str(truth.fault_type), "seed": case.run.seed,
        "noise": case.run.noise.value, "ground_truth": truth, "system_prompt": request.system,
        "user_prompt": request.user,
    }
    try:
        result = await run_triage(provider, request)
    except ProviderError as exc:
        return CaseRecord(**common, passed=False, grade=None, output=None, raw_response="", error=str(exc),
                          latency_ms=0, input_tokens=0, output_tokens=0,
                          cost_usd=_failed_call_cost(provider, exc))
    response, output = result.response, result.parsed.output
    graded = grade(result.parsed, truth, {e.request_id for e in case.run.events})
    cost, tokens_in, tokens_out = response.cost_usd, response.input_tokens, response.output_tokens
    error = result.parsed.error
    if judge and output is not None:
        try:
            verdict, judged = await judge_summary(provider, output.root_cause_summary, truth)
        except ProviderError as exc:
            error = f"judge failed: {exc}"
            if _failed_call_cost(provider, exc) is None:
                cost = None
        else:
            cost = None if cost is None or judged.cost_usd is None else cost + judged.cost_usd
            tokens_in, tokens_out = tokens_in + judged.input_tokens, tokens_out + judged.output_tokens
            if verdict:
                graded.judge_score, graded.judge_rationale = verdict.score, verdict.rationale
    return CaseRecord(**common, passed=graded.passed, grade=graded, output=output, raw_response=response.text,
                      error=error, latency_ms=response.latency_ms, input_tokens=tokens_in,
                      output_tokens=tokens_out, cost_usd=cost)


async def evaluate(cases: Sequence[EvalCase], provider: LLMProvider, prompt: str, *, judge: bool = False,
                   max_cost_usd: float | None = None) -> AsyncIterator[CaseRecord]:
    """Yield one graded record per case, in order and one at a time, so the cap is checked against
    real spend before every case. A case of unknown cost counts as the most it could have cost."""
    if provider.paid and max_cost_usd is None:
        raise ValueError("A paid provider needs a cost cap.")
    spent, unknown_costs = 0.0, 0
    for case in cases:
        request = _request(case, prompt)
        ceiling: float | None = 0.0
        if provider.paid and max_cost_usd is not None:
            ceiling = _case_ceiling(provider.model, request, judge)
            if ceiling is None:
                raise ValueError(f"No known price for {provider.model}, so a cost cap cannot be enforced. "
                                 "Set LLM_PRICE_INPUT_PER_MTOK and LLM_PRICE_OUTPUT_PER_MTOK.")
            if spent + ceiling > max_cost_usd:
                note = f", counting {unknown_costs} of unknown cost at their maximum" if unknown_costs else ""
                raise BudgetExceeded(f"Stopped at ${spent:.4f}{note}: the next case could cost up to ${ceiling:.4f}, "
                                     f"which would pass the ${max_cost_usd:.2f} cap.")
        record = await _run_case(case, request, provider, judge)
        if record.cost_usd is None:
            spent, unknown_costs = spent + (ceiling or 0.0), unknown_costs + 1
        else:
            spent += record.cost_usd
        yield record


async def create_eval_run(session: AsyncSession, provider: LLMProvider, prompt: str, *, judge: bool,
                          max_cost_usd: float | None, case_count: int, tier: Tier = "standard") -> EvalRun:
    run = EvalRun(provider=provider.name, model=provider.model, prompt_version=prompt, judge=judge,
                  dataset_hash=dataset_hash(tier), case_count=case_count, max_cost_usd=max_cost_usd)
    session.add(run)
    await session.commit()
    return run


async def execute_eval_run(sessions: async_sessionmaker[AsyncSession], run_id: str, provider: LLMProvider,
                           *, limit: int | None = None) -> list[CaseRecord]:
    """Run the suite for an existing row. Each case is saved as it finishes, so partial results survive.

    The row's dataset hash decides which cases run, so a run can never be labelled with the wrong tier."""
    records: list[CaseRecord] = []
    async with eval_run_lock(run_id), sessions() as session:
        run = await session.get_one(EvalRun, run_id)
        # An API that started after the row was created but before the lock was held has marked it failed.
        run.status, run.error = "running", None
        await session.commit()
        try:
            tier = tier_of(run.dataset_hash)
            if tier is None:
                raise ValueError(f"No dataset has the hash {run.dataset_hash}.")
            async for record in evaluate(build_dataset(tier)[:limit], provider, run.prompt_version,
                                         judge=run.judge, max_cost_usd=run.max_cost_usd):
                records.append(record)
                session.add(EvalCaseResult(eval_run_id=run_id, **record.model_dump(mode="json")))
                await session.commit()
            run.status = "completed"
        except BudgetExceeded as exc:
            run.status, run.error = "budget_stopped", str(exc)
        except Exception as exc:  # a background task has no caller, so record the failure on the row
            await session.rollback()
            run = await session.get_one(EvalRun, run_id, populate_existing=True)
            run.status, run.error = "failed", f"{type(exc).__name__}: {exc}"
        run.summary = summarize(records).model_dump(mode="json") if records else None
        run.completed_at = datetime.now(UTC)
        await session.commit()
    return records


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m app.evals.runner", description="Run the triage eval suite.")
    parser.add_argument("--prompt", choices=list(PROMPTS), default="v2_grounded")
    parser.add_argument("--provider", choices=[p.name for p in list_providers()], default=get_settings().llm_provider)
    parser.add_argument("--model", help="override the provider's default model")
    parser.add_argument("--tier", choices=TIERS, default="standard", help="which dataset to run")
    parser.add_argument("--judge", action="store_true", help="also score summaries with an LLM judge")
    parser.add_argument("--limit", type=int, help="run only the first N cases")
    parser.add_argument("--max-cost", type=float, metavar="USD", help="cost cap, required for paid providers")
    parser.add_argument("--dry-run", action="store_true", help="print the projected cost and exit")
    parser.add_argument("--no-db", action="store_true", help="do not store the run in Postgres")
    parser.add_argument("--out", type=Path, help="write the report to a .md or .json file")
    return parser.parse_args(argv)


async def _run_cli(args: argparse.Namespace, provider: LLMProvider) -> tuple[dict[str, Any], list[CaseRecord]]:
    meta: dict[str, Any] = {"provider": provider.name, "model": provider.model, "prompt_version": args.prompt,
                            "tier": args.tier, "dataset_hash": dataset_hash(args.tier), "status": "completed"}
    if not args.no_db:
        from app.db import get_engine, get_sessionmaker, init_db

        try:
            await init_db(attempts=1)
        except (OSError, SQLAlchemyError) as exc:
            print(f"Postgres is not reachable, so this run will not be stored ({exc}).", file=sys.stderr)
        else:
            async with get_sessionmaker()() as session:
                run = await create_eval_run(session, provider, args.prompt, judge=args.judge,
                                            max_cost_usd=args.max_cost,
                                            case_count=len(build_dataset(args.tier)[: args.limit]), tier=args.tier)
            records = await execute_eval_run(get_sessionmaker(), run.id, provider, limit=args.limit)
            async with get_sessionmaker()() as session:
                stored = await session.get_one(EvalRun, run.id)
                meta |= {"run_id": run.id, "status": stored.status}
                if stored.error:
                    print(stored.error, file=sys.stderr)
            await get_engine().dispose()
            return meta, records
    records = []
    try:
        async for record in evaluate(build_dataset(args.tier)[: args.limit], provider, args.prompt, judge=args.judge,
                                     max_cost_usd=args.max_cost):
            records.append(record)
    except BudgetExceeded as exc:
        meta["status"] = "budget_stopped"
        print(exc, file=sys.stderr)
    return meta, records


def _money(value: float | None) -> str:
    return "unknown (no price for this model)" if value is None else f"${value:.2f}"


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    estimate = estimate_cost(args.provider, args.model, args.prompt, judge=args.judge, limit=args.limit,
                             tier=args.tier)
    if args.dry_run or (estimate.paid and args.max_cost is None):
        print(f"{estimate.cases} {args.tier} cases on {estimate.provider}/{estimate.model}, about "
              f"{estimate.input_tokens:,} input tokens.\nProjected cost: {_money(estimate.projected_usd)}. "
              f"Upper bound: {_money(estimate.worst_case_usd)}.")
        if args.dry_run:
            return 0
        print("This provider bills your API key. Pass --max-cost USD to run it.", file=sys.stderr)
        return 2
    try:
        provider = get_provider(args.provider, args.model)
        meta, records = asyncio.run(_run_cli(args, provider))
    except (ProviderNotConfigured, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 2
    summary = summarize(records)
    markdown = to_markdown(meta, summary, records)
    print(markdown)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        is_json = args.out.suffix == ".json"
        args.out.write_text(export_json(meta, summary, records) if is_json else markdown)
        print(f"Wrote {args.out}", file=sys.stderr)
    return 0 if meta["status"] == "completed" and summary.errored_cases == 0 else 1


class EvalExport(BaseModel):
    run: dict[str, Any]
    summary: Summary
    cases: list[CaseRecord]


def export_json(meta: dict[str, Any], summary: Summary, records: Sequence[CaseRecord]) -> str:
    return EvalExport(run=meta, summary=summary, cases=list(records)).model_dump_json(indent=2)


if __name__ == "__main__":
    sys.exit(main())
