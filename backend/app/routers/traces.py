"""Search and inspect the trace log."""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import or_, select

from app.models import TraceSpan, WebhookEvent
from app.routers.deps import Run, Session

router = APIRouter(prefix="/api/runs/{run_id}/events", tags=["traces"])


class EventRow(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    request_id: str
    at: datetime
    kind: str
    source: str
    destination: str
    method: str
    endpoint: str
    status_code: int
    latency_ms: int
    attempt: int
    event_type: str | None
    event_id: str | None
    entity_ids: list[str]


class Span(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    span_id: str
    parent_span_id: str | None
    service: str
    operation: str
    start_offset_ms: int
    duration_ms: int
    status: str
    attributes: dict[str, Any]


class EventDetail(EventRow):
    trace_id: str
    request_headers: dict[str, Any]
    request_body: Any
    response_headers: dict[str, Any]
    response_body: Any
    error_stack: str | None
    spans: list[Span]


def _contains(column: Any, text: str) -> Any:
    """Case-insensitive substring match with LIKE wildcards in the input taken literally."""
    return column.icontains(text, autoescape=True)


@router.get("")
async def search_events(
    run: Run,
    session: Session,
    status_class: int | None = Query(None, ge=2, le=5, description="2, 4 or 5"),
    status: int | None = Query(None, ge=100, le=599),
    endpoint: str | None = None,
    entity: str | None = None,
    request_id: str | None = None,
    q: str | None = Query(None, description="Matches request ID, endpoint, entity, service or event type"),
) -> list[EventRow]:
    query = select(WebhookEvent).where(WebhookEvent.run_id == run.id).order_by(WebhookEvent.request_id)
    if status_class is not None:
        query = query.where(WebhookEvent.status_code.between(status_class * 100, status_class * 100 + 99))
    if status is not None:
        query = query.where(WebhookEvent.status_code == status)
    if endpoint:
        query = query.where(_contains(WebhookEvent.endpoint, endpoint))
    if entity:
        query = query.where(WebhookEvent.entity_ids.contains([entity]))
    if request_id:
        query = query.where(WebhookEvent.request_id == request_id)
    if q:
        query = query.where(or_(
            _contains(WebhookEvent.request_id, q), _contains(WebhookEvent.endpoint, q),
            _contains(WebhookEvent.source, q), _contains(WebhookEvent.destination, q),
            _contains(WebhookEvent.event_type, q), _contains(WebhookEvent.event_id, q),
            WebhookEvent.entity_ids.contains([q]),
        ))
    return [EventRow.model_validate(e) for e in await session.scalars(query)]


@router.get("/{request_id}")
async def get_event(run: Run, request_id: str, session: Session) -> EventDetail:
    event = await session.scalar(
        select(WebhookEvent).where(WebhookEvent.run_id == run.id, WebhookEvent.request_id == request_id)
    )
    if event is None:
        raise HTTPException(404, f"No request {request_id} in run {run.id}")
    spans = await session.scalars(
        select(TraceSpan).where(TraceSpan.run_id == run.id, TraceSpan.request_id == request_id)
        .order_by(TraceSpan.start_offset_ms)
    )
    row = EventRow.model_validate(event).model_dump()
    return EventDetail(
        **row, trace_id=event.trace_id, request_headers=event.request_headers, request_body=event.request_body,
        response_headers=event.response_headers, response_body=event.response_body,
        error_stack=event.error_stack, spans=[Span.model_validate(s) for s in spans],
    )
