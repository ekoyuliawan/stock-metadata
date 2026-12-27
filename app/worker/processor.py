"""Background batch runner (ModelDispatcher invocation; delegates lifecycle and preview reads)."""

import uuid
from typing import assert_never

from app.domain import item_failure
from app.domain.batch_lifecycle import ClaimedItem, CompleteItem, FailItem, ItemSettlement
from app.domain.item_failure import ItemFailureCode
from app.domain.model_dispatcher import AssetInput, GenerationFailure, GenerationSuccess
from app.services.batch_lifecycle import BatchLifecycle
from app.services.model_dispatcher import ModelDispatcher
from app.services.rpm_pacer import SlotWaits
from app.services.temporary_previews import LoadedPreview, PreviewLoadFailure, TemporaryPreviews


class BatchProcessor:
    def __init__(
        self,
        batches: BatchLifecycle,
        previews: TemporaryPreviews,
        model_dispatcher: ModelDispatcher,
        concurrency: int = 4,
        item_timeout_seconds: float | None = None,
    ) -> None:
        self._batches = batches
        self._previews = previews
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
        if item.asset_id is None and item.text_input:
            return [], None
        match await self._previews.load(item.storage_key):
            case PreviewLoadFailure() as failure:
                return [], FailItem(failure.error_code, failure.message, log_detail=failure.log_detail)
            case LoadedPreview() as preview:
                return [(preview.mime_type, preview.content)], None
            case _ as unreachable:
                assert_never(unreachable)

    async def _execute_item(self, item: ClaimedItem, waits: SlotWaits) -> ItemSettlement:
        images, load_fail = await self._load_images(item)
        if load_fail is not None:
            return load_fail
        if item.model_id is None:
            return FailItem(ItemFailureCode.MODEL_MISSING, item_failure.MODEL_MISSING)
        res = await self._model_dispatcher.generate(
            user_id=item.user_id,
            primary_model_id=item.model_id,
            asset=AssetInput(
                images=images,
                text_input=item.text_input,
                user_context=item.user_context,
                original_filename=item.filename,
            ),
            waits=waits,
        )
        match res:
            case GenerationFailure():
                return FailItem(
                    res.error_code,
                    res.message,
                    tuple(res.fallback_chain),
                    tuple(res.available_fallbacks),
                    log_detail=res.log_detail,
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
