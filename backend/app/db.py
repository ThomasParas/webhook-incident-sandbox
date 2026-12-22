"""Async engine, session dependency and schema creation."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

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


@asynccontextmanager
async def eval_run_lock(run_id: str) -> AsyncIterator[None]:
    """Held while a process executes an eval run. Postgres drops it if that process dies, so a run still
    marked 'running' with no lock has been abandoned."""
    # A connection of its own, so long evals do not use up the pool. Closing it releases the lock.
    engine = create_async_engine(get_settings().database_url, poolclass=NullPool)
    async with engine.connect() as conn:
        await conn.execute(select(func.pg_advisory_lock(func.hashtextextended(run_id, 0))))
        await conn.commit()
        yield


async def fail_interrupted_evals() -> None:
    """Mark abandoned eval runs as failed. Runs that another process, such as the CLI, is still executing
    are left alone."""
    async with get_sessionmaker()() as session:
        for run_id in list(await session.scalars(select(EvalRun.id).where(EvalRun.status == "running"))):
            if await session.scalar(select(func.pg_try_advisory_xact_lock(func.hashtextextended(run_id, 0)))):
                await session.execute(
                    update(EvalRun).where(EvalRun.id == run_id, EvalRun.status == "running")
                    .values(status="failed", error="Interrupted by an API restart.")
                )
        await session.commit()
