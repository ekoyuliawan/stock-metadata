"""System error log persistence."""

from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import request_id_ctx
from app.db.base import utcnow
from app.models import SystemErrorLog


async def add_log(
    session: AsyncSession,
    category: str,
    message: str,
    http_status: int = 0,
    details: dict[str, Any] | None = None,
) -> SystemErrorLog:
    row = SystemErrorLog(
        category=category,
        http_status=http_status,
        message=message[:2000],
        details=details or {},
        request_id=request_id_ctx.get(),
        created_at=utcnow(),
    )
    session.add(row)
    await session.flush()
    return row


async def list_logs(
    session: AsyncSession, category: str | None = None, limit: int = 100, offset: int = 0
) -> tuple[list[SystemErrorLog], int]:
    stmt = select(SystemErrorLog)
    count_stmt = select(func.count()).select_from(SystemErrorLog)
    if category:
        stmt = stmt.where(SystemErrorLog.category == category)
        count_stmt = count_stmt.where(SystemErrorLog.category == category)
    rows = await session.scalars(stmt.order_by(SystemErrorLog.id.desc()).limit(limit).offset(offset))
    total = int(await session.scalar(count_stmt) or 0)
    return list(rows.all()), total


async def clear_logs(session: AsyncSession, category: str | None = None) -> None:
    stmt = delete(SystemErrorLog)
    if category:
        stmt = stmt.where(SystemErrorLog.category == category)
    await session.execute(stmt)


async def prune_old_logs(session: AsyncSession, cutoff: datetime) -> int:
    res = await session.execute(delete(SystemErrorLog).where(SystemErrorLog.created_at < cutoff))
    return int(res.rowcount or 0)  # type: ignore[attr-defined]
