"""Inspect, dry-run and replay dead-letter items."""

from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.models import DLQItem
from app.routers.deps import Run, Session
from app.simulator.replay import ReplayResult, UnknownDlqItems, dry_run, execute

router = APIRouter(prefix="/api/runs/{run_id}/dlq", tags=["dlq"])


class DlqRow(BaseModel):
    dlq_id: str
    request_id: str
    event_type: str
    event_id: str
    payload: str
    reason: str
    attempts: int
    enqueued_at: datetime
    status: str
    last_result: str | None
    replayed_at: datetime | None


class ReplayRequest(BaseModel):
    dlq_ids: list[str] = Field(min_length=1, max_length=500)


@router.get("")
async def list_dlq(run: Run, session: Session) -> list[DlqRow]:
    items = await session.scalars(select(DLQItem).where(DLQItem.run_id == run.id).order_by(DLQItem.dlq_id))
    return [
        DlqRow(dlq_id=i.dlq_id, request_id=i.request_id, event_type=i.event_type, event_id=i.event_id,
               payload=i.raw_body.decode("utf-8", errors="backslashreplace"), reason=i.reason,
               attempts=i.attempts, enqueued_at=i.enqueued_at, status=i.status, last_result=i.last_result,
               replayed_at=i.replayed_at)
        for i in items
    ]


@router.post("/dry-run")
async def dry_run_replay(run: Run, body: ReplayRequest, session: Session) -> list[ReplayResult]:
    """Predict what a replay would do. Changes nothing."""
    try:
        return await dry_run(session, run.id, body.dlq_ids)
    except UnknownDlqItems as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/replay")
async def execute_replay(run: Run, body: ReplayRequest, session: Session) -> list[ReplayResult]:
    """Replay with idempotency keys always enforced."""
    try:
        return await execute(session, run.id, body.dlq_ids)
    except UnknownDlqItems as exc:
        raise HTTPException(404, str(exc)) from exc
