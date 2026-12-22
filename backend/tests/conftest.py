"""Tests that touch the database use real Postgres, in a separate `sandbox_test` database.

Start it with `docker compose up -d postgres`, or point TEST_DATABASE_URL at another server. The named
database is dropped and recreated on every run, so it must end in `_test`.
"""

import os
from collections.abc import AsyncIterator, Iterator

import pytest

TEST_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://sandbox:sandbox@localhost:5442/sandbox_test"
)
# Set before any app import. Blank keys guarantee that no test can reach a paid API.
os.environ["DATABASE_URL"] = TEST_URL
os.environ["LLM_PROVIDER"] = "mock"
for _name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY",
              "LLM_PRICE_INPUT_PER_MTOK", "LLM_PRICE_OUTPUT_PER_MTOK"):
    os.environ[_name] = ""

import asyncpg  # noqa: E402
import httpx  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker  # noqa: E402

from app.config import Settings, get_settings  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _ignore_dotenv() -> Iterator[None]:
    """A developer's .env may hold real keys. Tests must not see them."""
    Settings.model_config["env_file"] = None
    get_settings.cache_clear()
    assert get_settings().anthropic_api_key is None
    yield


@pytest.fixture(scope="session")
async def sessions(_ignore_dotenv: None) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    from app.db import get_engine, get_sessionmaker, init_db

    url = make_url(TEST_URL)
    name = url.database or ""
    assert name.endswith("_test"), "TEST_DATABASE_URL must name a database ending in _test"
    try:
        admin = await asyncpg.connect(user=url.username, password=url.password, host=url.host, port=url.port,
                                      database="postgres")
    except OSError as exc:
        pytest.fail(f"Postgres is not reachable at {url.host}:{url.port}. "
                    f"Run `docker compose up -d postgres` first. ({exc})")
    await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    await admin.execute(f'CREATE DATABASE "{name}"')
    await admin.close()
    await init_db()
    yield get_sessionmaker()
    await get_engine().dispose()


@pytest.fixture
async def client(sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[httpx.AsyncClient]:
    from app.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c
