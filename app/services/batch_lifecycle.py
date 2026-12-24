"""Deep Batch & Item lifecycle coordinator (submissions, CAS transitions, worker runs, Recovery)."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, assert_never

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.constants import MAX_REGENERATE
from app.core.exceptions import (
    ConflictError,
    DomainValidationError,
    ForbiddenError,
    NotFoundError,
    TurnstileError,
)
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.session import commit_or_conflict, commit_with_retry, flush_or_conflict
from app.domain.batch_lifecycle import (
    STALE_PROCESSING,
    TERMINAL_ITEM_STATUSES,
    ClaimedItem,
    CompleteItem,
    FailItem,
    ItemSettlement,
    ItemTallies,
    compute_can_regenerate,
    derive_batch_status,
    is_preview_available,
)
from app.models import AIModel, AIProvider, GenerationBatch, GenerationItem, TemporaryPreview, User
from app.models.enums import (
    RUNNING_BATCH_STATUSES,
    BatchStatus,
    ExportFormat,
    InputMode,
    ItemStatus,
    LogCategory,
    PreviewStatus,
)
from app.repositories import credit_repo, generation_repo, log_repo, provider_repo, user_repo
from app.schemas.generation import BatchCreate, BatchOut, ItemOut
from app.services import batch_events, billing_service, csv_service
from app.services.events import EventBus
from app.services.temporary_previews import TemporaryPreviews
from app.services.turnstile_service import TurnstileService
from app.worker.queue import TaskQueue

log = get_logger("batch_lifecycle")
DEFAULT_ITEM_TIMEOUT_FLOOR = 120.0
type SessionFactory = async_sessionmaker[AsyncSession]
type Clock = Callable[[], datetime]
type ItemExecutor = Callable[[ClaimedItem], Awaitable[ItemSettlement]]


@dataclass(frozen=True, slots=True)
class BatchCsvExport:
    filename: str
    content: str


def _item_to_out(item: GenerationItem) -> ItemOut:
    out = ItemOut.model_validate(item)
    out.title_length = len(item.title)
    out.keyword_count = len([k for k in item.keywords.split(",") if k.strip()])
    return out


def _build_batch_out(
    batch: GenerationBatch,
    *,
    regenerable_items: int,
    items: list[ItemOut] | None = None,
) -> BatchOut:
    out = BatchOut.model_validate(batch)
    out.regenerable_items = regenerable_items
    out.max_regenerations = MAX_REGENERATE
    out.can_regenerate = compute_can_regenerate(
        status=batch.status,
        regen_count=batch.regen_count,
        regenerable_items=regenerable_items,
        max_regenerations=MAX_REGENERATE,
    )
    if items is not None:
        out.items = items
    return out


def _has_source(item: GenerationItem, asset: TemporaryPreview | None, *, now: datetime) -> bool:
    if item.asset_id is None:
        return bool(item.text_input)
    return asset is not None and is_preview_available(asset.status, asset.expires_at, now=now)


class BatchLifecycle:
    """Sole coordinator of Batch & Item transitions, CAS refunds, Recovery, and post-commit SSE."""

    def __init__(
        self,
        session_factory: SessionFactory,
        assets: TemporaryPreviews,
        events: EventBus,
        queue: TaskQueue,
        turnstile: TurnstileService,
        *,
        clock: Clock = utcnow,
    ) -> None:
        self._sf = session_factory
        self._previews = assets
        self._events = events
        self._queue = queue
        self._turnstile = turnstile
        self._clock = clock

    async def _require_user(self, session: AsyncSession, user_id: uuid.UUID) -> User:
        user = await user_repo.get_user(session, user_id)
        if user is None:
            raise NotFoundError("Account not found.")
        return user

    async def _owned_batch(
        self, session: AsyncSession, user_id: uuid.UUID, batch_id: uuid.UUID
    ) -> GenerationBatch:
        batch = await generation_repo.get_batch_for_user(session, batch_id, user_id)
        if batch is None:
            raise NotFoundError("Batch not found.")
        return batch

    async def _resolve_model(
        self, session: AsyncSession, user: User, model_row_id: uuid.UUID
    ) -> tuple[AIModel, AIProvider, billing_service.Access]:
        pair = await provider_repo.get_model_with_provider(session, model_row_id)
        if pair is None or not pair[0].is_active or not pair[1].is_active:
            raise NotFoundError("Selected model is not available.")
        cfg = await provider_repo.get_settings_row(session)
        access = await billing_service.check_model_access(session, user, cfg, pair[0], pair[1])
        if not access.allowed:
            raise ForbiddenError(access.reason)
        return pair[0], pair[1], access

    async def _build_batch_detail(
        self, session: AsyncSession, batch: GenerationBatch, *, now: datetime
    ) -> BatchOut:
        items = [_item_to_out(i) for i in await generation_repo.list_items(session, batch.id)]
        counts = await generation_repo.count_regenerable_items_by_batch(session, [batch.id], now=now)
        return _build_batch_out(batch, regenerable_items=counts.get(batch.id, 0), items=items)

    async def _verify_turnstile(
        self, token: str | None, client_ip: str | None, identity: str
    ) -> None:
        async with self._sf() as session:
            cfg = await provider_repo.get_settings_row(session)
            try:
                await self._turnstile.verify(session, cfg, token, client_ip, identity=identity)
            except TurnstileError:
                await commit_with_retry(session)
                raise

    async def _eligible_items_with_source(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        items: list[GenerationItem],
        *,
        now: datetime,
    ) -> list[GenerationItem]:
        asset_ids = [i.asset_id for i in items if i.asset_id is not None]
        assets_by_id = (
            {a.id: a for a in await generation_repo.list_assets_for_user(session, asset_ids, user_id)}
            if asset_ids
            else {}
        )
        return [
            item
            for item in items
            if _has_source(
                item, assets_by_id.get(item.asset_id) if item.asset_id is not None else None, now=now
            )
        ]

    @staticmethod
    async def _complete_if_settled(
        session: AsyncSession, batch: GenerationBatch, *, now: datetime
    ) -> tuple[dict[str, int], dict[str, Any] | None]:
        counts = await generation_repo.recount_batch(session, batch.id, now=now)
        tallies = ItemTallies.from_counts(counts)
        if tallies.has_active:
            return counts, None
        batch.status = derive_batch_status(tallies, cancel_requested=batch.cancel_requested)
        batch.completed_at = batch.completed_at or now
        batch.updated_at = now
        return counts, batch_events.terminal_event(batch, counts)

    async def _publish_all(self, batch_id: uuid.UUID, payloads: list[dict[str, Any]]) -> None:
        channel = str(batch_id)
        for payload in payloads:
            await batch_events.safe_publish(self._events, channel, payload)

    # --- Contributor Write Commands ---

    async def submit(
        self,
        user_id: uuid.UUID,
        payload: BatchCreate,
        *,
        client_ip: str | None = None,
    ) -> BatchOut:
        await self._verify_turnstile(payload.cf_turnstile_response, client_ip, str(user_id))
        async with self._sf() as session:
            user = await self._require_user(session, user_id)
            cfg = await provider_repo.get_settings_row(session)
            model, _provider, access = await self._resolve_model(session, user, payload.model_row_id)

            assets: list[TemporaryPreview] = []
            if payload.input_mode == InputMode.MEDIA:
                if len(payload.asset_ids) > cfg.max_bulk_files:
                    raise DomainValidationError(
                        f"A batch can contain at most {cfg.max_bulk_files} files."
                    )
                found = {
                    a.id: a
                    for a in await generation_repo.list_assets_for_user(
                        session, payload.asset_ids, user.id
                    )
                }
                for asset_id in payload.asset_ids:
                    asset = found.get(asset_id)
                    if asset is None:
                        raise NotFoundError("One of the Temporary Previews was not found.")
                    if asset.status != PreviewStatus.UPLOADED:
                        raise ConflictError(
                            f"Temporary Preview '{asset.original_filename}' is not ready."
                        )
                    assets.append(asset)
            total = len(assets) if payload.input_mode == InputMode.MEDIA else 1

            now = self._clock()
            batch = GenerationBatch(
                user_id=user.id,
                input_mode=payload.input_mode,
                model_row_id=model.id,
                key_source=access.key_source,
                user_context=payload.user_context.strip(),
                status=BatchStatus.PENDING,
                total_items=total,
                created_at=now,
                updated_at=now,
            )
            session.add(batch)
            await session.flush()

            items: list[GenerationItem] = []
            if payload.input_mode == InputMode.MEDIA:
                for idx, asset in enumerate(assets):
                    item_ts = now + timedelta(microseconds=idx)
                    items.append(
                        GenerationItem(
                            batch_id=batch.id,
                            user_id=user.id,
                            asset_id=asset.id,
                            original_filename=asset.original_filename,
                            mime_type=asset.mime_type,
                            created_at=item_ts,
                            updated_at=item_ts,
                        )
                    )
            else:
                items.append(
                    GenerationItem(
                        batch_id=batch.id,
                        user_id=user.id,
                        original_filename="text_concept.txt",
                        text_input=payload.text_input.strip(),
                        created_at=now,
                        updated_at=now,
                    )
                )
            session.add_all(items)
            await flush_or_conflict(session, "One or more assets conflicted with this batch request.")
            for item in items:
                item.credits_reserved = await credit_repo.reserve_item(
                    session, user_id=user.id, cost=access.cost, batch_id=batch.id, item_id=item.id
                )
            detail = await self._build_batch_detail(session, batch, now=now)
            await commit_or_conflict(
                session, "Could not finalize batch submission due to a concurrent update."
            )
        await self._queue.enqueue_batch(detail.id)
        return detail

    async def cancel(self, user_id: uuid.UUID, batch_id: uuid.UUID) -> BatchOut:
        now = self._clock()
        async with self._sf() as session:
            batch = await self._owned_batch(session, user_id, batch_id)
            if not await generation_repo.request_batch_cancel_cas(
                session, batch_id, user_id=user_id, now=now
            ):
                raise ConflictError("This batch is not running.")
            for item in await generation_repo.items_by_status(session, batch.id, [ItemStatus.PENDING]):
                if await generation_repo.transition_item_cas(
                    session,
                    item.id,
                    allowed_statuses=(ItemStatus.PENDING,),
                    values={"status": ItemStatus.CANCELED},
                    now=now,
                ):
                    await credit_repo.refund_item_cas(session, item, "Batch canceled")
            _counts, terminal_payload = await self._complete_if_settled(session, batch, now=now)
            sse_payload = terminal_payload or batch_events.snapshot_event(batch)
            detail = await self._build_batch_detail(session, batch, now=now)
            await commit_with_retry(session)
        await batch_events.safe_publish(self._events, str(batch_id), sse_payload)
        return detail

    async def _requeue(
        self,
        session: AsyncSession,
        user: User,
        batch: GenerationBatch,
        items: list[GenerationItem],
        model_row_id: uuid.UUID | None,
        *,
        allowed_item_statuses: tuple[ItemStatus, ...],
        is_regenerate: bool,
        now: datetime,
    ) -> BatchOut:
        model, _provider, access = await self._resolve_model(
            session, user, model_row_id or batch.model_row_id or uuid.UUID(int=0)
        )
        claimed = await generation_repo.claim_batch_for_requeue(
            session,
            batch.id,
            user_id=user.id,
            model_row_id=model.id,
            key_source=access.key_source,
            increment_regen=is_regenerate,
            max_regenerations=MAX_REGENERATE if is_regenerate else None,
            now=now,
        )
        if not claimed:
            raise ConflictError("Could not requeue batch due to a concurrent state change.")

        for item in items:
            if (
                item.credits_reserved > 0
                and not item.credits_refunded
                and item.status != ItemStatus.COMPLETED
            ):
                await credit_repo.refund_item_cas(session, item, "Superseded by a new Batch")
            new_reserved = await credit_repo.reserve_item(
                session, user_id=user.id, cost=access.cost, batch_id=batch.id, item_id=item.id
            )
            reset_values: dict[str, object] = {
                "credits_reserved": new_reserved,
                "credits_refunded": False,
                "status": ItemStatus.PENDING,
                "error_code": "",
                "error_message": "",
                "available_fallbacks": [],
                "fallback_chain": [],
                "retry_count": item.retry_count + 1,
            }
            if is_regenerate:
                reset_values.update(
                    {
                        "title": "",
                        "keywords": "",
                        "category": "",
                        "content_type": "",
                        "commercial_concept": "",
                        "category_id": 0,
                    }
                )
            won = await generation_repo.transition_item_cas(
                session,
                item.id,
                allowed_statuses=allowed_item_statuses,
                values=reset_values,
                now=now,
            )
            if not won:
                raise ConflictError("Could not requeue batch items due to a concurrent state change.")

        await generation_repo.recount_batch(session, batch.id, now=now)
        return await self._build_batch_detail(session, batch, now=now)

    async def retry_failed(
        self,
        user_id: uuid.UUID,
        batch_id: uuid.UUID,
        *,
        model_row_id: uuid.UUID | None = None,
    ) -> BatchOut:
        now = self._clock()
        async with self._sf() as session:
            user = await self._require_user(session, user_id)
            batch = await self._owned_batch(session, user_id, batch_id)
            if batch.status in RUNNING_BATCH_STATUSES:
                raise ConflictError("This batch is still running.")
            failed = await generation_repo.items_by_status(session, batch.id, [ItemStatus.FAILED])
            eligible = await self._eligible_items_with_source(session, user.id, failed, now=now)
            if not eligible:
                raise ConflictError(
                    "No failed Items can be retried because their Temporary Previews are no longer in Transit."
                )
            detail = await self._requeue(
                session,
                user,
                batch,
                eligible,
                model_row_id,
                allowed_item_statuses=(ItemStatus.FAILED,),
                is_regenerate=False,
                now=now,
            )
            await commit_or_conflict(
                session, "Could not requeue batch items due to a concurrent state change."
            )
        await self._queue.enqueue_batch(detail.id)
        return detail

    async def regenerate(
        self,
        user_id: uuid.UUID,
        batch_id: uuid.UUID,
        *,
        model_row_id: uuid.UUID | None = None,
    ) -> BatchOut:
        now = self._clock()
        async with self._sf() as session:
            user = await self._require_user(session, user_id)
            batch = await self._owned_batch(session, user_id, batch_id)
            if batch.status in RUNNING_BATCH_STATUSES:
                raise ConflictError("This batch is still running.")
            if batch.regen_count >= MAX_REGENERATE:
                raise ConflictError(f"Regenerate limit reached ({MAX_REGENERATE}).")
            all_items = await generation_repo.list_items(session, batch.id)
            items = await self._eligible_items_with_source(session, user.id, all_items, now=now)
            if not items:
                raise ConflictError(
                    "Temporary Previews were purged or expired from Transit. Submit the Assets again to regenerate."
                )
            detail = await self._requeue(
                session,
                user,
                batch,
                items,
                model_row_id,
                allowed_item_statuses=TERMINAL_ITEM_STATUSES,
                is_regenerate=True,
                now=now,
            )
            await commit_or_conflict(
                session, "Could not requeue batch items due to a concurrent state change."
            )
        await self._queue.enqueue_batch(detail.id)
        return detail

    # --- Contributor Read & Export Projections ---

    async def detail(self, user_id: uuid.UUID, batch_id: uuid.UUID) -> BatchOut:
        async with self._sf() as session:
            batch = await self._owned_batch(session, user_id, batch_id)
            return await self._build_batch_detail(session, batch, now=self._clock())

    async def list_for_contributor(
        self,
        user_id: uuid.UUID,
        *,
        limit: int = 30,
        offset: int = 0,
    ) -> list[BatchOut]:
        async with self._sf() as session:
            rows = await generation_repo.list_batches(session, user_id, limit=limit, offset=offset)
            counts = await generation_repo.count_regenerable_items_by_batch(
                session, [b.id for b in rows], now=self._clock()
            )
            return [_build_batch_out(b, regenerable_items=counts.get(b.id, 0)) for b in rows]

    async def active_batch_id(self, user_id: uuid.UUID) -> str:
        async with self._sf() as session:
            rows = await generation_repo.list_batches(session, user_id, limit=1)
            if rows and rows[0].status in RUNNING_BATCH_STATUSES:
                return str(rows[0].id)
            return ""

    async def export_csv(
        self,
        user_id: uuid.UUID,
        batch_id: uuid.UUID,
        export_format: str = ExportFormat.ADOBE_STOCK,
    ) -> BatchCsvExport:
        async with self._sf() as session:
            batch = await self._owned_batch(session, user_id, batch_id)
            items = await generation_repo.list_items(session, batch.id)
            csv_text = csv_service.build_csv(items, export_format, batch.user_context)
            filename = f"aidoforyou_{export_format}_{str(batch.id)[:8]}.csv"
            return BatchCsvExport(filename=filename, content=csv_text)

    # --- Worker Execution & Recovery Sweeps ---

    async def _fail_item_cas(
        self,
        session: AsyncSession,
        *,
        batch_id: uuid.UUID,
        item: GenerationItem,
        allowed_statuses: tuple[str, ...],
        failure: FailItem,
        now: datetime,
        elapsed_ms: int | None = None,
        storage_key: str | None = None,
        log_message: str | None = None,
    ) -> tuple[bool, str]:
        err_msg = failure.error_message[:1000]
        values: dict[str, Any] = {
            "status": ItemStatus.FAILED,
            "error_code": failure.error_code,
            "error_message": err_msg,
        }
        if failure.fallback_chain:
            values["fallback_chain"] = list(failure.fallback_chain)
        if failure.available_fallbacks:
            values["available_fallbacks"] = list(failure.available_fallbacks)
        if elapsed_ms is not None:
            values["processing_time_ms"] = elapsed_ms
        won = await generation_repo.transition_item_cas(
            session,
            item.id,
            allowed_statuses=allowed_statuses,
            values=values,
            now=now,
        )
        if not won:
            return False, err_msg
        refund_note = failure.refund_note or f"Failed: {failure.error_code}"
        await credit_repo.refund_item_cas(session, item, refund_note)
        await log_repo.add_log(
            session,
            LogCategory.BATCH,
            (log_message or f"Item {item.id} failed: {failure.error_code}")[:1000],
            0,
            {
                "batch_id": str(batch_id),
                "fallback_chain": list(failure.fallback_chain),
                "error": err_msg[:300],
            },
        )
        if failure.error_code == "storage_error" and storage_key:
            await log_repo.add_log(
                session,
                LogCategory.STORAGE,
                f"Item {item.id} storage read failed: {err_msg}"[:1000],
                503,
                {"batch_id": str(batch_id), "item_id": str(item.id), "storage_key": storage_key},
            )
        return True, err_msg

    async def _start_batch(self, batch_id: uuid.UUID) -> list[uuid.UUID] | None:
        now = self._clock()
        async with self._sf() as session:
            batch = await generation_repo.get_batch(session, batch_id)
            if batch is None or batch.status not in RUNNING_BATCH_STATUSES or batch.cancel_requested:
                return None
            stale = now - STALE_PROCESSING
            for item in await generation_repo.items_by_status(session, batch_id, [ItemStatus.PROCESSING]):
                if item.updated_at < stale:
                    await generation_repo.transition_item_cas(
                        session,
                        item.id,
                        allowed_statuses=(ItemStatus.PROCESSING,),
                        values={"status": ItemStatus.PENDING},
                        now=now,
                    )
            batch.status = BatchStatus.PROCESSING
            batch.started_at = batch.started_at or now
            batch.updated_at = now
            pending = [
                i.id for i in await generation_repo.items_by_status(session, batch_id, [ItemStatus.PENDING])
            ]
            await commit_with_retry(session)
        await batch_events.safe_publish(
            self._events,
            str(batch_id),
            {"type": "batch", "status": BatchStatus.PROCESSING, "batch_id": str(batch_id)},
        )
        return pending

    async def _claim_item_tx(
        self, batch_id: uuid.UUID, item_id: uuid.UUID, timeout_override: float | None
    ) -> tuple[ClaimedItem | None, dict[str, Any] | None]:
        now = self._clock()
        async with self._sf() as session:
            if not await generation_repo.claim_pending_item(session, item_id, now):
                await commit_with_retry(session)
                return None, None
            item = await generation_repo.get_item(session, item_id)
            batch = await generation_repo.get_batch(session, batch_id)
            if item is None or batch is None:
                await commit_with_retry(session)
                return None, None
            if batch.cancel_requested:
                won = await generation_repo.transition_item_cas(
                    session,
                    item_id,
                    allowed_statuses=(ItemStatus.PROCESSING,),
                    values={"status": ItemStatus.CANCELED},
                    now=now,
                )
                if won:
                    await credit_repo.refund_item_cas(session, item, "Batch canceled")
                await generation_repo.recount_batch(session, batch_id, now=now)
                await commit_with_retry(session)
                ev = batch_events.item_event(
                    batch_id, item_id, ItemStatus.CANCELED, item.original_filename, ""
                )
                return None, ev
            asset = await generation_repo.get_asset(session, item.asset_id) if item.asset_id is not None else None
            cfg = await provider_repo.get_settings_row(session)
            timeout_s = (
                timeout_override
                if timeout_override is not None
                else max(float(cfg.api_timeout_seconds) * 2.5, DEFAULT_ITEM_TIMEOUT_FLOOR)
            )
            claimed = ClaimedItem(
                batch_id=batch_id,
                item_id=item_id,
                user_id=item.user_id,
                model_id=batch.model_row_id,
                asset_id=item.asset_id,
                storage_key=asset.storage_key if asset else None,
                mime_type=asset.mime_type if asset else "",
                text_input=item.text_input,
                user_context=batch.user_context,
                filename=item.original_filename,
                timeout_seconds=timeout_s,
            )
            await commit_with_retry(session)
            return claimed, None

    async def _settle_complete(
        self,
        session: AsyncSession,
        item: GenerationItem,
        s: CompleteItem,
        asset_id: uuid.UUID | None,
        *,
        now: datetime,
    ) -> bool:
        meta, audit = s.metadata, s.metadata.pre_generation_audit
        won = await generation_repo.transition_item_cas(
            session,
            item.id,
            allowed_statuses=(ItemStatus.PROCESSING,),
            require_unrefunded=True,
            now=now,
            values={
                "status": ItemStatus.COMPLETED,
                "content_type": meta.content_type,
                "category": meta.category,
                "category_id": meta.category_id,
                "title": meta.title,
                "keywords": meta.keywords,
                "audit": audit.model_dump(),
                "active_modules": audit.detected_modules,
                "commercial_concept": audit.commercial_concept,
                "model_row_id": s.model_id,
                "model_label_used": s.model_label,
                "provider_name_used": s.provider_name,
                "fallback_chain": list(s.fallback_chain),
                "processing_time_ms": s.elapsed_ms,
                "completed_at": now,
            },
        )
        if not won:
            return False
        if asset_id is not None and (asset := await generation_repo.get_asset(session, asset_id)) is not None:
            await self._previews.purge(session, asset)
        return True

    async def _settle_item(
        self, data: ClaimedItem, settlement: ItemSettlement, *, started_at: datetime
    ) -> None:
        now = self._clock()
        status, err_msg, counts = ItemStatus.FAILED, "", {}
        async with self._sf() as session:
            item = await generation_repo.get_item(session, data.item_id)
            if item is None or item.credits_refunded or item.status != ItemStatus.PROCESSING:
                return
            match settlement:
                case CompleteItem():
                    if not await self._settle_complete(
                        session, item, settlement, data.asset_id, now=now
                    ):
                        return
                    status = ItemStatus.COMPLETED
                case FailItem():
                    elapsed_ms = int(max(0.0, (now - started_at).total_seconds() * 1000))
                    won, err_msg = await self._fail_item_cas(
                        session,
                        batch_id=data.batch_id,
                        item=item,
                        allowed_statuses=(ItemStatus.PROCESSING,),
                        failure=settlement,
                        now=now,
                        elapsed_ms=elapsed_ms,
                        storage_key=data.storage_key,
                    )
                    if not won:
                        return
                case _ as unreachable:
                    assert_never(unreachable)
            counts = await generation_repo.recount_batch(session, data.batch_id, now=now)
            await commit_with_retry(session)
        await self._publish_all(
            data.batch_id,
            [
                batch_events.item_event(data.batch_id, data.item_id, status, data.filename, err_msg),
                batch_events.progress_event(data.batch_id, counts),
            ],
        )

    async def _process_single_item(
        self,
        batch_id: uuid.UUID,
        item_id: uuid.UUID,
        execute_item: ItemExecutor,
        *,
        timeout_override: float | None,
    ) -> None:
        started = self._clock()
        claimed, cancel_ev = await self._claim_item_tx(batch_id, item_id, timeout_override)
        if cancel_ev is not None:
            await batch_events.safe_publish(self._events, str(batch_id), cancel_ev)
        if claimed is None:
            return
        await batch_events.safe_publish(
            self._events,
            str(batch_id),
            batch_events.item_event(batch_id, item_id, ItemStatus.PROCESSING, claimed.filename, ""),
        )
        try:
            async with asyncio.timeout(claimed.timeout_seconds):
                settlement = await execute_item(claimed)
        except TimeoutError:
            log.warning("item_timeout", item_id=str(item_id))
            settlement = FailItem("timeout", "Generation timed out waiting for the AI provider.")
        except Exception as exc:
            log.error("item_failed", item_id=str(item_id), error=type(exc).__name__)
            settlement = FailItem(
                "internal_error",
                f"Unexpected processing error ({type(exc).__name__}).",
            )
        await self._settle_item(claimed, settlement, started_at=started)

    async def _finalize_batch(self, batch_id: uuid.UUID) -> None:
        now = self._clock()
        outbound: list[dict[str, Any]] = []
        async with self._sf() as session:
            batch = await generation_repo.get_batch(session, batch_id)
            if batch is None or batch.status not in RUNNING_BATCH_STATUSES:
                return
            stranded = await generation_repo.items_by_status(
                session, batch_id, [ItemStatus.PENDING, ItemStatus.PROCESSING]
            )
            for item in stranded:
                code = item.error_code or "interrupted"
                msg = (
                    item.error_message
                    or "Processing stopped unexpectedly. Reserved credits were refunded."
                )
                won, err_msg = await self._fail_item_cas(
                    session,
                    batch_id=batch_id,
                    item=item,
                    allowed_statuses=(ItemStatus.PENDING, ItemStatus.PROCESSING),
                    failure=FailItem(code, msg, refund_note=f"Recovered: {code}"),
                    now=now,
                    log_message=f"Item {item.id} stranded after Batch processing and marked failed",
                )
                if won:
                    outbound.append(
                        batch_events.item_event(
                            batch_id, item.id, ItemStatus.FAILED, item.original_filename, err_msg
                        )
                    )
            counts, terminal_payload = await self._complete_if_settled(session, batch, now=now)
            await commit_with_retry(session)
            if terminal_payload is not None:
                outbound.append(terminal_payload)
            elif outbound:
                outbound.append(batch_events.progress_event(batch_id, counts))
        await self._publish_all(batch_id, outbound)

    async def run_batch(
        self,
        batch_id: uuid.UUID,
        execute_item: ItemExecutor,
        *,
        concurrency: int = 4,
        item_timeout_seconds: float | None = None,
    ) -> None:
        pending = await self._start_batch(batch_id)
        if pending is None:
            return
        try:
            sem = asyncio.Semaphore(concurrency)

            async def _run(item_id: uuid.UUID) -> None:
                async with sem:
                    await self._process_single_item(
                        batch_id, item_id, execute_item, timeout_override=item_timeout_seconds
                    )

            results = await asyncio.gather(*(_run(i) for i in pending), return_exceptions=True)
            for item_id, res in zip(pending, results, strict=False):
                if isinstance(res, BaseException):
                    log.error(
                        "batch_item_unhandled",
                        batch_id=str(batch_id),
                        item_id=str(item_id),
                        error=f"{type(res).__name__}: {res}",
                    )
        except Exception as exc:
            log.exception(
                "batch_processing_error", batch_id=str(batch_id), error=f"{type(exc).__name__}: {exc}"
            )
        finally:
            await self._finalize_batch(batch_id)

    async def _recover_batch(
        self,
        session: AsyncSession,
        batch: GenerationBatch,
        cutoff: datetime,
        fail_all_inflight: bool,
        now: datetime,
    ) -> tuple[int, list[dict[str, Any]]]:
        active = await generation_repo.items_by_status(
            session, batch.id, [ItemStatus.PENDING, ItemStatus.PROCESSING]
        )
        recovered = 0
        events_out: list[dict[str, Any]] = []
        for item in active:
            ref_time = batch.started_at or batch.updated_at if item.status == ItemStatus.PENDING else item.updated_at
            if not fail_all_inflight and ref_time >= cutoff:
                continue
            won, err_msg = await self._fail_item_cas(
                session,
                batch_id=batch.id,
                item=item,
                allowed_statuses=(ItemStatus.PENDING, ItemStatus.PROCESSING),
                failure=FailItem(
                    item.error_code or "interrupted",
                    item.error_message
                    or "Processing was interrupted or timed out. Reserved credits were refunded; please retry.",
                    refund_note="Recovered Interrupted Item",
                ),
                now=now,
                log_message=f"Item {item.id} interrupted and recovered",
            )
            if won:
                recovered += 1
                events_out.append(
                    batch_events.item_event(
                        batch.id, item.id, ItemStatus.FAILED, item.original_filename, err_msg
                    )
                )
        batch_ref = batch.started_at or batch.updated_at
        if not (recovered or fail_all_inflight or (not active and batch_ref < cutoff)):
            return recovered, events_out
        counts, terminal_payload = await self._complete_if_settled(session, batch, now=now)
        if terminal_payload is not None:
            events_out.append(terminal_payload)
        elif recovered:
            events_out.append(batch_events.progress_event(batch.id, counts))
        return recovered, events_out

    async def recover_stale(
        self,
        *,
        stale_after: timedelta = STALE_PROCESSING,
        fail_all_inflight: bool = False,
    ) -> int:
        """Transition stranded pending/processing items to `failed` and refund credits."""
        now = self._clock()
        cutoff = now - stale_after
        recovered_items = 0
        finalized_batches = 0
        outbound_by_batch: list[tuple[uuid.UUID, list[dict[str, Any]]]] = []
        async with self._sf() as session:
            for batch in await generation_repo.list_inflight_batches(session):
                recovered, events_out = await self._recover_batch(
                    session, batch, cutoff, fail_all_inflight, now
                )
                recovered_items += recovered
                if any(ev.get("type") == "batch" for ev in events_out):
                    finalized_batches += 1
                if events_out:
                    outbound_by_batch.append((batch.id, events_out))
            if recovered_items or finalized_batches:
                await commit_with_retry(session)
        for batch_id, payloads in outbound_by_batch:
            await self._publish_all(batch_id, payloads)
        if recovered_items:
            log.warning(
                "stale_items_recovered", count=recovered_items, batches=finalized_batches
            )
        return recovered_items
