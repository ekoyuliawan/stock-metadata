"""Async engine and session factory."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import StaticPool, event
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings
from app.core.exceptions import ConflictError


def _install_sqlite_pragmas(engine: AsyncEngine, *, is_memory: bool) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_conn: Any, _conn_record: Any) -> None:
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA busy_timeout=30000")
                cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()


def create_engine(settings: Settings) -> AsyncEngine:
    # `hide_parameters`: database error text reaches the server log, and parameters hold emails and hashes.
    if settings.is_sqlite:
        is_memory = ":memory:" in settings.database_url
        kwargs: dict[str, Any] = {"connect_args": {"check_same_thread": False, "timeout": 30}}
        if is_memory:
            kwargs["poolclass"] = StaticPool
        engine = create_async_engine(settings.database_url, hide_parameters=True, **kwargs)
        _install_sqlite_pragmas(engine, is_memory=is_memory)
        return engine
    return create_async_engine(
        settings.database_url, pool_size=10, max_overflow=20, pool_pre_ping=True, hide_parameters=True
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def flush_or_conflict(session: AsyncSession, message: str) -> None:
    """Flush pending ORM writes and map constraint IntegrityError cleanly to 409 Conflict."""
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(message) from exc


async def commit_or_conflict(session: AsyncSession, message: str) -> None:
    """Commit transaction and map constraint IntegrityError cleanly to 409 Conflict."""
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(message) from exc


def _is_transient_db_lock(exc: DBAPIError) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in ("locked", "busy", "deadlock", "could not serialize"))


async def commit_with_retry(session: AsyncSession, attempts: int = 5) -> None:
    """Commit transaction, retrying transient SQLite lock or serialization errors with backoff."""
    delay = 0.05
    for idx in range(attempts):
        try:
            await session.commit()
            return
        except DBAPIError as exc:
            if not _is_transient_db_lock(exc) or idx == attempts - 1:
                raise
            await asyncio.sleep(delay)
            delay = min(delay * 2.0, 0.8)


async def session_scope(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
