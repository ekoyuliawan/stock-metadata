"""Background batch runner (concurrency, media loading & timeouts; delegates state transitions)."""

import asyncio
import uuid
from datetime import timedelta
from typing import assert_never

from app.core.exceptions import DomainValidationError, StorageError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.domain.batch_lifecycle import CompleteItem, FailItem, ItemSettlement
from app.domain.media_proxy import HEADER_BYTES, MAX_INLINE_MEDIA_BYTES, validate_proxy_magic_bytes
from app.domain.model_dispatcher import AssetInput, GenerationFailure, GenerationSuccess
from app.services.batch_state import STALE_PROCESSING, BatchStateMachine, ClaimedItemData, SessionFactory
from app.services.events import EventBus
from app.services.model_dispatcher import ModelDispatcher
from app.services.storage_service import AssetService
from app.services.transit_storage import TransitStorage

log = get_logger("processor")


class BatchProcessor:
    def __init__(
        self,
        session_factory: SessionFactory,
        storage: TransitStorage,
        model_dispatcher: ModelDispatcher,
        events: EventBus,
        concurrency: int = 4,
        item_timeout_seconds: float | None = None,
    ) -> None:
        self._storage = storage
        self._model_dispatcher = model_dispatcher
        self._state = BatchStateMachine(session_factory, AssetService(storage), events)
        self._concurrency = concurrency
        self._item_timeout_seconds = item_timeout_seconds

    @property
    def state(self) -> BatchStateMachine:
        return self._state

    async def process_batch(self, batch_id: uuid.UUID) -> None:
        try:
            pending = await self._state.start_batch(batch_id)
            if pending is None:
                return
            sem = asyncio.Semaphore(self._concurrency)

            async def _run(item_id: uuid.UUID) -> None:
                async with sem:
                    await self._process_item(batch_id, item_id)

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
            log.exception("batch_processing_error", batch_id=str(batch_id), error=f"{type(exc).__name__}: {exc}")
        finally:
            await self._state.finalize_batch(batch_id, fail_stranded=True)

    async def _load_images(self, data: ClaimedItemData) -> tuple[list[tuple[str, bytes]], FailItem | None]:
        if data.asset_id is None:
            return [], None
        if not data.storage_key:
            return [], FailItem("asset_expired", "The uploaded file expired. Please upload it again.")
        try:
            raw = await self._storage.get(data.storage_key)
        except StorageError as exc:
            await self._state.log_storage_error(data.batch_id, data.item_id, data.storage_key, exc.message)
            return [], FailItem("storage_error", exc.message)
        if raw is None:
            return [], FailItem("asset_expired", "The uploaded file expired. Please upload it again.")
        if len(raw) > MAX_INLINE_MEDIA_BYTES:
            return [], FailItem(
                "unsupported_media",
                "Uploaded optimized asset exceeds the 10 MB inline AI payload limit. Compress or retry.",
            )
        try:
            verified_mime = validate_proxy_magic_bytes(raw[:HEADER_BYTES])
        except DomainValidationError:
            return [], FailItem(
                "unsupported_media",
                "Transit file is not a valid JPEG, PNG, or WEBP optimized asset.",
            )
        return [(verified_mime, raw)], None

    async def _execute_item(self, data: ClaimedItemData) -> ItemSettlement:
        try:
            images, load_fail = await self._load_images(data)
            if load_fail is not None:
                return load_fail
            if data.model_id is None:
                return FailItem("model_missing", "The selected model was removed.")
            async with asyncio.timeout(data.timeout_seconds):
                res = await self._model_dispatcher.generate(
                    user_id=data.user_id,
                    primary_model_id=data.model_id,
                    asset=AssetInput(
                        images=images,
                        text_input=data.text_input,
                        user_context=data.user_context,
                        original_filename=data.filename,
                    ),
                )
            match res:
                case GenerationFailure():
                    return FailItem(
                        res.error_code,
                        res.message,
                        tuple(res.fallback_chain),
                        tuple(res.available_fallbacks),
                    )
                case GenerationSuccess():
                    return CompleteItem(
                        metadata=res.metadata,
                        model_id=res.model.id,
                        model_label=res.model.label,
                        provider_name=res.provider.name,
                        fallback_chain=tuple(res.fallback_chain),
                        elapsed_ms=res.elapsed_ms,
                    )
                case _ as unreachable:
                    assert_never(unreachable)
        except TimeoutError:
            log.warning("item_timeout", item_id=str(data.item_id))
            return FailItem("timeout", "Generation timed out waiting for the AI provider.")
        except Exception as exc:
            log.error("item_failed", item_id=str(data.item_id), error=type(exc).__name__)
            return FailItem("internal_error", f"{type(exc).__name__}: {exc}"[:500])

    async def _process_item(self, batch_id: uuid.UUID, item_id: uuid.UUID) -> None:
        started = utcnow()
        async with self._state.claim_item(batch_id, item_id, timeout_override=self._item_timeout_seconds) as ticket:
            if ticket is None:
                return
            settlement = await self._execute_item(ticket.data)
            await ticket.settle(settlement, started_at=started)

    async def recover_stale_batches(
        self, *, stale_after: timedelta = STALE_PROCESSING, fail_all_inflight: bool = False
    ) -> int:
        """Transition stranded pending/processing jobs to `failed` and refund credits."""
        return await self._state.recover_stale(stale_after=stale_after, fail_all_inflight=fail_all_inflight)
