"""LLM triage of one incident run."""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import select

from app.config import get_settings
from app.llm.base import ProviderError, TriageOutput
from app.llm.providers import ProviderInfo, ProviderNotConfigured, get_provider, list_providers
from app.llm.triager import PROMPTS, build_request, dlq_fact, run_triage
from app.models import AppliedMutation, DLQItem, WebhookEvent
from app.routers.deps import Run, Session

router = APIRouter(prefix="/api", tags=["triage"])


class TriageOptions(BaseModel):
    providers: list[ProviderInfo]
    default_provider: str
    prompts: dict[str, str]


class TriageRequest(BaseModel):
    provider: str | None = None
    model: str | None = None
    prompt_version: str = "v2_grounded"


class TriageResponse(BaseModel):
    provider: str
    model: str
    prompt_version: str
    output: TriageOutput | None
    schema_valid: bool
    parse_error: str | None
    # Cited IDs that are not in the trace log. Needs no ground truth, so it is always shown.
    unknown_request_ids: list[str]
    raw_response: str
    system_prompt: str
    user_prompt: str
    latency_ms: float
    input_tokens: int
    output_tokens: int
    cost_usd: float | None


@router.get("/triage/options")
async def triage_options() -> TriageOptions:
    return TriageOptions(providers=list_providers(), default_provider=get_settings().llm_provider,
                         prompts=PROMPTS)


@router.post("/runs/{run_id}/triage")
async def triage_run(run: Run, body: TriageRequest, session: Session) -> TriageResponse:
    if body.prompt_version not in PROMPTS:
        raise HTTPException(422, f"Unknown prompt version {body.prompt_version!r}")
    try:
        provider = get_provider(body.provider, body.model)
    except ProviderNotConfigured as exc:
        raise HTTPException(422, str(exc)) from exc
    events = list(await session.scalars(
        select(WebhookEvent).where(WebhookEvent.run_id == run.id).order_by(WebhookEvent.request_id)
    ))
    applied = set(await session.scalars(
        select(AppliedMutation.idempotency_key).where(AppliedMutation.run_id == run.id)
    ))
    pending = await session.scalars(
        select(DLQItem).where(DLQItem.run_id == run.id, DLQItem.status == "pending").order_by(DLQItem.dlq_id)
    )
    facts = [
        dlq_fact(dlq_id=d.dlq_id, request_id=d.request_id, event_type=d.event_type, event_id=d.event_id,
                 raw_body=d.raw_body, reason=d.reason, attempts=d.attempts, enqueued_at=d.enqueued_at,
                 applied=applied)
        for d in pending
    ]
    # Do not hold a database connection open during a slow model call.
    await session.close()
    try:
        result = await run_triage(provider, build_request(body.prompt_version, events, facts))
    except ProviderError as exc:
        raise HTTPException(502, str(exc)) from exc
    output, response = result.parsed.output, result.response
    known = {e.request_id for e in events}
    return TriageResponse(
        provider=provider.name, model=response.model, prompt_version=body.prompt_version, output=output,
        schema_valid=result.parsed.schema_valid, parse_error=result.parsed.error,
        unknown_request_ids=sorted(set(output.cited_request_ids) - known) if output else [],
        raw_response=response.text, system_prompt=result.request.system, user_prompt=result.request.user,
        latency_ms=response.latency_ms, input_tokens=response.input_tokens,
        output_tokens=response.output_tokens, cost_usd=response.cost_usd,
    )
