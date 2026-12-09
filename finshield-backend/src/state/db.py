"""Async SQLAlchemy 2.0 database engine, session factory, and schema initialization."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool, StaticPool

from src.core.config import settings
from src.state.models import Base

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None
_current_url: str | None = None
_schema_initialized: bool = False


def configure_database(database_url: str | None = None) -> AsyncEngine:
    """Create or reconfigure the async SQLAlchemy engine and session factory."""
    global _engine, _session_factory, _current_url, _schema_initialized
    url = database_url or settings.database_url
    if _engine is not None and _current_url == url:
        return _engine

    kwargs: dict[str, object] = {"echo": False}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in url:
            kwargs["poolclass"] = StaticPool
        else:
            kwargs["poolclass"] = NullPool
    else:
        kwargs["pool_pre_ping"] = True
        kwargs["pool_size"] = 10
        kwargs["max_overflow"] = 20

    _engine = create_async_engine(url, **kwargs)
    if url.startswith("sqlite") and ":memory:" not in url:

        @event.listens_for(_engine.sync_engine, "connect")
        def _set_sqlite_wal(dbapi_conn, _conn_record):  # type: ignore[no-untyped-def]
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()
    _session_factory = async_sessionmaker(_engine, expire_on_commit=False, class_=AsyncSession)
    _current_url = url
    _schema_initialized = False
    return _engine


def get_engine() -> AsyncEngine:
    if _engine is None:
        return configure_database()
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    if _session_factory is None:
        configure_database()
    assert _session_factory is not None
    return _session_factory


async def init_db(*, force: bool = False) -> None:
    """Auto-create database tables for local dev/Docker startup if not initialized."""
    global _schema_initialized
    if _schema_initialized and not force:
        return
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    _schema_initialized = True


async def reset_db() -> None:
    """Drop and recreate all tables (for tests)."""
    global _schema_initialized
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    _schema_initialized = True


@asynccontextmanager
async def get_db_session() -> AsyncIterator[AsyncSession]:
    """Provide an async SQLAlchemy session."""
    if settings.auto_create_tables and not _schema_initialized:
        await init_db()
    factory = get_session_factory()
    async with factory() as session:
        yield session


async def check_db_health() -> bool:
    """Run a lightweight SELECT 1 check."""
    engine = get_engine()
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
    return True
