import os

# Must run before any app import: settings and the engine are created at import time.
os.environ["APP_ENV"] = "test"
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:55432/tomato_test"
)
os.environ["REDIS_URL"] = os.environ.get("TEST_REDIS_URL", "redis://localhost:56379/15")
os.environ["CELERY_BROKER_URL"] = os.environ["REDIS_URL"]
os.environ["SECRET_KEY"] = "test-secret-key-0123456789abcdef-0123456789"
os.environ["PAYMENT_WEBHOOK_SECRET"] = "whsec_test_secret"
os.environ["ENABLE_EVAL_ACTORS"] = "true"
os.environ["RATE_LIMIT_ENABLED"] = "false"  # enabled explicitly in its own tests
os.environ["LLM_API_KEY"] = ""

import asyncio
import subprocess
import sys
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.database import SessionLocal
from app.integrations.redis import get_redis
from app.main import app
from app.models import Base


async def _ensure_database() -> None:
    url = urlsplit(os.environ["DATABASE_URL"].replace("+asyncpg", ""))
    name = url.path.lstrip("/")
    admin = await asyncpg.connect(url._replace(path="/postgres").geturl())
    try:
        if not await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
            await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()


@pytest.fixture(scope="session", autouse=True)
async def _schema() -> None:
    await _ensure_database()
    # Real migrations, not create_all: tests exercise the same schema production runs.
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        check=True,
        env=os.environ.copy(),
    )


@pytest.fixture(autouse=True)
async def _clean_state(_schema: None) -> AsyncIterator[None]:
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    if tables:
        async with SessionLocal() as session:
            await session.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
            await session.commit()
    await get_redis().flushdb()
    yield


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
