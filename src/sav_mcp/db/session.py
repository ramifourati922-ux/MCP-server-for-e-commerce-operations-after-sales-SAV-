"""Engines and sessions.

The server is async and uses asyncpg (psycopg's async mode needs a selector event loop, which is
not the default on Windows). Migrations and the seed are sync and use psycopg.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from sav_mcp.config import get_settings


def sync_url(url: str | None = None) -> str:
    return (
        make_url(url or get_settings().database_url)
        .set(drivername="postgresql+psycopg")
        .render_as_string(hide_password=False)
    )


def async_url(url: str | None = None) -> str:
    return (
        make_url(url or get_settings().database_url)
        .set(drivername="postgresql+asyncpg")
        .render_as_string(hide_password=False)
    )


@lru_cache
def get_engine() -> AsyncEngine:
    return create_async_engine(async_url(), pool_size=5, max_overflow=5, pool_pre_ping=True)


@lru_cache
def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_engine(), expire_on_commit=False)


def get_sync_engine(url: str | None = None) -> Engine:
    return create_engine(sync_url(url))


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """A session whose transaction is committed on success and rolled back on error."""
    async with get_sessionmaker()() as session, session.begin():
        yield session


async def dispose() -> None:
    if get_engine.cache_info().currsize:
        await get_engine().dispose()
        get_engine.cache_clear()
        get_sessionmaker.cache_clear()
