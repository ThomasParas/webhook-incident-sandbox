"""Provider interface and the structured triage schema."""

import json
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.domain import UNKNOWN_FAULT, FaultType

FAULT_LABELS = [*(f.value for f in FaultType), UNKNOWN_FAULT]


class TriageOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fault_type: str = Field(json_schema_extra={"enum": list(FAULT_LABELS)})
    confidence: float = Field(ge=0.0, le=1.0)
    root_cause_summary: str
    cited_request_ids: list[str]
    affected_entity_ids: list[str]
    # Each entry is an action ID, optionally followed by ": explanation".
    recommended_actions: list[str]
    replay_safe: bool
    reasoning: str

    @field_validator("fault_type")
    @classmethod
    def _known_fault(cls, value: str) -> str:
        if value not in FAULT_LABELS:
            raise ValueError(f"unknown fault_type {value!r}")
        return value


class LLMRequest(BaseModel):
    system: str
    user: str
    schema_name: str
    json_schema: dict[str, Any]


class LLMResponse(BaseModel):
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: float
    cost_usd: float | None  # None when the price or the token usage is unknown
    # Set when the model stopped without finishing an answer (refusal, truncation, schema failure).
    # `text` is then empty. The call was still billed and is graded as a failed answer.
    incomplete_reason: str | None = None


class ProviderError(Exception):
    """The call itself failed (network, auth, rate limit), so there is no model answer to grade."""

    def __init__(self, message: str, *, may_have_billed: bool = True) -> None:
        super().__init__(message)
        # True unless the request was certainly turned away before any model work.
        self.may_have_billed = may_have_billed


class LLMProvider(Protocol):
    name: str
    model: str
    paid: bool

    async def complete(self, request: LLMRequest) -> LLMResponse: ...


@dataclass(frozen=True)
class ParsedTriage:
    output: TriageOutput | None
    schema_valid: bool  # True only if the raw text validated with no repair
    error: str | None


def parse_triage(raw: str) -> ParsedTriage:
    """Validate strictly, then try one repair: pull the JSON object out of surrounding text and drop
    unknown keys. Repaired output is usable but still counts as schema-invalid."""
    try:
        return ParsedTriage(TriageOutput.model_validate_json(raw, strict=True), True, None)
    except ValidationError as exc:
        first = exc.errors()[0]
        error = f"{'.'.join(map(str, first['loc'])) or 'response'}: {first['msg']}"
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        return ParsedTriage(None, False, error)
    try:
        data = json.loads(raw[start : end + 1])
        known = {k: v for k, v in data.items() if k in TriageOutput.model_fields}
        return ParsedTriage(TriageOutput.model_validate(known), False, error)
    except (json.JSONDecodeError, ValidationError):
        return ParsedTriage(None, False, error)
