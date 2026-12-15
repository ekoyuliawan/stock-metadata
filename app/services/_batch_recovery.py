"""SQLite lock retry helpers and stale inflight batch recovery."""

import asyncio
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.db.base import utcnow
from app.domain.batch_lifecycle import ItemTallies, derive_batch_status
from app.models import GenerationBatch
from app.models.enums import ItemStatus, LogCategory
from app.repositories import credit_repo, generation_repo, log_repo
from app.services import batch_events
from app.services.events import EventBus

log = get_logger("batch_recovery")
STALE_PROCESSING = timedelta(minutes=10)


def _is_transient_db_lock(exc: DBAPIError) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in ("locked", "busy", "deadlock", "could not serialize"))


async def commit_with_retry(session: AsyncSession, attempts: int = 5) -> None:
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


async def _recover_batch(
    session: AsyncSession, batch: GenerationBatch, cutoff: Any, fail_all_inflight: bool
) -> tuple[int, dict[str, Any] | None]:
    active = await generation_repo.items_by_status(session, batch.id, [ItemStatus.PENDING, ItemStatus.PROCESSING])
    recovered = 0
    for item in active:
        ref_time = batch.started_at or batch.updated_at if item.status == ItemStatus.PENDING else item.updated_at
        if not fail_all_inflight and ref_time >= cutoff:
            continue
        won = await generation_repo.transition_item_cas(
            session,
            item.id,
            allowed_statuses=(ItemStatus.PENDING, ItemStatus.PROCESSING),
            values={
                "status": ItemStatus.FAILED,
                "error_code": item.error_code or "interrupted",
                "error_message": item.error_message
                or "Processing was interrupted or timed out. Reserved credits were refunded; please retry.",
            },
        )
        if not won:
            continue
        await credit_repo.refund_item_cas(session, item, "Recovered interrupted job")
        recovered += 1
    batch_ref = batch.started_at or batch.updated_at
    if not (recovered or fail_all_inflight or (not active and batch_ref < cutoff)):
        return recovered, None
    counts = await generation_repo.recount_batch(session, batch.id)
    tallies = ItemTallies.from_counts(counts)
    if tallies.has_active:
        return recovered, None
    batch.status = derive_batch_status(tallies, cancel_requested=batch.cancel_requested)
    batch.completed_at = batch.completed_at or utcnow()
    return recovered, batch_events.terminal_event(batch, counts)


async def recover_stale_batches(
    sf: async_sessionmaker[AsyncSession],
    events: EventBus,
    *,
    stale_after: timedelta = STALE_PROCESSING,
    fail_all_inflight: bool = False,
) -> int:
    cutoff = utcnow() - stale_after
    recovered_items, finalized = 0, []
    async with sf() as session:
        for batch in await generation_repo.list_inflight_batches(session):
            recovered, payload = await _recover_batch(session, batch, cutoff, fail_all_inflight)
            recovered_items += recovered
            if payload is not None:
                finalized.append(payload)
        if recovered_items or finalized:
            await commit_with_retry(session)
    for payload in finalized:
        await batch_events.safe_publish(events, str(payload["batch_id"]), payload)
    if recovered_items:
        log.warning("stale_jobs_recovered", count=recovered_items, batches=len(finalized))
    return recovered_items


async def finalize_batch_state(
    sf: async_sessionmaker[AsyncSession],
    events: EventBus,
    batch_id: uuid.UUID,
    *,
    fail_stranded: bool = True,
) -> None:
    payload: dict[str, Any] | None = None
    async with sf() as session:
        batch = await generation_repo.get_batch(session, batch_id)
        if batch is None:
            return
        if fail_stranded:
            stranded = await generation_repo.items_by_status(
                session, batch_id, [ItemStatus.PENDING, ItemStatus.PROCESSING]
            )
            for item in stranded:
                code = item.error_code or "worker_error"
                msg = item.error_message or "Processing stopped unexpectedly. Reserved credits were refunded."
                if not await generation_repo.transition_item_cas(
                    session,
                    item.id,
                    allowed_statuses=(ItemStatus.PENDING, ItemStatus.PROCESSING),
                    values={"status": ItemStatus.FAILED, "error_code": code, "error_message": msg},
                ):
                    continue
                await credit_repo.refund_item_cas(session, item, f"Recovered: {code}")
                await log_repo.add_log(
                    session,
                    LogCategory.BATCH,
                    f"Item {item.id} stranded after batch run and marked failed",
                    0,
                    {"batch_id": str(batch_id)},
                )
        counts = await generation_repo.recount_batch(session, batch_id)
        tallies = ItemTallies.from_counts(counts)
        if not tallies.has_active:
            batch.status = derive_batch_status(tallies, cancel_requested=batch.cancel_requested)
            batch.completed_at = batch.completed_at or utcnow()
            await commit_with_retry(session)
            await session.refresh(batch)
            payload = batch_events.terminal_event(batch, counts)
        else:
            await commit_with_retry(session)
    if payload is not None:
        await batch_events.safe_publish(events, str(batch_id), payload)
