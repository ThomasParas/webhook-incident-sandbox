import asyncio
from typing import Any

import httpx
import pytest

from app.domain import FaultType

DUPLICATE = "duplicate_webhook_no_idempotency"


async def inject(client: httpx.AsyncClient, fault: str = DUPLICATE, **body: Any) -> dict[str, Any]:
    response = await client.post(f"/api/scenarios/{fault}/runs", json={"seed": 42, "noise": "low", **body})
    assert response.status_code == 201, response.text
    return response.json()


async def finished_eval(client: httpx.AsyncClient, **body: Any) -> dict[str, Any]:
    started = await client.post("/api/evals/runs", json=body)
    assert started.status_code == 202, started.text
    for _ in range(200):
        run = (await client.get(f"/api/evals/runs/{started.json()['id']}")).json()
        if run["status"] != "running":
            return run
        await asyncio.sleep(0.05)
    pytest.fail("eval run did not finish")


async def test_health_and_catalog(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/health")).json() == {"status": "ok"}
    assert len((await client.get("/api/scenarios")).json()) == 12


@pytest.mark.parametrize("fault", list(FaultType))
async def test_inject_every_scenario(client: httpx.AsyncClient, fault: FaultType) -> None:
    run = await inject(client, fault)
    events = (await client.get(f"/api/runs/{run['id']}/events")).json()
    dlq = (await client.get(f"/api/runs/{run['id']}/dlq")).json()
    c = run["counts"]
    assert c["total"] == len(events) == c["ok_2xx"] + c["client_4xx"] + c["server_5xx"]
    assert c["dlq_total"] == c["dlq_pending"] == len(dlq)


async def test_run_hides_ground_truth_until_asked(client: httpx.AsyncClient) -> None:
    run = await inject(client)
    assert "ground_truth" not in run and "receiver_config" not in run
    truth = (await client.get(f"/api/runs/{run['id']}/ground-truth")).json()
    assert truth["fault_type"] == DUPLICATE and truth["replay_safe"] is False
    listed = (await client.get("/api/runs")).json()
    assert run["id"] in {r["id"] for r in listed}


async def test_seed_is_optional_and_reproducible(client: httpx.AsyncClient) -> None:
    first = await inject(client, seed=None)
    again = await inject(client, seed=first["seed"])
    a, b = [(await client.get(f"/api/runs/{r['id']}/events")).json() for r in (first, again)]
    assert a == b


async def test_trace_search(client: httpx.AsyncClient) -> None:
    run = await inject(client, "oauth_token_expired")
    base = f"/api/runs/{run['id']}/events"

    async def search(**params: Any) -> list[dict[str, Any]]:
        return (await client.get(base, params=params)).json()

    assert len(await search(status=401)) == 4
    assert all(400 <= e["status_code"] < 500 for e in await search(status_class=4))
    assert all("/v2/labels" in e["endpoint"] for e in await search(endpoint="/v2/labels"))
    order = (await search(status=401))[0]["entity_ids"][0]
    assert [e["entity_ids"] for e in await search(entity=order)] == [[order]]
    assert (await search(q=order)) == (await search(entity=order))
    assert len(await search(request_id="req_001")) == 1
    assert await search(q="%") == []  # wildcards are literal
    assert (await client.get(base, params={"status_class": 9})).status_code == 422


async def test_null_characters_are_rejected_not_a_crash(client: httpx.AsyncClient) -> None:
    """Postgres text cannot hold them, so the database refuses the query."""
    run = await inject(client)
    base = f"/api/runs/{run['id']}"
    responses = [
        await client.get(f"{base}/events", params={"q": "a\x00b"}),
        await client.get(f"{base}/events", params={"entity": "\x00"}),
        await client.get(f"{base}/events/%00"),
        await client.get("/api/runs/%00"),
        await client.post("/api/evals/runs", json={"model": "\x00"}),
    ]
    assert [r.status_code for r in responses] == [422] * 5
    assert "null character" in responses[0].json()["detail"]


async def test_trace_detail(client: httpx.AsyncClient) -> None:
    run = await inject(client)
    failed = (await client.get(f"/api/runs/{run['id']}/events", params={"status": 504})).json()[0]
    detail = (await client.get(f"/api/runs/{run['id']}/events/{failed['request_id']}")).json()
    assert detail["request_headers"]["X-Acme-Signature"].startswith("sha256=")
    assert "GatewayTimeout" in detail["error_stack"]
    roots = [s for s in detail["spans"] if s["parent_span_id"] is None]
    assert len(detail["spans"]) == 3 and len(roots) == 1
    assert (await client.get(f"/api/runs/{run['id']}/events/req_999")).status_code == 404
    assert (await client.get("/api/runs/nope/events")).status_code == 404


async def test_dlq_dry_run_then_replay(client: httpx.AsyncClient) -> None:
    run = await inject(client, "poison_pill_payload")
    base = f"/api/runs/{run['id']}/dlq"
    items = (await client.get(base)).json()
    assert "\\xff" in items[0]["payload"]
    body = {"dlq_ids": [i["dlq_id"] for i in items]}
    dry = (await client.post(f"{base}/dry-run", json=body)).json()
    assert [d["outcome"] for d in dry] == ["would_fail_validation"] + ["would_succeed"] * 3
    assert all(i["status"] == "pending" for i in (await client.get(base)).json())
    done = (await client.post(f"{base}/replay", json=body)).json()
    assert [d["result"] for d in done] == ["blocked", "applied", "applied", "applied"]
    again = (await client.post(f"{base}/replay", json=body)).json()
    assert [d["result"] for d in again] == ["blocked"] + ["already_resolved"] * 3
    counts = (await client.get(f"/api/runs/{run['id']}")).json()["counts"]
    assert (counts["dlq_total"], counts["dlq_pending"]) == (4, 1)
    assert (await client.post(f"{base}/replay", json={"dlq_ids": ["dlq_999"]})).status_code == 404
    assert (await client.post(f"{base}/replay", json={"dlq_ids": []})).status_code == 422


@pytest.mark.parametrize("prompt", ["v1_naive", "v2_grounded"])
async def test_triage_with_mock(client: httpx.AsyncClient, prompt: str) -> None:
    run = await inject(client)
    response = await client.post(f"/api/runs/{run['id']}/triage", json={"provider": "mock", "prompt_version": prompt})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["output"]["cited_request_ids"] and body["cost_usd"] == 0
    events = {e["request_id"] for e in (await client.get(f"/api/runs/{run['id']}/events")).json()}
    assert set(body["unknown_request_ids"]) == set(body["output"]["cited_request_ids"]) - events
    assert DUPLICATE not in body["user_prompt"]


async def test_triage_rejects_bad_choices(client: httpx.AsyncClient) -> None:
    run = await inject(client)
    url = f"/api/runs/{run['id']}/triage"
    for body, expected in (({"provider": "anthropic"}, "ANTHROPIC_API_KEY"), ({"provider": "nope"}, "Unknown"),
                           ({"prompt_version": "v9"}, "Unknown prompt")):
        response = await client.post(url, json=body)
        assert response.status_code == 422 and expected in response.json()["detail"]


async def test_eval_run_compare_and_export(client: httpx.AsyncClient) -> None:
    v1 = await finished_eval(client, prompt_version="v1_naive")
    v2 = await finished_eval(client, prompt_version="v2_grounded", judge=True)
    assert v1["status"] == v2["status"] == "completed"
    assert v1["completed_cases"] == len(v1["cases"]) == 24
    assert v2["summary"]["judge_score"] is not None
    assert all(c["failure_reasons"] for c in v1["cases"] if not c["passed"])

    diff = (await client.get("/api/evals/compare", params={"a": v1["id"], "b": v2["id"]})).json()
    assert diff["same_dataset"] is True
    assert {m["metric"]: m["verdict"] for m in diff["metrics"]}["pass_rate"] == "better"

    case_id = v2["cases"][0]["case_id"]
    case = (await client.get(f"/api/evals/runs/{v2['id']}/cases/{case_id}")).json()
    assert case["system_prompt"] and case["user_prompt"] and case["raw_response"] and case["grade"]

    markdown = await client.get(f"/api/evals/runs/{v2['id']}/export", params={"format": "md"})
    assert markdown.text.startswith("# Eval report") and "attachment" in markdown.headers["content-disposition"]
    exported = (await client.get(f"/api/evals/runs/{v2['id']}/export", params={"format": "json"})).json()
    assert len(exported["cases"]) == 24
    assert (await client.get("/api/evals/runs")).json()[0]["id"] == v2["id"]


async def test_paid_eval_needs_key_cap_and_price(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic import SecretStr

    from app.config import get_settings

    async def attempt(**body: Any) -> str:
        response = await client.post("/api/evals/runs", json=body)
        assert response.status_code == 422
        return response.json()["detail"]

    before = len((await client.get("/api/evals/runs")).json())
    assert "ANTHROPIC_API_KEY" in await attempt(provider="anthropic", max_cost_usd=1)
    monkeypatch.setattr(get_settings(), "anthropic_api_key", SecretStr("test-key"))
    monkeypatch.setattr(get_settings(), "gemini_api_key", SecretStr("test-key"))
    assert "max_cost_usd is required" in await attempt(provider="anthropic")
    assert "No known price" in await attempt(provider="gemini", max_cost_usd=1)
    assert len((await client.get("/api/evals/runs")).json()) == before
    estimate = (await client.get("/api/evals/estimate", params={"provider": "anthropic"})).json()
    assert 0 < estimate["projected_usd"] < estimate["worst_case_usd"]


async def test_interrupted_evals_are_marked_failed(client: httpx.AsyncClient) -> None:
    from app.db import fail_interrupted_evals, get_sessionmaker
    from app.evals.runner import create_eval_run
    from app.llm.mock import MockProvider

    async with get_sessionmaker()() as s:
        run = await create_eval_run(s, MockProvider(), "v1_naive", judge=False, max_cost_usd=None, case_count=24)
    await fail_interrupted_evals()
    stored = (await client.get(f"/api/evals/runs/{run.id}")).json()
    assert stored["status"] == "failed" and "restart" in stored["error"]


@pytest.mark.parametrize("restart_before_call", [0, 3])
async def test_an_api_restart_leaves_evals_in_other_processes_alone(
    client: httpx.AsyncClient, restart_before_call: int
) -> None:
    """The CLI stores its runs in the same table. 0 is a restart just before the first case."""
    from app.db import fail_interrupted_evals, get_sessionmaker
    from app.evals.runner import create_eval_run, execute_eval_run
    from app.llm.base import LLMRequest, LLMResponse
    from app.llm.mock import MockProvider

    during: list[str] = []

    class RestartsMidRun(MockProvider):
        calls = 0

        async def complete(self, request: LLMRequest) -> LLMResponse:
            self.calls += 1
            if self.calls == restart_before_call:
                await fail_interrupted_evals()
            during.append((await client.get(f"/api/evals/runs/{run.id}")).json()["status"])
            return await super().complete(request)

    provider = RestartsMidRun()
    async with get_sessionmaker()() as s:
        run = await create_eval_run(s, provider, "v1_naive", judge=False, max_cost_usd=None, case_count=5)
    if restart_before_call == 0:
        await fail_interrupted_evals()
    await execute_eval_run(get_sessionmaker(), run.id, provider, limit=5)
    stored = (await client.get(f"/api/evals/runs/{run.id}")).json()
    assert during == ["running"] * 5
    assert (stored["status"], stored["error"], stored["completed_cases"]) == ("completed", None, 5)
