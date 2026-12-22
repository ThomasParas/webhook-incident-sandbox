"""Scenario catalog, incident injection and run listing."""

import secrets
from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain import FaultType, GroundTruth, NoiseLevel
from app.models import DLQItem, ScenarioRun, WebhookEvent
from app.routers.deps import Run, Session
from app.simulator.catalog import SCENARIOS
from app.simulator.engine import generate
from app.simulator.store import save_run

router = APIRouter(prefix="/api", tags=["scenarios"])


class ScenarioInfo(BaseModel):
    fault_type: FaultType
    title: str
    description: str
    severity: str


class InjectRequest(BaseModel):
    noise: NoiseLevel = NoiseLevel.MEDIUM
    # Random when omitted. The same fault, seed and noise always give the same traffic.
    seed: int | None = Field(default=None, ge=0, le=2_147_483_647)


class RunCounts(BaseModel):
    total: int = 0
    ok_2xx: int = 0
    client_4xx: int = 0
    server_5xx: int = 0
    dlq_total: int = 0
    dlq_pending: int = 0


class RunInfo(BaseModel):
    id: str
    fault_type: FaultType
    title: str
    seed: int
    noise: NoiseLevel
    started_at: datetime
    created_at: datetime
    counts: RunCounts


async def _run_infos(session: AsyncSession, runs: list[ScenarioRun]) -> list[RunInfo]:
    ids = [r.id for r in runs]
    counts = {i: RunCounts() for i in ids}
    status_class = WebhookEvent.status_code / 100
    for run_id, bucket, n in await session.execute(
        select(WebhookEvent.run_id, func.floor(status_class), func.count())
        .where(WebhookEvent.run_id.in_(ids)).group_by(WebhookEvent.run_id, func.floor(status_class))
    ):
        c = counts[run_id]
        c.total += n
        match int(bucket):
            case 2:
                c.ok_2xx += n
            case 4:
                c.client_4xx += n
            case 5:
                c.server_5xx += n
    for run_id, status, n in await session.execute(
        select(DLQItem.run_id, DLQItem.status, func.count())
        .where(DLQItem.run_id.in_(ids)).group_by(DLQItem.run_id, DLQItem.status)
    ):
        counts[run_id].dlq_total += n
        if status == "pending":
            counts[run_id].dlq_pending += n
    return [
        RunInfo(id=r.id, fault_type=FaultType(r.fault_type), title=SCENARIOS[FaultType(r.fault_type)].title,
                seed=r.seed, noise=NoiseLevel(r.noise), started_at=r.started_at, created_at=r.created_at,
                counts=counts[r.id])
        for r in runs
    ]


@router.get("/scenarios")
async def list_scenarios() -> list[ScenarioInfo]:
    return [ScenarioInfo(fault_type=s.fault_type, title=s.title, description=s.description, severity=s.severity)
            for s in SCENARIOS.values()]


@router.post("/scenarios/{fault_type}/runs", status_code=201)
async def inject_incident(fault_type: FaultType, body: InjectRequest, session: Session) -> RunInfo:
    seed = secrets.randbelow(1_000_000) if body.seed is None else body.seed
    run = await save_run(session, generate(fault_type, seed, body.noise))
    return (await _run_infos(session, [run]))[0]


@router.get("/runs")
async def list_runs(session: Session, limit: int = 50) -> list[RunInfo]:
    runs = await session.scalars(
        select(ScenarioRun).order_by(ScenarioRun.created_at.desc()).limit(min(max(limit, 1), 200))
    )
    return await _run_infos(session, list(runs))


@router.get("/runs/{run_id}")
async def get_run(run: Run, session: Session) -> RunInfo:
    return (await _run_infos(session, [run]))[0]


@router.get("/runs/{run_id}/ground-truth")
async def reveal_ground_truth(run: Run) -> GroundTruth:
    return GroundTruth.model_validate(run.ground_truth)
