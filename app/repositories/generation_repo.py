"""Assets, batches and items persistence."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import utcnow
from app.domain.batch_lifecycle import SourceCounts
from app.models import GenerationBatch, GenerationItem, TemporaryPreview
from app.models.enums import RUNNING_BATCH_STATUSES, TERMINAL_BATCH_STATUSES, BatchStatus, ItemStatus, PreviewStatus


def _preview_available(now: datetime) -> ColumnElement[bool]:
    """The single rule for whether a Temporary Preview can still be used at `now`."""
    return and_(TemporaryPreview.status == PreviewStatus.UPLOADED, TemporaryPreview.expires_at > now)


async def active_preview_usage(session: AsyncSession, user_id: uuid.UUID, *, now: datetime) -> tuple[int, int]:
    """Count and total bytes of the Contributor's still-usable previews."""
    row = await session.execute(
        select(func.count(), func.coalesce(func.sum(TemporaryPreview.size_bytes), 0)).where(
            TemporaryPreview.user_id == user_id, _preview_available(now)
        )
    )
    count, size = row.one()
    return int(count), int(size)


async def get_preview_for_user(
    session: AsyncSession, preview_id: uuid.UUID, user_id: uuid.UUID
) -> TemporaryPreview | None:
    return await session.scalar(
        select(TemporaryPreview).where(TemporaryPreview.id == preview_id, TemporaryPreview.user_id == user_id)
    )


async def list_previews_for_user(
    session: AsyncSession, preview_ids: list[uuid.UUID], user_id: uuid.UUID
) -> list[TemporaryPreview]:
    result = await session.scalars(
        select(TemporaryPreview).where(TemporaryPreview.id.in_(preview_ids), TemporaryPreview.user_id == user_id)
    )
    return list(result.all())


async def lock_available_previews(
    session: AsyncSession, preview_ids: list[uuid.UUID], user_id: uuid.UUID, *, now: datetime
) -> set[uuid.UUID]:
    """Return the ids still available, holding their rows until commit.

    Uses a write rather than FOR UPDATE, which SQLite ignores, so a concurrent delete waits in both dialects.
    """
    if not preview_ids:
        return set()
    result = await session.scalars(
        update(TemporaryPreview)
        .where(TemporaryPreview.id.in_(preview_ids), TemporaryPreview.user_id == user_id, _preview_available(now))
        .values(updated_at=now)
        .returning(TemporaryPreview.id)
        .execution_options(synchronize_session=False)
    )
    return set(result.all())


async def preview_ids_used_by_items(session: AsyncSession, preview_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    result = await session.scalars(select(GenerationItem.asset_id).where(GenerationItem.asset_id.in_(preview_ids)))
    return {preview_id for preview_id in result.all() if preview_id is not None}


async def preview_has_active_item(session: AsyncSession, preview_id: uuid.UUID) -> bool:
    active = await session.scalar(
        select(GenerationItem.id)
        .where(
            GenerationItem.asset_id == preview_id,
            GenerationItem.status.in_([ItemStatus.PENDING, ItemStatus.PROCESSING]),
        )
        .limit(1)
    )
    return active is not None


async def expired_previews(session: AsyncSession, now: datetime, limit: int = 500) -> list[TemporaryPreview]:
    result = await session.scalars(
        select(TemporaryPreview)
        .where(
            TemporaryPreview.expires_at <= now,
            TemporaryPreview.status.in_([PreviewStatus.PENDING, PreviewStatus.UPLOADED]),
        )
        .limit(limit)
    )
    return list(result.all())


async def get_batch(session: AsyncSession, batch_id: uuid.UUID) -> GenerationBatch | None:
    return await session.get(GenerationBatch, batch_id)


async def get_batch_for_user(session: AsyncSession, batch_id: uuid.UUID, user_id: uuid.UUID) -> GenerationBatch | None:
    return await session.scalar(
        select(GenerationBatch).where(GenerationBatch.id == batch_id, GenerationBatch.user_id == user_id)
    )


async def list_batches(
    session: AsyncSession, user_id: uuid.UUID, limit: int = 50, offset: int = 0
) -> list[GenerationBatch]:
    result = await session.scalars(
        select(GenerationBatch)
        .where(GenerationBatch.user_id == user_id)
        .order_by(GenerationBatch.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(result.all())


async def list_inflight_batches(session: AsyncSession, limit: int = 200) -> list[GenerationBatch]:
    result = await session.scalars(
        select(GenerationBatch)
        .where(GenerationBatch.status.in_([BatchStatus.PENDING, BatchStatus.PROCESSING]))
        .order_by(GenerationBatch.created_at)
        .limit(limit)
    )
    return list(result.all())


async def list_items(session: AsyncSession, batch_id: uuid.UUID) -> list[GenerationItem]:
    result = await session.scalars(
        select(GenerationItem)
        .where(GenerationItem.batch_id == batch_id)
        .order_by(GenerationItem.created_at, GenerationItem.id)
    )
    return list(result.all())


async def get_item(session: AsyncSession, item_id: uuid.UUID) -> GenerationItem | None:
    return await session.get(GenerationItem, item_id)


async def claim_pending_item(session: AsyncSession, item_id: uuid.UUID, now: datetime) -> bool:
    """Atomically transition one item from pending -> processing; returns False if already claimed."""
    result = await session.execute(
        update(GenerationItem)
        .where(GenerationItem.id == item_id, GenerationItem.status == ItemStatus.PENDING)
        .values(status=ItemStatus.PROCESSING, updated_at=now)
        .execution_options(synchronize_session="fetch")
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def transition_item_cas(
    session: AsyncSession,
    item_id: uuid.UUID,
    *,
    allowed_statuses: tuple[str, ...],
    values: dict[str, Any],
    require_unrefunded: bool = False,
    now: datetime | None = None,
) -> bool:
    """Atomically update a GenerationItem only if DB status still matches allowed_statuses."""
    stmt = update(GenerationItem).where(
        GenerationItem.id == item_id,
        GenerationItem.status.in_(allowed_statuses),
    )
    if require_unrefunded:
        stmt = stmt.where(GenerationItem.credits_refunded.is_(False))
    patch = dict(values)
    if now is not None and "updated_at" not in patch:
        patch["updated_at"] = now
    result = await session.execute(stmt.values(**patch).execution_options(synchronize_session="fetch"))
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def request_batch_cancel_cas(
    session: AsyncSession,
    batch_id: uuid.UUID,
    *,
    user_id: uuid.UUID,
    now: datetime | None = None,
) -> bool:
    """Atomically flag a running Batch as cancel_requested; returns False if already terminal."""
    result = await session.execute(
        update(GenerationBatch)
        .where(
            GenerationBatch.id == batch_id,
            GenerationBatch.user_id == user_id,
            GenerationBatch.status.in_(RUNNING_BATCH_STATUSES),
        )
        .values(cancel_requested=True, updated_at=now or utcnow())
        .execution_options(synchronize_session="fetch")
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def claim_batch_run(
    session: AsyncSession,
    batch_id: uuid.UUID,
    *,
    status: str,
    started_at: datetime | None,
    now: datetime,
) -> bool:
    """Atomically start a run of a Batch; False if another run started it since `status` and `started_at` were read."""
    result = await session.execute(
        update(GenerationBatch)
        .where(
            GenerationBatch.id == batch_id,
            GenerationBatch.status == status,
            GenerationBatch.started_at == started_at,  # `== None` renders IS NULL
            GenerationBatch.cancel_requested.is_(False),
        )
        .values(status=BatchStatus.PROCESSING, started_at=now, updated_at=now)
        .execution_options(synchronize_session="fetch")
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def claim_unstarted_batch(
    session: AsyncSession, batch_id: uuid.UUID, *, queued_at: datetime, undo_regenerate: bool, now: datetime
) -> bool:
    """Atomically take a Batch that no run has started, so `claim_batch_run` can no longer win it.

    `queued_at` is the `updated_at` of the submit or requeue being undone: False for a newer one.
    """
    values: dict[str, Any] = {"status": BatchStatus.FAILED, "updated_at": now}
    if undo_regenerate:
        values["regen_count"] = GenerationBatch.regen_count - 1
    result = await session.execute(
        update(GenerationBatch)
        .where(
            GenerationBatch.id == batch_id,
            GenerationBatch.status == BatchStatus.PENDING,
            GenerationBatch.started_at.is_(None),
            GenerationBatch.updated_at == queued_at,
        )
        .values(**values)
        .execution_options(synchronize_session="fetch")
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def claim_batch_for_requeue(
    session: AsyncSession,
    batch_id: uuid.UUID,
    *,
    user_id: uuid.UUID,
    model_row_id: uuid.UUID,
    key_source: str,
    increment_regen: bool = False,
    max_regenerations: int | None = None,
    now: datetime | None = None,
) -> bool:
    """Atomically transition a terminal Batch back to PENDING for Retry or Regenerate."""
    stmt = update(GenerationBatch).where(
        GenerationBatch.id == batch_id,
        GenerationBatch.user_id == user_id,
        GenerationBatch.status.in_(TERMINAL_BATCH_STATUSES),
    )
    values: dict[str, Any] = {
        "model_row_id": model_row_id,
        "key_source": key_source,
        "status": BatchStatus.PENDING,
        "cancel_requested": False,
        "started_at": None,
        "completed_at": None,
        "updated_at": now or utcnow(),
    }
    if increment_regen:
        if max_regenerations is not None:
            stmt = stmt.where(GenerationBatch.regen_count < max_regenerations)
        values["regen_count"] = GenerationBatch.regen_count + 1
    result = await session.execute(stmt.values(**values).execution_options(synchronize_session="fetch"))
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def items_by_status(session: AsyncSession, batch_id: uuid.UUID, statuses: list[str]) -> list[GenerationItem]:
    result = await session.scalars(
        select(GenerationItem)
        .where(GenerationItem.batch_id == batch_id, GenerationItem.status.in_(statuses))
        .order_by(GenerationItem.created_at, GenerationItem.id)
    )
    return list(result.all())


async def recount_batch(
    session: AsyncSession, batch_id: uuid.UUID, *, now: datetime | None = None
) -> dict[str, int]:
    rows = (
        await session.execute(
            select(GenerationItem.status, func.count())
            .where(GenerationItem.batch_id == batch_id)
            .group_by(GenerationItem.status)
        )
    ).all()
    counts = {status: int(n) for status, n in rows}
    values: dict[str, Any] = {
        "completed_items": counts.get(ItemStatus.COMPLETED, 0),
        "failed_items": counts.get(ItemStatus.FAILED, 0),
        "canceled_items": counts.get(ItemStatus.CANCELED, 0),
    }
    if now is not None:
        values["updated_at"] = now
    await session.execute(
        update(GenerationBatch)
        .where(GenerationBatch.id == batch_id)
        .values(**values)
        .execution_options(synchronize_session="fetch")
    )
    return counts


async def count_items_with_source_by_batch(
    session: AsyncSession,
    batch_ids: list[uuid.UUID],
    *,
    now: datetime,
) -> dict[uuid.UUID, SourceCounts]:
    """Per Batch, count Items whose Text Concept or Temporary Preview is still available."""
    if not batch_ids:
        return {}
    stmt = (
        select(
            GenerationItem.batch_id,
            func.count(GenerationItem.id),
            func.count(case((GenerationItem.status == ItemStatus.FAILED, GenerationItem.id))),
        )
        .outerjoin(TemporaryPreview, GenerationItem.asset_id == TemporaryPreview.id)
        .where(
            GenerationItem.batch_id.in_(batch_ids),
            or_(
                and_(GenerationItem.asset_id.is_(None), GenerationItem.text_input != ""),
                and_(GenerationItem.asset_id.is_not(None), _preview_available(now)),
            ),
        )
        .group_by(GenerationItem.batch_id)
    )
    rows = (await session.execute(stmt)).all()
    return {batch_id: SourceCounts(items=int(total), failed_items=int(failed)) for batch_id, total, failed in rows}


async def first_item_names_by_batch(
    session: AsyncSession, user_id: uuid.UUID, batch_ids: list[uuid.UUID]
) -> dict[uuid.UUID, str]:
    """What to call each Batch: its first Item's file name, or the start of its Text Concept."""
    if not batch_ids:
        return {}
    name = case(
        (GenerationItem.text_input != "", func.substr(GenerationItem.text_input, 1, 200)),
        else_=GenerationItem.original_filename,
    )
    position = func.row_number().over(
        partition_by=GenerationItem.batch_id, order_by=(GenerationItem.created_at, GenerationItem.id)
    )
    ranked = (
        select(GenerationItem.batch_id, name.label("name"), position.label("position"))
        .where(GenerationItem.user_id == user_id, GenerationItem.batch_id.in_(batch_ids))
        .subquery()
    )
    rows = await session.execute(select(ranked.c.batch_id, ranked.c.name).where(ranked.c.position == 1))
    return {batch_id: str(first) for batch_id, first in rows.all()}
