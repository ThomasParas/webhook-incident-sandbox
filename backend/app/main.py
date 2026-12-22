"""FastAPI entrypoint."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.config import get_settings
from app.db import fail_interrupted_evals, get_engine, init_db
from app.routers import dlq, evals, scenarios, traces, triage
from app.routers.deps import Session


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await init_db()
    await fail_interrupted_evals()
    yield
    await get_engine().dispose()


app = FastAPI(title="Webhook Incident Sandbox", version="0.1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=get_settings().cors_origins, allow_methods=["*"],
                   allow_headers=["*"])
for module in (scenarios, traces, dlq, triage, evals):
    app.include_router(module.router)


@app.get("/api/health", tags=["health"])
async def health(session: Session) -> dict[str, str]:
    await session.execute(text("SELECT 1"))
    return {"status": "ok"}
