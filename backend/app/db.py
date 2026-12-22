"""Async engine, session dependency and schema creation."""

import asyncio
import logging
from collections.abc import AsyncIterator
from functools import lru_cache

from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.models import Base, EvalRun

log = logging.getLogger(__name__)


@lru_cache
def get_engine() -> AsyncEngine:
    return create_async_engine(get_settings().database_url, pool_pre_ping=True)


@lru_cache
def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_engine(), expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as session:
        yield session


async def init_db(attempts: int = 15) -> None:
    """Create missing tables. Waits for Postgres, which may still be starting."""
    for attempt in range(1, attempts + 1):
        try:
            async with get_engine().begin() as conn:
                # Stops two processes from racing to create the same tables.
                await conn.execute(text("SELECT pg_advisory_xact_lock(724881)"))
                await conn.run_sync(Base.metadata.create_all)
            return
        except (OSError, ConnectionError) as exc:
            if attempt == attempts:
                raise
            log.warning("Postgres not ready (%s), retry %d/%d", exc, attempt, attempts)
            await asyncio.sleep(1)


async def fail_interrupted_evals() -> None:
    """Eval runs execute inside the API process, so any still 'running' at startup are dead."""
    async with get_sessionmaker()() as session:
        await session.execute(
            update(EvalRun).where(EvalRun.status == "running")
            .values(status="failed", error="Interrupted by an API restart.")
        )
        await session.commit()
