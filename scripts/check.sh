#!/usr/bin/env bash
# Every check in the spec's verification list. Uses only the mock provider.
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose up -d --wait postgres
(cd backend && uv run ruff check . && uv run mypy app && uv run pytest -q)
(cd frontend && npm test && npm run build)
docker compose build
