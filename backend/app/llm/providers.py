"""Real LLM providers and the provider factory. SDKs are imported only when a provider is used."""

import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import BaseModel, SecretStr

from app.config import Settings, get_settings
from app.llm.base import LLMProvider, LLMRequest, LLMResponse, ProviderError
from app.llm.mock import MockProvider
from app.llm.pricing import cost_usd, price_for

# Models documented to accept `fallbacks: "default"`.
FALLBACK_MODELS = {
    "claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-6", "claude-opus-5-5", "claude-opus-5",
    "claude-sonnet-5-6", "claude-sonnet-5-5",
}


@dataclass
class AnthropicProvider:
    api_key: str
    model: str
    timeout_s: float
    max_tokens: int
    name: str = field(default="anthropic", init=False)
    paid: bool = field(default=True, init=False)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        import anthropic

        output_config: Any = {
            "format": {"type": "json_schema", "schema": anthropic.transform_schema(request.json_schema)}
        }
        extra: dict[str, Any] = {}
        if self.model in FALLBACK_MODELS:
            # If a safety classifier declines, let the API re-run on the model it picks for that category.
            extra = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
        if self.model != "claude-haiku-4-5":  # the one listed model without an effort setting
            output_config["effort"] = "medium"
        started = time.perf_counter()
        try:
            async with anthropic.AsyncAnthropic(api_key=self.api_key, timeout=self.timeout_s) as client:
                message = await client.beta.messages.create(
                    model=self.model, max_tokens=self.max_tokens, system=request.system,
                    messages=[{"role": "user", "content": request.user}],
                    output_config=output_config, **extra,
                )
        except anthropic.AuthenticationError as exc:
            raise ProviderError("Anthropic rejected the API key.") from exc
        except anthropic.RateLimitError as exc:
            raise ProviderError("Anthropic rate limit reached.") from exc
        except anthropic.APIStatusError as exc:
            raise ProviderError(f"Anthropic returned {exc.status_code}: {exc.message}") from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderError(f"Could not reach Anthropic: {exc}") from exc
        text = next((b.text for b in reversed(message.content) if b.type == "text"), "")
        return _response(
            text, str(message.model), message.usage.input_tokens, message.usage.output_tokens, started,
            priced_as=self.model,
            incomplete=None if message.stop_reason == "end_turn" else str(message.stop_reason),
        )


@dataclass
class OpenAIProvider:
    api_key: str
    model: str
    timeout_s: float
    max_tokens: int
    base_url: str | None = None
    name: str = "openai"
    paid: bool = field(default=True, init=False)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        import openai

        started = time.perf_counter()
        try:
            async with openai.AsyncOpenAI(
                api_key=self.api_key, base_url=self.base_url, timeout=self.timeout_s
            ) as client:
                completion = await client.chat.completions.create(
                    model=self.model, max_completion_tokens=self.max_tokens,
                    messages=[{"role": "system", "content": request.system},
                              {"role": "user", "content": request.user}],
                    response_format={"type": "json_schema", "json_schema": {
                        "name": request.schema_name, "strict": True, "schema": request.json_schema}},
                )
        except openai.APIStatusError as exc:
            raise ProviderError(f"{self.name} returned {exc.status_code}: {exc.message}") from exc
        except openai.APIConnectionError as exc:
            raise ProviderError(f"Could not reach {self.name}: {exc}") from exc
        choice = completion.choices[0]
        text = choice.message.content or ""
        finished = choice.finish_reason == "stop" and text != ""
        usage = completion.usage
        return _response(
            text, completion.model, usage.prompt_tokens if usage else 0,
            usage.completion_tokens if usage else 0, started, priced_as=self.model,
            incomplete=None if finished else (choice.message.refusal or str(choice.finish_reason)),
        )


@dataclass
class OllamaProvider:
    base_url: str
    model: str
    timeout_s: float
    name: str = field(default="ollama", init=False)
    paid: bool = field(default=False, init=False)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout_s) as client:
                reply = await client.post("/api/chat", json={
                    "model": self.model, "stream": False, "format": request.json_schema,
                    # Ollama's default context is too small for these logs and truncates silently.
                    "options": {"temperature": 0, "num_ctx": 32_768},
                    "messages": [{"role": "system", "content": request.system},
                                 {"role": "user", "content": request.user}],
                })
                reply.raise_for_status()
                data = reply.json()
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text[:200]
            raise ProviderError(f"Ollama returned {exc.response.status_code}: {detail}") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError(f"Could not reach Ollama at {self.base_url}: {exc}") from exc
        return LLMResponse(
            text=data["message"]["content"], model=self.model, input_tokens=data.get("prompt_eval_count", 0),
            output_tokens=data.get("eval_count", 0), latency_ms=(time.perf_counter() - started) * 1000,
            cost_usd=0.0,
        )


def _response(
    text: str, model: str, input_tokens: int, output_tokens: int, started: float, *, priced_as: str,
    incomplete: str | None,
) -> LLMResponse:
    # A fallback model bills at its own rate. Otherwise the reply may name a dated snapshot of the
    # requested model, which is priced as the model we asked for.
    billed = model if price_for(model) else priced_as
    return LLMResponse(
        text="" if incomplete else text, model=model, input_tokens=input_tokens, output_tokens=output_tokens,
        latency_ms=(time.perf_counter() - started) * 1000, incomplete_reason=incomplete,
        cost_usd=cost_usd(billed, input_tokens, output_tokens),
    )


class ProviderInfo(BaseModel):
    name: str
    default_model: str
    paid: bool
    configured: bool


class ProviderNotConfigured(ValueError):
    pass


def list_providers(settings: Settings | None = None) -> list[ProviderInfo]:
    s = settings or get_settings()
    return [
        ProviderInfo(name="mock", default_model="mock-triager-1", paid=False, configured=True),
        ProviderInfo(name="anthropic", default_model=s.anthropic_model, paid=True,
                     configured=s.anthropic_api_key is not None),
        ProviderInfo(name="openai", default_model=s.openai_model, paid=True,
                     configured=s.openai_api_key is not None),
        ProviderInfo(name="gemini", default_model=s.gemini_model, paid=True,
                     configured=s.gemini_api_key is not None),
        ProviderInfo(name="ollama", default_model=s.ollama_model, paid=False, configured=True),
    ]


def get_provider(name: str | None = None, model: str | None = None) -> LLMProvider:
    s = get_settings()
    name = name or s.llm_provider

    def key(value: SecretStr | None, variable: str) -> str:
        if value is None:
            raise ProviderNotConfigured(f"Set {variable} to use the {name} provider.")
        return value.get_secret_value()

    match name:
        case "mock":
            return MockProvider(model or "mock-triager-1")
        case "anthropic":
            return AnthropicProvider(key(s.anthropic_api_key, "ANTHROPIC_API_KEY"), model or s.anthropic_model,
                                     s.llm_timeout_s, s.llm_max_output_tokens)
        case "openai":
            return OpenAIProvider(key(s.openai_api_key, "OPENAI_API_KEY"), model or s.openai_model,
                                  s.llm_timeout_s, s.llm_max_output_tokens)
        case "gemini":
            return OpenAIProvider(
                key(s.gemini_api_key, "GEMINI_API_KEY"), model or s.gemini_model, s.llm_timeout_s,
                s.llm_max_output_tokens, name="gemini",
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            )
        case "ollama":
            return OllamaProvider(s.ollama_base_url, model or s.ollama_model, s.llm_timeout_s)
    raise ProviderNotConfigured(f"Unknown provider {name!r}.")
