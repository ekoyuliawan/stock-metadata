"""Background batch runner (media loading & ModelDispatcher invocation; delegates lifecycle)."""

import uuid
from typing import assert_never

from app.core.exceptions import DomainValidationError, StorageError
from app.domain.batch_lifecycle import ClaimedItem, CompleteItem, FailItem, ItemSettlement
from app.domain.model_dispatcher import AssetInput, GenerationFailure, GenerationSuccess
from app.domain.temporary_preview import HEADER_BYTES, MAX_INLINE_MEDIA_BYTES, validate_preview_magic_bytes
from app.services.batch_lifecycle import BatchLifecycle
from app.services.model_dispatcher import ModelDispatcher
from app.services.transit_storage import TransitStorage


class BatchProcessor:
    def __init__(
        self,
        batches: BatchLifecycle,
        storage: TransitStorage,
        model_dispatcher: ModelDispatcher,
        concurrency: int = 4,
        item_timeout_seconds: float | None = None,
    ) -> None:
        self._batches = batches
        self._storage = storage
        self._model_dispatcher = model_dispatcher
        self._concurrency = concurrency
        self._item_timeout_seconds = item_timeout_seconds

    async def process_batch(self, batch_id: uuid.UUID) -> None:
        await self._batches.run_batch(
            batch_id,
            self._execute_item,
            concurrency=self._concurrency,
            item_timeout_seconds=self._item_timeout_seconds,
        )

    async def _load_images(self, item: ClaimedItem) -> tuple[list[tuple[str, bytes]], FailItem | None]:
        if item.asset_id is None:
            return [], None
        if not item.storage_key:
            return [], FailItem("asset_expired", "The uploaded file expired. Please upload it again.")
        try:
            raw = await self._storage.get(item.storage_key)
        except StorageError as exc:
            return [], FailItem("storage_error", exc.message)
        if raw is None:
            return [], FailItem("asset_expired", "The uploaded file expired. Please upload it again.")
        if len(raw) > MAX_INLINE_MEDIA_BYTES:
            return [], FailItem(
                "unsupported_media",
                "Uploaded optimized asset exceeds the 10 MB inline AI payload limit. Compress or retry.",
            )
        try:
            verified_mime = validate_preview_magic_bytes(raw[:HEADER_BYTES])
        except DomainValidationError:
            return [], FailItem(
                "unsupported_media",
                "Transit file is not a valid JPEG, PNG, or WEBP optimized asset.",
            )
        return [(verified_mime, raw)], None

    async def _execute_item(self, item: ClaimedItem) -> ItemSettlement:
        images, load_fail = await self._load_images(item)
        if load_fail is not None:
            return load_fail
        if item.model_id is None:
            return FailItem("model_missing", "The selected model was removed.")
        res = await self._model_dispatcher.generate(
            user_id=item.user_id,
            primary_model_id=item.model_id,
            asset=AssetInput(
                images=images,
                text_input=item.text_input,
                user_context=item.user_context,
                original_filename=item.filename,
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
