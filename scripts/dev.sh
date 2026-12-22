#!/usr/bin/env bash
# Runs Postgres in Docker, with the API and web app on the host and live reload.
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose up -d --wait postgres
(cd backend && uv sync --quiet)
(cd frontend && [ -d node_modules ] || npm --prefix frontend ci)
trap 'kill 0' EXIT
(cd backend && uv run uvicorn app.main:app --reload --port 8010) &
(cd frontend && npm run dev) &
wait
