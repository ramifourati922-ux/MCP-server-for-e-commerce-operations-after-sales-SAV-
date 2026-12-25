"""Tests run against a real Postgres database (sav_test), migrated and seeded with a small dataset.

Set SAV_TEST_DATABASE_URL to point elsewhere (CI uses a service container).
"""

import inspect
import os

TEST_URL = os.environ.get(
    "SAV_TEST_DATABASE_URL", "postgresql+psycopg://sav:sav@127.0.0.1:5434/sav_test"
)
# Before any sav_mcp import reads the settings.
os.environ["SAV_DATABASE_URL"] = TEST_URL
os.environ["SAV_TODAY"] = "2026-12-15"
os.environ["SAV_STDIO_ROLE"] = "agent"
os.environ.setdefault("SAV_TOKENS_FILE", "tests/.tokens.json")

from collections.abc import AsyncIterator, Iterator  # noqa: E402

import psycopg  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from sav_mcp.__main__ import db_upgrade  # noqa: E402
from sav_mcp.db import session as db_session  # noqa: E402
from sav_mcp.db.seed import DEFAULT_ANCHOR, seed  # noqa: E402

SMALL = {"customers": 400, "orders": 4000}


def _ensure_database(url: str) -> None:
    parsed = make_url(url)
    admin = parsed.set(drivername="postgresql", database="postgres").render_as_string(
        hide_password=False
    )
    with psycopg.connect(admin, autocommit=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (parsed.database,)
        ).fetchone()
        if not exists:
            conn.execute(f'CREATE DATABASE "{parsed.database}"')


def reseed() -> dict[str, int]:
    return seed(TEST_URL, anchor=DEFAULT_ANCHOR, random_seed=7, **SMALL)


@pytest.fixture(scope="session", autouse=True)
def database() -> Iterator[None]:
    _ensure_database(TEST_URL)
    db_upgrade()
    reseed()
    yield


@pytest.fixture(scope="module")
def fresh_db() -> Iterator[None]:
    """For modules that write: start from the seeded state."""
    reseed()
    yield


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # anyio's plugin runs a test and its async fixtures in one task, which the MCP client's
    # cancel scopes require. Mark every coroutine test for it.
    for item in items:
        if isinstance(item, pytest.Function) and inspect.iscoroutinefunction(item.obj):
            item.add_marker(pytest.mark.anyio)


@pytest.fixture(autouse=True)
async def _dispose_engine(anyio_backend: str) -> AsyncIterator[None]:
    yield
    await db_session.dispose()
