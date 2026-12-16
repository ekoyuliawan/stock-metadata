"""Atomic batch & item state transitions, CAS refunds, stale recovery, and SSE emissions."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, assert_never

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.db.base import utcnow
from app.domain import batch_lifecycle as bl
from app.models import GenerationBatch, GenerationItem
from app.models.enums import BatchStatus, ItemStatus, LogCategory
from app.repositories import credit_repo, generation_repo, log_repo, provider_repo
from app.services import batch_events
from app.services._batch_recovery import STALE_PROCESSING as STALE_PROCESSING
from app.services._batch_recovery import commit_with_retry as commit_with_retry
from app.services._batch_recovery import finalize_batch_state, recover_stale_batches
from app.services.events import EventBus
from app.services.storage_service import AssetService

log = get_logger("batch_state")
DEFAULT_ITEM_TIMEOUT_FLOOR = 120.0
type SessionFactory = async_sessionmaker[AsyncSession]


@dataclass(frozen=True, slots=True)
class ClaimedItemData:
    batch_id: uuid.UUID
    item_id: uuid.UUID
    user_id: uuid.UUID
    model_id: uuid.UUID | None
    asset_id: uuid.UUID | None
    storage_key: str | None
    mime_type: str
    text_input: str
    user_context: str
    filename: str
    timeout_seconds: float


class ClaimedItemTicket:
    """Short-lived work ticket that settles item metadata OR CAS-refunds credits atomically."""

    def __init__(self, state: BatchStateMachine, data: ClaimedItemData) -> None:
        self.data = data
        self._state = state
        self._settled = False

    async def settle(self, settlement: bl.ItemSettlement, *, started_at: datetime) -> None:
        self._settled = True
        await self._state.settle_item(self.data, settlement, started_at=started_at)


class BatchStateMachine:
    """Sole coordinator of item/batch transitions, CAS refunds, SQLite lock retries, and SSE events."""

    def __init__(self, sf: SessionFactory, assets: AssetService, events: EventBus) -> None:
        self._sf, self._assets, self._events = sf, assets, events

    async def start_batch(self, batch_id: uuid.UUID) -> list[uuid.UUID] | None:
        async with self._sf() as session:
            batch = await generation_repo.get_batch(session, batch_id)
            if batch is None:
                return None
            stale = utcnow() - STALE_PROCESSING
            for item in await generation_repo.items_by_status(session, batch_id, [ItemStatus.PROCESSING]):
                if item.updated_at < stale:
                    item.status = ItemStatus.PENDING
            batch.status = BatchStatus.PROCESSING
            batch.started_at = batch.started_at or utcnow()
            pending = [i.id for i in await generation_repo.items_by_status(session, batch_id, [ItemStatus.PENDING])]
            await commit_with_retry(session)
        await batch_events.safe_publish(
            self._events, str(batch_id), {"type": "batch", "status": BatchStatus.PROCESSING, "batch_id": str(batch_id)}
        )
        return pending

    async def _claim_tx(
        self, batch_id: uuid.UUID, item_id: uuid.UUID, timeout_override: float | None
    ) -> tuple[ClaimedItemData | None, dict[str, Any] | None]:
        async with self._sf() as session:
            if not await generation_repo.claim_pending_item(session, item_id, utcnow()):
                await commit_with_retry(session)
                return None, None
            item = await generation_repo.get_item(session, item_id)
            batch = await generation_repo.get_batch(session, batch_id)
            if item is None or batch is None:
                await commit_with_retry(session)
                return None, None
            if batch.cancel_requested:
                won = await generation_repo.transition_item_cas(
                    session, item_id, allowed_statuses=(ItemStatus.PROCESSING,),
                    values={"status": ItemStatus.CANCELED},
                )
                if won:
                    await credit_repo.refund_item_cas(session, item, "Batch canceled")
                await generation_repo.recount_batch(session, batch_id)
                await commit_with_retry(session)
                ev = batch_events.item_event(batch_id, item_id, ItemStatus.CANCELED, item.original_filename, "")
                return None, ev
            asset = await generation_repo.get_asset(session, item.asset_id) if item.asset_id is not None else None
            cfg = await provider_repo.get_settings_row(session)
            timeout_s = (
                timeout_override
                if timeout_override is not None
                else max(float(cfg.api_timeout_seconds) * 2.5, DEFAULT_ITEM_TIMEOUT_FLOOR)
            )
            data = ClaimedItemData(
                batch_id=batch_id, item_id=item_id, user_id=item.user_id, model_id=batch.model_row_id,
                asset_id=item.asset_id, storage_key=asset.storage_key if asset else None,
                mime_type=asset.mime_type if asset else "", text_input=item.text_input,
                user_context=batch.user_context, filename=item.original_filename, timeout_seconds=timeout_s,
            )
            await commit_with_retry(session)
            return data, None

    @asynccontextmanager
    async def claim_item(
        self, batch_id: uuid.UUID, item_id: uuid.UUID, *, timeout_override: float | None = None
    ) -> AsyncIterator[ClaimedItemTicket | None]:
        """Claim pending item in a short transaction, then release DB session during AI I/O."""
        data, cancel_ev = await self._claim_tx(batch_id, item_id, timeout_override)
        if cancel_ev is not None:
            await batch_events.safe_publish(self._events, str(batch_id), cancel_ev)
        if data is None:
            yield None
            return
        ticket = ClaimedItemTicket(self, data)
        await batch_events.safe_publish(
            self._events,
            str(batch_id),
            batch_events.item_event(batch_id, item_id, ItemStatus.PROCESSING, data.filename, ""),
        )
        try:
            yield ticket
        except Exception as exc:
            log.exception(
                "item_lifecycle_error", batch_id=str(batch_id), item_id=str(item_id), error=type(exc).__name__
            )
            if not ticket._settled:
                await self.force_mark_failed(batch_id, item_id, data.filename, exc)
            return
        if not ticket._settled:
            await self.force_mark_failed(
                batch_id, item_id, data.filename, RuntimeError("Worker exited without settling item.")
            )

    async def log_storage_error(
        self, batch_id: uuid.UUID, item_id: uuid.UUID, storage_key: str, message: str
    ) -> None:
        async with self._sf() as session:
            await log_repo.add_log(
                session, LogCategory.STORAGE, f"Item {item_id} storage read failed: {message}"[:1000],
                503, {"batch_id": str(batch_id), "item_id": str(item_id), "storage_key": storage_key},
            )
            await commit_with_retry(session)

    async def settle_item(
        self, data: ClaimedItemData, settlement: bl.ItemSettlement, *, started_at: datetime
    ) -> None:
        status, err_msg, counts = ItemStatus.FAILED, "", {}
        async with self._sf() as session:
            item = await generation_repo.get_item(session, data.item_id)
            if item is None or item.credits_refunded or item.status != ItemStatus.PROCESSING:
                return
            match settlement:
                case bl.CompleteItem():
                    if not await self._apply_complete(session, item, settlement, data.asset_id):
                        return
                    status = ItemStatus.COMPLETED
                case bl.FailItem():
                    err_msg, won = await self._apply_fail(session, item, settlement, data.batch_id, started_at)
                    if not won:
                        return
                case bl.CancelItem():
                    if not await generation_repo.transition_item_cas(
                        session, item.id, allowed_statuses=(ItemStatus.PROCESSING,),
                        values={"status": ItemStatus.CANCELED},
                    ):
                        return
                    status = ItemStatus.CANCELED
                    await credit_repo.refund_item_cas(session, item, settlement.refund_note)
                case _ as unreachable:
                    assert_never(unreachable)
            counts = await generation_repo.recount_batch(session, data.batch_id)
            await commit_with_retry(session)
        await batch_events.safe_publish(
            self._events, str(data.batch_id),
            batch_events.item_event(data.batch_id, data.item_id, status, data.filename, err_msg),
        )
        await batch_events.safe_publish(
            self._events, str(data.batch_id), batch_events.progress_event(data.batch_id, counts)
        )

    async def _apply_complete(
        self, session: AsyncSession, item: GenerationItem, s: bl.CompleteItem, asset_id: uuid.UUID | None
    ) -> bool:
        meta, audit = s.metadata, s.metadata.pre_generation_audit
        won = await generation_repo.transition_item_cas(
            session, item.id, allowed_statuses=(ItemStatus.PROCESSING,), require_unrefunded=True,
            values={
                "status": ItemStatus.COMPLETED, "content_type": meta.content_type, "category": meta.category,
                "category_id": meta.category_id, "title": meta.title, "keywords": meta.keywords,
                "audit": audit.model_dump(), "active_modules": audit.detected_modules,
                "commercial_concept": audit.commercial_concept, "model_row_id": s.model_id,
                "model_label_used": s.model_label, "provider_name_used": s.provider_name,
                "fallback_chain": list(s.fallback_chain), "processing_time_ms": s.elapsed_ms,
                "completed_at": utcnow(),
            },
        )
        if not won:
            return False
        if asset_id is not None and (asset := await generation_repo.get_asset(session, asset_id)) is not None:
            await self._assets.purge(session, asset)
        return True

    @staticmethod
    async def _apply_fail(
        session: AsyncSession, item: GenerationItem, s: bl.FailItem, batch_id: uuid.UUID, started_at: datetime
    ) -> tuple[str, bool]:
        err_msg = s.error_message[:1000]
        won = await generation_repo.transition_item_cas(
            session, item.id, allowed_statuses=(ItemStatus.PROCESSING,),
            values={
                "status": ItemStatus.FAILED, "error_code": s.error_code, "error_message": err_msg,
                "fallback_chain": list(s.fallback_chain), "available_fallbacks": list(s.available_fallbacks),
                "processing_time_ms": int((utcnow() - started_at).total_seconds() * 1000),
            },
        )
        if not won:
            return err_msg, False
        await credit_repo.refund_item_cas(session, item, s.refund_note or f"Failed: {s.error_code}")
        await log_repo.add_log(
            session, LogCategory.BATCH, f"Item {item.id} failed: {s.error_code}", 0,
            {"batch_id": str(batch_id), "fallback_chain": list(s.fallback_chain), "error": err_msg[:300]},
        )
        return err_msg, True

    async def force_mark_failed(self, batch_id: uuid.UUID, item_id: uuid.UUID, filename: str, exc: Exception) -> None:
        try:
            err_msg = f"{type(exc).__name__}: {exc}"[:1000]
            async with self._sf() as session:
                item = await generation_repo.get_item(session, item_id)
                if item is None:
                    return
                if not await generation_repo.transition_item_cas(
                    session, item_id, allowed_statuses=(ItemStatus.PENDING, ItemStatus.PROCESSING),
                    values={"status": ItemStatus.FAILED, "error_code": "internal_error", "error_message": err_msg},
                ):
                    return
                await credit_repo.refund_item_cas(session, item, "Failed: internal_error")
                await generation_repo.recount_batch(session, batch_id)
                await commit_with_retry(session)
            await batch_events.safe_publish(
                self._events, str(batch_id),
                batch_events.item_event(batch_id, item_id, ItemStatus.FAILED, filename, err_msg[:300]),
            )
        except Exception:
            log.exception("item_force_fail_error", batch_id=str(batch_id), item_id=str(item_id))

    @staticmethod
    async def cancel_pending_items(session: AsyncSession, batch: GenerationBatch) -> dict[str, Any]:
        batch.cancel_requested = True
        for item in await generation_repo.items_by_status(session, batch.id, [ItemStatus.PENDING]):
            if await generation_repo.transition_item_cas(
                session, item.id, allowed_statuses=(ItemStatus.PENDING,), values={"status": ItemStatus.CANCELED}
            ):
                await credit_repo.refund_item_cas(session, item, "Batch canceled")
        counts = await generation_repo.recount_batch(session, batch.id)
        if counts.get(ItemStatus.PROCESSING, 0) == 0:
            batch.status, batch.completed_at = BatchStatus.CANCELED, utcnow()
            return batch_events.terminal_event(batch, counts)
        return batch_events.snapshot_event(batch)

    async def finalize_batch(self, batch_id: uuid.UUID, *, fail_stranded: bool = True) -> None:
        await finalize_batch_state(self._sf, self._events, batch_id, fail_stranded=fail_stranded)

    async def recover_stale(self, *, stale_after: timedelta = STALE_PROCESSING, fail_all_inflight: bool = False) -> int:
        return await recover_stale_batches(
            self._sf, self._events, stale_after=stale_after, fail_all_inflight=fail_all_inflight
        )
