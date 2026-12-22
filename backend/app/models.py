"""ORM models. Tables are created on startup by `db.init_db`."""

from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import DateTime, ForeignKey, Index, LargeBinary, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    type_annotation_map = {
        dict[str, Any]: JSONB,
        list[dict[str, Any]]: JSONB,
        list[str]: ARRAY(Text),
        datetime: DateTime(timezone=True),
        bytes: LargeBinary,
        str: Text,
    }


def _id() -> str:
    return uuid4().hex[:12]


class ScenarioRun(Base):
    __tablename__ = "scenario_runs"

    id: Mapped[str] = mapped_column(primary_key=True, default=_id)
    fault_type: Mapped[str]
    seed: Mapped[int]
    noise: Mapped[str]
    started_at: Mapped[datetime]  # virtual clock
    ground_truth: Mapped[dict[str, Any]]
    receiver_config: Mapped[dict[str, Any]]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class WebhookEvent(Base):
    """One HTTP exchange in the trace log: a webhook delivery or an API request."""

    __tablename__ = "webhook_events"
    __table_args__ = (
        UniqueConstraint("run_id", "request_id"),
        Index("ix_events_entities", "entity_ids", postgresql_using="gin"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("scenario_runs.id", ondelete="CASCADE"))
    request_id: Mapped[str]
    at: Mapped[datetime]
    kind: Mapped[str]
    source: Mapped[str]
    destination: Mapped[str]
    method: Mapped[str]
    endpoint: Mapped[str]
    status_code: Mapped[int]
    latency_ms: Mapped[int]
    attempt: Mapped[int]
    event_type: Mapped[str | None]
    event_id: Mapped[str | None]
    trace_id: Mapped[str]
    entity_ids: Mapped[list[str]]
    request_headers: Mapped[dict[str, Any]]
    request_body: Mapped[Any] = mapped_column(JSONB, nullable=True)
    response_headers: Mapped[dict[str, Any]]
    response_body: Mapped[Any] = mapped_column(JSONB, nullable=True)
    error_stack: Mapped[str | None]


class TraceSpan(Base):
    __tablename__ = "trace_spans"
    __table_args__ = (Index("ix_spans_run_request", "run_id", "request_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("scenario_runs.id", ondelete="CASCADE"))
    request_id: Mapped[str]
    trace_id: Mapped[str]
    span_id: Mapped[str]
    parent_span_id: Mapped[str | None]
    service: Mapped[str]
    operation: Mapped[str]
    start_offset_ms: Mapped[int]
    duration_ms: Mapped[int]
    status: Mapped[str]
    attributes: Mapped[dict[str, Any]]


class DLQItem(Base):
    __tablename__ = "dlq_items"
    __table_args__ = (UniqueConstraint("run_id", "dlq_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("scenario_runs.id", ondelete="CASCADE"))
    dlq_id: Mapped[str]
    request_id: Mapped[str]
    event_type: Mapped[str]
    event_id: Mapped[str]
    raw_body: Mapped[bytes]  # exact bytes: signatures cover them, and they may not be valid UTF-8
    headers: Mapped[dict[str, Any]]
    reason: Mapped[str]
    attempts: Mapped[int]
    enqueued_at: Mapped[datetime]
    status: Mapped[str] = mapped_column(default="pending")  # pending, replayed or deduplicated
    last_result: Mapped[str | None]
    replayed_at: Mapped[datetime | None]


class AppliedMutation(Base):
    """Idempotency ledger. The unique constraint is the final guard against a double-apply."""

    __tablename__ = "applied_mutations"
    __table_args__ = (UniqueConstraint("run_id", "idempotency_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("scenario_runs.id", ondelete="CASCADE"))
    idempotency_key: Mapped[str]
    source: Mapped[str]  # "traffic" or "replay"
    applied_at: Mapped[datetime] = mapped_column(server_default=func.now())


class EvalRun(Base):
    __tablename__ = "eval_runs"

    id: Mapped[str] = mapped_column(primary_key=True, default=_id)
    provider: Mapped[str]
    model: Mapped[str]
    prompt_version: Mapped[str]
    judge: Mapped[bool] = mapped_column(default=False)
    status: Mapped[str] = mapped_column(default="running")  # running, completed, budget_stopped or failed
    dataset_hash: Mapped[str]
    case_count: Mapped[int]
    max_cost_usd: Mapped[float | None]
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    completed_at: Mapped[datetime | None]

    cases: Mapped[list["EvalCaseResult"]] = relationship(
        back_populates="run", cascade="all, delete-orphan", order_by="EvalCaseResult.id"
    )


class EvalCaseResult(Base):
    __tablename__ = "eval_case_results"
    __table_args__ = (UniqueConstraint("eval_run_id", "case_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    eval_run_id: Mapped[str] = mapped_column(ForeignKey("eval_runs.id", ondelete="CASCADE"))
    case_id: Mapped[str]
    fault_type: Mapped[str]
    seed: Mapped[int]
    noise: Mapped[str]
    passed: Mapped[bool]
    grade: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    ground_truth: Mapped[dict[str, Any]]
    output: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    system_prompt: Mapped[str]
    user_prompt: Mapped[str]
    raw_response: Mapped[str]
    error: Mapped[str | None]  # provider failure; such cases are left out of the aggregates
    latency_ms: Mapped[float]
    input_tokens: Mapped[int]
    output_tokens: Mapped[int]
    cost_usd: Mapped[float | None]  # None means the model has no known price

    run: Mapped[EvalRun] = relationship(back_populates="cases")
