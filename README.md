# Webhook incident sandbox

[![CI](https://github.com/ThomasParas/webhook-incident-sandbox/actions/workflows/ci.yml/badge.svg)](https://github.com/ThomasParas/webhook-incident-sandbox/actions/workflows/ci.yml)

Inject a realistic webhook or API failure, trace it, replay the dead letters safely, and have an LLM diagnose it. Every incident comes with a known answer, so the diagnosis can be graded.

All traffic is synthetic. With no configuration, everything runs offline on a mock provider.

## Run it

```bash
docker compose up --build
```

Open <http://localhost:5180>. The API is at <http://localhost:8010>, with docs at `/docs`. Postgres is on port 5442. All ports are bound to localhost because the app has no login. To change them, copy `.env.example` to `.env`.

To develop with live reload (needs `uv` and Node 24), stop the containers first, then:

```bash
./scripts/dev.sh
```

To run every check (lint, types, tests, builds):

```bash
./scripts/check.sh
```

The backend tests use a separate database, `sandbox_test`, which they drop and recreate each time.

GitHub Actions runs the same checks on every pull request and every push to `main`, and also starts the built images. It uses only the mock provider, so it needs no keys.

## What is in it

| Page | What it does |
| --- | --- |
| Incident Lab | Injects one of 12 scenarios at a chosen noise level and plays the traffic back |
| Trace Inspector | Searches requests by status, endpoint, entity ID or request ID, with headers, bodies, spans, errors and a JSON diff |
| DLQ Replay | Dry-runs dead letters, then replays them with idempotency enforced |
| AI Triage | Runs a model on the trace log and compares its answer with the ground truth |
| Eval Dashboard | Grades a standard or hard set of incidents and compares two runs on the same set |

The scenarios are duplicate webhooks, out-of-order events, an expired OAuth token, a rate-limit storm, a signature mismatch, schema drift, a partial batch failure, a timeout cascade, a stale pagination cursor, a timezone bug, a poison-pill payload, and a false alarm with no incident at all.

## How it works

```
backend/app/
  simulator/   seeded traffic generator, receiver rules, dead-letter replay
  llm/         prompts, output schema, providers, prices
  evals/       dataset, graders, reports, CLI runner
  routers/     HTTP API
frontend/src/  React pages, shared components, typed API client
```

- **Same seed, same incident.** A scenario, noise level and seed always give the same traffic and the same ground truth.
- **One function decides every delivery.** `simulator/receiver.py` is used by the original traffic, the dry run and the real replay, so a dry run cannot disagree with the receiver.
- **Replays apply once.** A replay locks the run, and a unique constraint on the idempotency key backs that up. Two replays at the same moment still apply each change once.
- **Tables are created at startup.** There are no migrations. After changing a model, reset with `docker compose down -v`, which deletes all stored runs.

## Use a real model

Copy `.env.example` to `.env`, add a key, and restart. Compose and the CLI both read that file.

| Provider | Key | Default model |
| --- | --- | --- |
| `anthropic` | `ANTHROPIC_API_KEY` | `claude-opus-5-6` |
| `openai` | `OPENAI_API_KEY` | `gpt-4o-mini` |
| `gemini` | `GEMINI_API_KEY` | `gemini-3.8-flash` (you must set its price) |
| `ollama` | none | `llama3.1` |

Claude Opus 5.6 requires 30-day data retention on your Anthropic account. If its safety system declines a request, the API may answer with a fallback model.

Paid evals need a cost cap. Before each case, the runner checks that the worst-case cost still fits under the cap and stops if it does not. A call that fails in a way that may still be billed, such as a timeout, is not retried. Its cost is reported as unknown and counts toward the cap at its maximum. A model with no known price is refused. Set `LLM_PRICE_INPUT_PER_MTOK` and `LLM_PRICE_OUTPUT_PER_MTOK` to use one. Built-in prices are in `backend/app/llm/pricing.py`; check them against your provider before relying on the cap.

## Evals from the command line

Run these from `backend/`, with Postgres up.

```bash
uv run python -m app.evals.runner --prompt v1_naive --provider mock
```

```bash
uv run python -m app.evals.runner --prompt v2_grounded --provider mock --out report.md
```

See the projected cost of a paid run without making a call:

```bash
uv run python -m app.evals.runner --provider anthropic --dry-run
```

Then measure a small slice before running everything:

```bash
uv run python -m app.evals.runner --provider anthropic --limit 3 --max-cost 2
```

### The two datasets

| Tier | Cases | What it tests |
| --- | --- | --- |
| `standard` (default) | 24 | Two of each fault. The error text usually names the cause. |
| `hard` | 29 | Two of each fault, plus five incidents whose cause is not on the list, where the right answer is `unknown`. |

```bash
uv run python -m app.evals.runner --tier hard --prompt v2_grounded --provider mock
```

In the hard tier, errors describe a consequence and not the cause, and some incidents contain no failed request at all. Most also contain a second problem that looks like a known fault but visibly recovers.

Each tier has its own dataset hash, stored with every run. The API and the dashboard refuse to compare runs on different datasets, because the scores mean different things. If a dataset changes, its earlier runs are shown as "Older version".

Two checks keep the hard tier honest:

- **Text matching is not enough.** `app/evals/frozen_rules.py` is a frozen copy of the mock provider's rules. It gets every standard fault right and none of the hard ones. The decoys were written with those rules in mind, so read this as "string matching fails", not as a general measure of difficulty. To print the scores, run `uv run python -m app.evals.frozen_rules`.
- **The cases can be solved from the prompt.** Claude Opus 5.6 agents, given only the prompt text with neutral file names, got all 29 faults right. Their answers are in `backend/tests/data/hard_blind_answers.json`. A test ties them to the dataset hash, so changing a hard case means repeating that check.

This also shows a limit: a strong model can get full marks, so the hard tier is better at exposing weak models and prompts than at ranking the best ones.

### Grading

A case passes when all of these hold:

- the output matches the schema without repair
- the fault type is right
- every cited request ID exists in the log
- the advice is safe for that fault
- citation F1 against the critical requests is at least 0.5

Refusals, cut-off answers and unparseable answers count as failures. Network, login and rate-limit errors are left out of the scores and reported separately. The optional LLM judge scores the written summary and never affects pass or fail.

### The mock provider is a simulation

The mock provider diagnoses incidents by rules, using only the prompt text, then adds seeded mistakes. `v1_naive` gets more of them than `v2_grounded`. Its scores show that the harness works. They say nothing about a real model or about which prompt is better. It never answers `unknown`, and it fails every case in the hard tier.

## License

[MIT](LICENSE)
