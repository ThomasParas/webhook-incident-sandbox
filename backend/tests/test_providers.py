"""Real providers against a local stub server, to check request shape and response handling offline."""

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from app.llm.base import LLMProvider, LLMRequest, ProviderError, TriageOutput
from app.llm.providers import AnthropicProvider, OllamaProvider, OpenAIProvider

REQUEST = LLMRequest(system="sys", user="usr", schema_name="triage_output",
                     json_schema=TriageOutput.model_json_schema())


class Stub:
    def __init__(self) -> None:
        self.status, self.reply = 200, {}  # type: int, dict[str, Any]
        self.path, self.body, self.headers = "", {}, {}  # type: str, dict[str, Any], dict[str, str]
        self.url, self.calls, self.delay_s = "", 0, 0.0
        self.statuses: list[int] = []  # used up first, then `status`


@pytest.fixture
def stub() -> Iterator[Stub]:
    state = Stub()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            state.calls += 1
            state.path = self.path
            state.headers = {k.lower(): v for k, v in self.headers.items()}
            state.body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            payload = json.dumps(state.reply).encode()
            time.sleep(state.delay_s)
            self.send_response(state.statuses.pop(0) if state.statuses else state.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            try:
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                pass  # the client gave up waiting

        def log_message(self, *_: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()


def claude_message(stop_reason: str = "end_turn", model: str = "claude-opus-5-6") -> dict[str, Any]:
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": '{"ok": true}'}], "stop_reason": stop_reason,
            "stop_sequence": None, "usage": {"input_tokens": 1000, "output_tokens": 100}}


async def test_anthropic_request_and_cost(stub: Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", stub.url)
    stub.reply = claude_message()
    response = await AnthropicProvider("test-key", "claude-opus-5-6", 5, 16_000).complete(REQUEST)
    assert response.text == '{"ok": true}' and response.incomplete_reason is None
    assert response.cost_usd == pytest.approx(0.006)
    assert stub.path.startswith("/v1/messages")
    assert stub.body["output_config"]["format"]["type"] == "json_schema"
    assert stub.body["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert stub.body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in stub.headers["anthropic-beta"]
    assert not {"temperature", "thinking"} & stub.body.keys()


async def test_anthropic_refusal_is_incomplete_but_billed(stub: Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", stub.url)
    stub.reply = claude_message("refusal")
    response = await AnthropicProvider("test-key", "claude-opus-5-6", 5, 16_000).complete(REQUEST)
    assert (response.text, response.incomplete_reason) == ("", "refusal")
    assert response.cost_usd and response.cost_usd > 0


async def test_anthropic_auth_error(stub: Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", stub.url)
    stub.status, stub.reply = 401, {"type": "error", "error": {"type": "authentication_error", "message": "no"}}
    with pytest.raises(ProviderError, match="rejected the API key"):
        await AnthropicProvider("test-key", "claude-opus-5-6", 5, 16_000).complete(REQUEST)


def paid_provider(name: str, url: str, monkeypatch: pytest.MonkeyPatch, timeout_s: float = 5) -> LLMProvider:
    monkeypatch.setattr("app.llm.providers.RATE_LIMIT_WAITS_S", (0.0, 0.0))
    if name == "openai":
        return OpenAIProvider("test-key", "gpt-4o-mini", timeout_s, 100, base_url=url)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
    return AnthropicProvider("test-key", "claude-opus-5-6", timeout_s, 100)


@pytest.mark.parametrize("name", ["anthropic", "openai"])
@pytest.mark.parametrize("failure", ["timeout", "server error"])
async def test_failures_that_may_be_billed_are_not_retried(
    stub: Stub, monkeypatch: pytest.MonkeyPatch, name: str, failure: str
) -> None:
    """A hidden retry could be billed too, and nothing would report it."""
    if failure == "timeout":
        stub.delay_s = 0.4
    else:
        stub.status, stub.reply = 500, {"error": {"type": "api_error", "message": "no"}}
    with pytest.raises(ProviderError) as caught:
        await paid_provider(name, stub.url, monkeypatch, timeout_s=0.1 if failure == "timeout" else 5).complete(REQUEST)
    assert caught.value.may_have_billed and stub.calls == 1


@pytest.mark.parametrize("name", ["anthropic", "openai"])
async def test_calls_turned_away_are_free(stub: Stub, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    stub.status, stub.reply = 400, {"error": {"type": "invalid_request_error", "message": "no"}}
    for url in (stub.url, "http://127.0.0.1:1"):  # rejected, then never connected
        with pytest.raises(ProviderError) as caught:
            await paid_provider(name, url, monkeypatch).complete(REQUEST)
        assert not caught.value.may_have_billed


async def test_rate_limits_are_retried(stub: Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    stub.statuses, stub.reply = [429, 429], claude_message()
    provider = paid_provider("anthropic", stub.url, monkeypatch)
    assert (await provider.complete(REQUEST)).text and stub.calls == 3
    stub.status = 429
    with pytest.raises(ProviderError, match="rate limit") as caught:
        await provider.complete(REQUEST)
    assert not caught.value.may_have_billed and stub.calls == 6


async def test_openai_reply_without_usage_has_an_unknown_cost(stub: Stub) -> None:
    stub.reply = {
        "id": "c1", "object": "chat.completion", "created": 1, "model": "gpt-4o-mini",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}],
    }
    response = await OpenAIProvider("test-key", "gpt-4o-mini", 5, 100, base_url=stub.url).complete(REQUEST)
    assert response.text == "{}" and response.cost_usd is None


async def test_openai_request_and_snapshot_pricing(stub: Stub) -> None:
    stub.reply = {
        "id": "c1", "object": "chat.completion", "created": 1, "model": "gpt-4o-mini-2024-07-18",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}],
        "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0, "total_tokens": 1_000_000},
    }
    response = await OpenAIProvider("test-key", "gpt-4o-mini", 5, 100, base_url=stub.url).complete(REQUEST)
    assert response.cost_usd == pytest.approx(0.15)
    assert stub.body["response_format"]["json_schema"]["strict"] is True
    assert stub.body["response_format"]["json_schema"]["schema"]["additionalProperties"] is False
    stub.reply["choices"][0]["finish_reason"] = "length"
    truncated = await OpenAIProvider("test-key", "gpt-4o-mini", 5, 100, base_url=stub.url).complete(REQUEST)
    assert (truncated.text, truncated.incomplete_reason) == ("", "length")


async def test_ollama_is_free_and_reports_outages(stub: Stub) -> None:
    stub.reply = {"message": {"content": "{}"}, "prompt_eval_count": 7, "eval_count": 3}
    response = await OllamaProvider(stub.url, "llama3.1", 5).complete(REQUEST)
    assert (response.cost_usd, response.input_tokens, response.output_tokens) == (0.0, 7, 3)
    assert stub.body["format"]["type"] == "object" and stub.body["options"]["num_ctx"] >= 32_768
    with pytest.raises(ProviderError, match="Could not reach Ollama"):
        await OllamaProvider("http://127.0.0.1:1", "llama3.1", 1).complete(REQUEST)
