"""Real providers against a local stub server, to check request shape and response handling offline."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from app.llm.base import LLMRequest, ProviderError, TriageOutput
from app.llm.providers import AnthropicProvider, OllamaProvider, OpenAIProvider

REQUEST = LLMRequest(system="sys", user="usr", schema_name="triage_output",
                     json_schema=TriageOutput.model_json_schema())


class Stub:
    def __init__(self) -> None:
        self.status, self.reply = 200, {}  # type: int, dict[str, Any]
        self.path, self.body, self.headers = "", {}, {}  # type: str, dict[str, Any], dict[str, str]
        self.url = ""


@pytest.fixture
def stub() -> Iterator[Stub]:
    state = Stub()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            state.path = self.path
            state.headers = {k.lower(): v for k, v in self.headers.items()}
            state.body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            payload = json.dumps(state.reply).encode()
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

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
