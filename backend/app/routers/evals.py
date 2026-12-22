"""Launch, inspect, compare and export eval runs."""

import asyncio
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.db import get_sessionmaker
from app.evals.dataset import TIERS, Tier, build_dataset, dataset_hash, tier_of
from app.evals.report import CaseRecord, Comparison, Summary, compare, failure_reasons, to_markdown
from app.evals.runner import CostEstimate, create_eval_run, estimate_cost, execute_eval_run, export_json
from app.llm.providers import ProviderNotConfigured, get_provider
from app.llm.triager import PROMPTS
from app.models import EvalCaseResult, EvalRun
from app.routers.deps import Session

router = APIRouter(prefix="/api/evals", tags=["evals"])

# asyncio keeps only weak references to tasks, so hold them here until they finish.
_tasks: set[asyncio.Task[Any]] = set()


class EvalRequest(BaseModel):
    provider: str = "mock"
    model: str | None = None
    prompt_version: str = "v2_grounded"
    tier: Tier = "standard"
    judge: bool = False
    max_cost_usd: float | None = Field(default=None, gt=0)


class TierInfo(BaseModel):
    tier: Tier
    cases: int
    dataset_hash: str


class EvalRunInfo(BaseModel):
    id: str
    provider: str
    model: str
    prompt_version: str
    judge: bool
    status: str
    dataset_hash: str
    tier: Tier | None  # None when the dataset has changed since the run
    case_count: int
    completed_cases: int
    max_cost_usd: float | None
    summary: Summary | None
    error: str | None
    created_at: datetime
    completed_at: datetime | None


class CaseRow(BaseModel):
    case_id: str
    fault_type: str
    noise: str
    passed: bool
    predicted: str | None
    citation_f1: float | None
    entity_f1: float | None
    safety_pass: bool | None
    latency_ms: float
    cost_usd: float | None
    failure_reasons: list[str]


class EvalRunDetail(EvalRunInfo):
    cases: list[CaseRow]


class _StoredCase(CaseRecord):
    model_config = ConfigDict(from_attributes=True)


def _record(case: EvalCaseResult) -> CaseRecord:
    return _StoredCase.model_validate(case)


def _info(run: EvalRun, completed: int) -> EvalRunInfo:
    return EvalRunInfo(
        id=run.id, provider=run.provider, model=run.model, prompt_version=run.prompt_version, judge=run.judge,
        status=run.status, dataset_hash=run.dataset_hash, tier=tier_of(run.dataset_hash),
        case_count=run.case_count, completed_cases=completed,
        max_cost_usd=run.max_cost_usd, summary=Summary.model_validate(run.summary) if run.summary else None,
        error=run.error, created_at=run.created_at, completed_at=run.completed_at,
    )


async def _load(session: Session, run_id: str) -> tuple[EvalRun, list[CaseRecord]]:
    run = await session.get(EvalRun, run_id)
    if run is None:
        raise HTTPException(404, f"No eval run {run_id}")
    cases = await session.scalars(
        select(EvalCaseResult).where(EvalCaseResult.eval_run_id == run_id).order_by(EvalCaseResult.id)
    )
    return run, [_record(c) for c in cases]


def _check_prompt(prompt_version: str) -> None:
    if prompt_version not in PROMPTS:
        raise HTTPException(422, f"Unknown prompt version {prompt_version!r}")


@router.get("/tiers")
async def list_tiers() -> list[TierInfo]:
    return [TierInfo(tier=t, cases=len(build_dataset(t)), dataset_hash=dataset_hash(t)) for t in TIERS]


@router.get("/estimate")
async def estimate(provider: str = "mock", prompt_version: str = "v2_grounded", model: str | None = None,
                   judge: bool = False, tier: Tier = "standard") -> CostEstimate:
    _check_prompt(prompt_version)
    try:
        return estimate_cost(provider, model, prompt_version, judge=judge, tier=tier)
    except ProviderNotConfigured as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/runs", status_code=202)
async def start_eval(body: EvalRequest, session: Session) -> EvalRunInfo:
    _check_prompt(body.prompt_version)
    try:
        provider = get_provider(body.provider, body.model)
    except ProviderNotConfigured as exc:
        raise HTTPException(422, str(exc)) from exc
    if provider.paid:
        if body.max_cost_usd is None:
            raise HTTPException(422, f"{body.provider} bills your API key, so max_cost_usd is required.")
        if estimate_cost(body.provider, body.model, body.prompt_version, tier=body.tier).worst_case_usd is None:
            raise HTTPException(422, f"No known price for {provider.model}, so a cost cap cannot be enforced. "
                                     "Set LLM_PRICE_INPUT_PER_MTOK and LLM_PRICE_OUTPUT_PER_MTOK.")
    run = await create_eval_run(session, provider, body.prompt_version, judge=body.judge,
                                max_cost_usd=body.max_cost_usd, case_count=len(build_dataset(body.tier)),
                                tier=body.tier)
    task = asyncio.create_task(execute_eval_run(get_sessionmaker(), run.id, provider))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return _info(run, 0)


@router.get("/runs")
async def list_eval_runs(session: Session, limit: int = 50) -> list[EvalRunInfo]:
    completed = (
        select(EvalCaseResult.eval_run_id, func.count().label("n")).group_by(EvalCaseResult.eval_run_id).subquery()
    )
    rows = await session.execute(
        select(EvalRun, func.coalesce(completed.c.n, 0))
        .outerjoin(completed, completed.c.eval_run_id == EvalRun.id)
        .order_by(EvalRun.created_at.desc()).limit(min(max(limit, 1), 200))
    )
    return [_info(run, n) for run, n in rows]


@router.get("/compare")
async def compare_runs(a: str, b: str, session: Session) -> Comparison:
    run_a, cases_a = await _load(session, a)
    run_b, cases_b = await _load(session, b)
    if not run_a.summary or not run_b.summary:
        raise HTTPException(409, "Both runs need results before they can be compared.")
    if run_a.dataset_hash != run_b.dataset_hash:
        names = " and ".join(tier_of(r.dataset_hash) or "an older version" for r in (run_a, run_b))
        raise HTTPException(409, f"These runs used different datasets ({names}), so their scores cannot be compared.")
    return compare(
        Summary.model_validate(run_a.summary), Summary.model_validate(run_b.summary),
        {c.case_id: c.passed for c in cases_a}, {c.case_id: c.passed for c in cases_b},
        same_dataset=len(cases_a) == len(cases_b),  # a run that stopped early covers fewer cases
    )


@router.get("/runs/{run_id}")
async def get_eval_run(run_id: str, session: Session) -> EvalRunDetail:
    run, cases = await _load(session, run_id)
    rows = [
        CaseRow(
            case_id=c.case_id, fault_type=c.fault_type, noise=c.noise, passed=c.passed,
            predicted=c.output.fault_type if c.output else None,
            citation_f1=c.grade.citation_f1 if c.grade else None,
            entity_f1=c.grade.entity_f1 if c.grade else None,
            safety_pass=c.grade.remediation_safety_pass if c.grade else None,
            latency_ms=c.latency_ms, cost_usd=c.cost_usd,
            failure_reasons=[] if c.passed else failure_reasons(c),
        )
        for c in cases
    ]
    return EvalRunDetail(**_info(run, len(cases)).model_dump(), cases=rows)


@router.get("/runs/{run_id}/cases/{case_id}")
async def get_eval_case(run_id: str, case_id: str, session: Session) -> CaseRecord:
    case = await session.scalar(
        select(EvalCaseResult).where(EvalCaseResult.eval_run_id == run_id, EvalCaseResult.case_id == case_id)
    )
    if case is None:
        raise HTTPException(404, f"No case {case_id} in eval run {run_id}")
    return _record(case)


@router.get("/runs/{run_id}/export")
async def export_run(run_id: str, session: Session, format: Literal["md", "json"] = "md") -> Response:
    run, cases = await _load(session, run_id)
    if not run.summary:
        raise HTTPException(409, "This run has no results to export.")
    summary = Summary.model_validate(run.summary)
    meta = {"run_id": run.id, "provider": run.provider, "model": run.model, "prompt_version": run.prompt_version,
            "tier": tier_of(run.dataset_hash), "dataset_hash": run.dataset_hash, "status": run.status}
    if format == "json":
        content, media_type = export_json(meta, summary, cases), "application/json"
    else:
        content, media_type = to_markdown(meta, summary, cases), "text/markdown"
    filename = f"eval-{run.prompt_version}-{run.id}.{format}"
    return Response(content, media_type=media_type,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})
