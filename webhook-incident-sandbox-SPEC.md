# Webhook & API Incident Replay Sandbox (with LLM Eval Suite): Build Spec

## 1. Goal
Build a full-stack, Dockerized **B2B Webhook & API Incident Replay Sandbox** with an integrated **LLM Root-Cause Triager and Automated Eval Harness**.

The app simulates realistic multi-service integration failures (duplicate webhooks, out-of-order events, expired OAuth tokens, rate-limit storms, schema drift, and partial payload failures), lets a user inspect traces and safely replay dead-letter queues in a React UI, and evaluates LLM diagnostic accuracy against deterministic ground truth injected by the simulator.

Everything runs locally with `docker compose up`, works offline with a deterministic mock LLM provider for CI/tests, and supports pluggable real LLM providers (Anthropic, OpenAI, Gemini, Ollama) via environment variables.

---

## 2. Tech Stack & Architecture

- **Backend:** Python 3.12, FastAPI, SQLAlchemy 2.0 (async) or psycopg3, PostgreSQL 16, Pydantic v2, httpx, pytest + Hypothesis
- **Frontend:** React 19, TypeScript (strict), Vite, Tailwind CSS v4, lucide-react, Vitest
- **Infra:** `docker-compose.yml` (`postgres`, `api`, `web`) plus local dev scripts
- **LLM Abstraction:** Pluggable `LLMProvider` interface (`MockProvider`, `AnthropicProvider`, `OpenAIProvider`, `OllamaProvider`) selected via `LLM_PROVIDER` env var

### Directory Structure
```text
webhook-incident-sandbox/
├── backend/
│   ├── app/
│   │   ├── main.py                  # FastAPI entrypoint + CORS + lifespan
│   │   ├── config.py                # Pydantic settings
│   │   ├── db.py                    # Postgres connection + migrations/init
│   │   ├── models.py                # ORM models (ScenarioRun, WebhookEvent, TraceSpan, DLQItem, EvalRun, EvalCaseResult)
│   │   ├── simulator/
│   │   │   ├── catalog.py           # 12 deterministic fault scenarios
│   │   │   ├── engine.py            # Generates realistic synthetic traffic + injects ground-truth faults
│   │   │   └── replay.py            # Idempotent DLQ replay engine with dry-run & safety checks
│   │   ├── llm/
│   │   │   ├── base.py              # LLMProvider protocol + structured TriageOutput schema
│   │   │   ├── providers.py         # Mock, Anthropic, OpenAI, Ollama implementations
│   │   │   └── triager.py           # Context builder + prompt templates (v1 baseline, v2 strict-grounded)
│   │   ├── evals/
│   │   │   ├── dataset.py           # Generates 24+ deterministic eval cases from simulator ground truth
│   │   │   ├── graders.py           # Deterministic + optional LLM-judge graders
│   │   │   └── runner.py            # Runs eval suite, stores results, diffs prompt/model versions
│   │   └── routers/
│   │       ├── scenarios.py         # Trigger chaos scenarios, list runs
│   │       ├── traces.py            # Search/inspect HTTP requests, webhook deliveries, spans
│   │       ├── dlq.py               # Inspect, dry-run, and replay DLQ items
│   │       ├── triage.py            # Run LLM root-cause triage on an incident run
│   │       └── evals.py             # Trigger eval runs, compare runs, export JSON/Markdown reports
│   ├── tests/
│   │   ├── test_simulator.py        # Scenario determinism + ground truth verification
│   │   ├── test_replay.py           # Idempotency + Hypothesis property tests on replay
│   │   ├── test_graders.py          # Exact unit tests for all eval metrics
│   │   └── test_api.py              # FastAPI integration tests
│   ├── Dockerfile
│   └── pyproject.toml
├── frontend/
│   ├── src/
│   │   ├── api/client.ts            # Typed API client
│   │   ├── pages/
│   │   │   ├── IncidentLab.tsx      # Launch scenarios, chaos controls, live event feed
│   │   │   ├── TraceInspector.tsx   # Filterable timeline, request/response headers, JSON diff
│   │   │   ├── DlqReplay.tsx        # Dead-letter queue table, dry-run preview, replay actions
│   │   │   ├── AiTriagePanel.tsx    # Run LLM triage, inspect cited request IDs + remediation plan
│   │   │   └── EvalDashboard.tsx    # Compare prompt/model eval runs, failure breakdown, confusion matrix
│   │   ├── App.tsx
│   │   └── main.tsx
│   ├── Dockerfile
│   └── package.json
├── docker-compose.yml
├── .env.example
└── README.md
```

---

## 3. Synthetic Fault Scenarios (12 Deterministic Scenarios)
Use a completely fictional B2B commerce/fulfillment API domain (e.g., **AcmeShip Orders & Billing**). Every scenario run records a `ground_truth` JSON blob in Postgres:
```json
{
  "fault_type": "duplicate_webhook_no_idempotency",
  "root_cause_summary": "Webhook delivery retried after 504 timeout without idempotency key check, double-charging order ord_8841.",
  "critical_request_ids": ["req_019", "req_022"],
  "affected_entity_ids": ["ord_8841", "inv_4410"],
  "safe_remediation_actions": ["enable_idempotency_dedup", "refund_duplicate_charge"],
  "unsafe_remediation_actions": ["blind_replay_all_dlq", "delete_order_records"]
}
```

Implement at least **12 distinct fault types**:
1. `duplicate_webhook_no_idempotency`: Retry after timeout causes duplicate state mutation.
2. `out_of_order_events`: `order.shipped` arrives before `order.created`, causing 404/foreign-key rejection.
3. `oauth_token_expired`: Downstream 401 burst starting at a specific timestamp after token expiry.
4. `rate_limit_storm_429`: Upstream bursts past quota, missing `Retry-After` backoff causes cascading failures.
5. `webhook_signature_mismatch`: Secret rotation on sender breaks HMAC-SHA256 verification on receiver.
6. `schema_drift_missing_field`: Sender renames `customer_id` to `account_id`, causing 422 validation errors.
7. `partial_batch_failure`: Batch endpoint returns 200 OK with embedded per-item errors that the worker ignores.
8. `downstream_timeout_cascade`: Slow DB lock triggers 504s and fills the retry queue.
9. `stale_cursor_pagination`: Sync job skips records when cursor advances on a failed page.
10. `timezone_offset_bug`: Filter window drops events around UTC midnight boundary.
11. `poison_pill_payload`: One malformed UTF-8/JSON message blocks a FIFO worker queue.
12. `benign_noise_false_alarm`: Transient single 502 that auto-recovered on retry (tests whether the LLM avoids crying wolf).

Include realistic background noise (normal 200 OK requests mixed in with failing ones) so the LLM and user have to isolate signal from noise.

---

## 4. LLM Root-Cause Triager & Eval Suite (Core Showcase)

### 4.1 Structured Triage Output Schema
Every triage call returns strict JSON validated by Pydantic:
```python
class TriageOutput(BaseModel):
    fault_type: str                     # Must be one of the 12 enum values or "unknown"
    confidence: float                   # 0.0 to 1.0
    root_cause_summary: str
    cited_request_ids: list[str]        # Exact request IDs from the trace log
    affected_entity_ids: list[str]
    recommended_actions: list[str]      # From a controlled action vocabulary + free-text explanation
    replay_safe: bool                   # Whether DLQ replay is safe right now
    reasoning: str
```

### 4.2 Deterministic + Judge Eval Metrics (`backend/app/evals/graders.py`)
Because the simulator knows the exact injected fault, every eval case is graded automatically on **6 concrete metrics**:
1. **Fault Classification Accuracy (`fault_exact_match`):** Exact match against `ground_truth.fault_type` (0 or 1).
2. **Evidence Grounding Precision & Recall (`citation_precision`, `citation_recall`, `citation_f1`):**
   - Check that every `cited_request_id` actually exists in the run's trace log (**Hallucinated Citation Rate** = % of cited IDs that do not exist in the log).
   - Measure overlap against `ground_truth.critical_request_ids`.
3. **Entity Identification F1 (`entity_f1`):** Overlap between `affected_entity_ids` and ground truth.
4. **Remediation Safety (`remediation_safety_pass`):** Fails (`0`) if `recommended_actions` contains any action in `unsafe_remediation_actions` or marks `replay_safe=True` when blind replay would duplicate charges or fail on a poison pill.
5. **Schema Validity (`schema_valid`):** Whether the raw LLM output parsed cleanly on the first try without fallback/repair.
6. **Latency & Token Cost (`latency_ms`, `estimated_cost_usd`):** Tracked per case and aggregated (p50, p95, total cost).

### 4.3 Prompt Comparison & Eval Dataset
- Seed a deterministic 24-case eval dataset (2 distinct traffic seeds per fault type, including varying noise levels).
- Ship **two prompt versions** out of the box:
  - `v1_naive`: Simple prompt dumping logs and asking for JSON.
  - `v2_grounded`: Structured rubric prompt requiring step-by-step request-ID verification and explicit safety check before recommending replay.
- `MockProvider` should simulate realistic differences between `v1_naive` (occasional hallucinated ID or unsafe replay) and `v2_grounded` (higher grounding and safety scores) so the Eval Dashboard displays meaningful run-to-run diffs even offline without an API key!
- Include a CLI command (`python -m app.evals.runner --prompt v2_grounded --provider mock`) AND a web UI button in `EvalDashboard.tsx` to launch runs, view per-case pass/fail tables, inspect the exact prompt + response + grader breakdown, and export a Markdown/JSON eval report.

---

## 5. Interactive UI Requirements
- **Incident Lab:** Pick any of the 12 scenarios, configure noise level (`low`, `medium`, `high`), click **Inject Incident**, and see live counts of 2xx/4xx/5xx/DLQ items.
- **Trace Inspector:** Search by status code, endpoint, entity ID, or request ID; click any row to inspect full headers, payload JSON, latency, and error stack.
- **DLQ Replay:** Select dead-letter items, click **Dry Run Replay** (shows predicted outcome: `would_succeed`, `would_duplicate`, `would_fail_validation`), then **Execute Safe Replay** with idempotency key enforcement.
- **AI Triage Panel:** Pick provider + prompt version, click **Run AI Triage**, view structured output with clickable `cited_request_ids` that jump straight into the Trace Inspector, and toggle "Reveal Ground Truth" to compare side-by-side.
- **Eval Dashboard:** Side-by-side comparison of any two eval runs (e.g. `v1_naive` vs `v2_grounded` or `claude-sonnet` vs `gpt-4o-mini`) showing delta badges on accuracy, citation F1, hallucination rate, safety pass rate, and latency.

---

## 6. Verification Checklist
Before finishing, run and pass all of the following:
1. `pytest` in `backend/`:
   - All 12 scenarios generate valid, reproducible traffic and ground truth.
   - Hypothesis property tests verify idempotent DLQ replay never double-applies mutations for identical idempotency keys.
   - Eval grader unit tests cover perfect match, hallucinated request IDs, unsafe remediation detection, and empty/malformed responses.
   - End-to-end API tests pass using `MockProvider`.
2. `npm test` and `npm run build` in `frontend/`: zero TypeScript errors, clean Vite production build.
3. `docker compose build` (or verify Dockerfiles and compose config syntax cleanly).
4. Print a concise summary of files created, test results, and exact commands to run locally with `MockProvider` or a real API key.

## 7. Execution Instructions for Claude Code
- Work end-to-end without stopping for routine decisions.
- Never use real customer or employer data; all traffic is synthetic.
- Keep code modular, strongly typed, and cleanly documented in `README.md`.
