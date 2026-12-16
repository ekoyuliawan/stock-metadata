"""Create / cancel / retry / regenerate generation batches."""

import uuid
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import MAX_REGENERATE
from app.core.exceptions import ConflictError, DomainValidationError, ForbiddenError, NotFoundError
from app.db.base import utcnow
from app.db.session import commit_or_conflict, flush_or_conflict
from app.domain.batch_lifecycle import compute_can_regenerate, is_proxy_available
from app.models import AIModel, AIProvider, EphemeralAsset, GenerationBatch, GenerationItem, User
from app.models.enums import RUNNING_BATCH_STATUSES, AssetStatus, BatchStatus, InputMode, ItemStatus
from app.repositories import credit_repo, generation_repo, provider_repo
from app.schemas.generation import BatchCreate, BatchOut, ItemOut
from app.services import batch_events, billing_service, csv_service
from app.services.batch_state import BatchStateMachine
from app.services.events import EventBus
from app.services.turnstile_service import TurnstileService
from app.worker.queue import TaskQueue

RUNNING = RUNNING_BATCH_STATUSES


async def _resolve_model(
    session: AsyncSession, user: User, model_row_id: uuid.UUID
) -> tuple[AIModel, AIProvider, billing_service.Access]:
    pair = await provider_repo.get_model_with_provider(session, model_row_id)
    if pair is None or not pair[0].is_active or not pair[1].is_active:
        raise NotFoundError("Selected model is not available.")
    cfg = await provider_repo.get_settings_row(session)
    access = await billing_service.check_model_access(session, user, cfg, pair[0], pair[1])
    if not access.allowed:
        raise ForbiddenError(access.reason)
    return pair[0], pair[1], access


async def create_batch(
    session: AsyncSession,
    queue: TaskQueue,
    turnstile: TurnstileService,
    user: User,
    payload: BatchCreate,
    ip: str | None,
) -> GenerationBatch:
    cfg = await provider_repo.get_settings_row(session)
    await turnstile.verify(session, cfg, payload.cf_turnstile_response, ip, identity=str(user.id))
    model, _provider, access = await _resolve_model(session, user, payload.model_row_id)

    assets = []
    if payload.input_mode == InputMode.MEDIA:
        if len(payload.asset_ids) > cfg.max_bulk_files:
            raise DomainValidationError(f"A batch can contain at most {cfg.max_bulk_files} files.")
        found = {a.id: a for a in await generation_repo.list_assets_for_user(session, payload.asset_ids, user.id)}
        for asset_id in payload.asset_ids:
            asset = found.get(asset_id)
            if asset is None:
                raise NotFoundError("One of the uploaded files was not found.")
            if asset.status != AssetStatus.UPLOADED:
                raise ConflictError(f"File '{asset.original_filename}' has not finished uploading.")
            assets.append(asset)
    total = len(assets) if payload.input_mode == InputMode.MEDIA else 1

    batch = GenerationBatch(
        user_id=user.id,
        input_mode=payload.input_mode,
        model_row_id=model.id,
        key_source=access.key_source,
        user_context=payload.user_context.strip(),
        status=BatchStatus.PENDING,
        total_items=total,
    )
    session.add(batch)
    await session.flush()
    items: list[GenerationItem] = []
    if payload.input_mode == InputMode.MEDIA:
        base_ts = utcnow()
        for idx, asset in enumerate(assets):
            items.append(
                GenerationItem(
                    batch_id=batch.id,
                    user_id=user.id,
                    asset_id=asset.id,
                    original_filename=asset.original_filename,
                    mime_type=asset.mime_type,
                    created_at=base_ts + timedelta(microseconds=idx),
                )
            )
    else:
        items.append(
            GenerationItem(
                batch_id=batch.id,
                user_id=user.id,
                original_filename="text_concept.txt",
                text_input=payload.text_input.strip(),
            )
        )
    session.add_all(items)
    await flush_or_conflict(session, "One or more assets conflicted with this batch request.")
    for item in items:
        item.credits_reserved = await credit_repo.reserve_item(
            session, user_id=user.id, cost=access.cost, batch_id=batch.id, item_id=item.id
        )
    await commit_or_conflict(session, "Could not finalize batch submission due to a concurrent update.")
    await queue.enqueue_batch(batch.id)
    return batch


async def _owned_batch(session: AsyncSession, user: User, batch_id: uuid.UUID) -> GenerationBatch:
    batch = await generation_repo.get_batch_for_user(session, batch_id, user.id)
    if batch is None:
        raise NotFoundError("Batch not found.")
    return batch


async def cancel_batch(
    session: AsyncSession, events: EventBus, user: User, batch_id: uuid.UUID
) -> BatchOut:
    batch = await _owned_batch(session, user, batch_id)
    if batch.status not in RUNNING:
        raise ConflictError("This batch is not running.")
    sse_payload = await BatchStateMachine.cancel_pending_items(session, batch)
    await session.commit()
    detail = await batch_detail(session, user, batch_id)
    await batch_events.safe_publish(events, str(batch_id), sse_payload)
    return detail


async def _requeue(
    session: AsyncSession,
    queue: TaskQueue,
    user: User,
    batch: GenerationBatch,
    items: list[GenerationItem],
    model_row_id: uuid.UUID | None,
) -> None:
    model, _provider, access = await _resolve_model(
        session, user, model_row_id or batch.model_row_id or uuid.UUID(int=0)
    )
    batch.model_row_id, batch.key_source = model.id, access.key_source
    for item in items:
        if item.credits_reserved > 0 and not item.credits_refunded:
            await credit_repo.refund_item_cas(session, item, "Superseded by a new run")
        item.credits_reserved = await credit_repo.reserve_item(
            session, user_id=user.id, cost=access.cost, batch_id=batch.id, item_id=item.id
        )
        item.credits_refunded = False
        item.status, item.error_code, item.error_message = ItemStatus.PENDING, "", ""
        item.available_fallbacks, item.fallback_chain = [], []
        item.retry_count += 1
    batch.status, batch.cancel_requested, batch.completed_at = BatchStatus.PENDING, False, None
    await generation_repo.recount_batch(session, batch.id)
    await commit_or_conflict(session, "Could not requeue batch items due to a concurrent state change.")
    await queue.enqueue_batch(batch.id)


def _has_source(item: GenerationItem, asset: EphemeralAsset | None, *, now: datetime) -> bool:
    if item.asset_id is None:
        return bool(item.text_input)
    return asset is not None and is_proxy_available(asset.status, asset.expires_at, now=now)


async def _eligible_items_with_source(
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
        if _has_source(item, assets_by_id.get(item.asset_id) if item.asset_id is not None else None, now=now)
    ]


async def retry_failed(
    session: AsyncSession, queue: TaskQueue, user: User, batch_id: uuid.UUID, model_row_id: uuid.UUID | None
) -> GenerationBatch:
    batch = await _owned_batch(session, user, batch_id)
    if batch.status in RUNNING:
        raise ConflictError("This batch is still running.")
    failed = await generation_repo.items_by_status(session, batch.id, [ItemStatus.FAILED])
    eligible = await _eligible_items_with_source(session, user.id, failed, now=utcnow())
    if not eligible:
        raise ConflictError("No failed items can be retried (source files are deleted after processing; upload again).")
    await _requeue(session, queue, user, batch, eligible, model_row_id)
    await session.refresh(batch)
    return batch


async def regenerate_batch(
    session: AsyncSession, queue: TaskQueue, user: User, batch_id: uuid.UUID, model_row_id: uuid.UUID | None
) -> GenerationBatch:
    batch = await _owned_batch(session, user, batch_id)
    if batch.status in RUNNING:
        raise ConflictError("This batch is still running.")
    if batch.regen_count >= MAX_REGENERATE:
        raise ConflictError(f"Regenerate limit reached ({MAX_REGENERATE}).")
    all_items = await generation_repo.list_items(session, batch.id)
    items = await _eligible_items_with_source(session, user.id, all_items, now=utcnow())
    if not items:
        raise ConflictError("Source files were deleted after processing for privacy. Upload them again to regenerate.")
    batch.regen_count += 1
    for item in items:
        item.title = item.keywords = item.category = item.content_type = item.commercial_concept = ""
        item.category_id = 0
    await _requeue(session, queue, user, batch, items, model_row_id)
    await session.refresh(batch)
    return batch


def item_to_out(item: GenerationItem) -> ItemOut:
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


async def batch_detail(session: AsyncSession, user: User, batch_id: uuid.UUID) -> BatchOut:
    batch = await _owned_batch(session, user, batch_id)
    items = [item_to_out(i) for i in await generation_repo.list_items(session, batch.id)]
    counts = await generation_repo.count_regenerable_items_by_batch(session, [batch.id], now=utcnow())
    return _build_batch_out(batch, regenerable_items=counts.get(batch.id, 0), items=items)


async def list_batches_out(
    session: AsyncSession, user_id: uuid.UUID, limit: int = 30, offset: int = 0
) -> list[BatchOut]:
    rows = await generation_repo.list_batches(session, user_id, limit=limit, offset=offset)
    counts = await generation_repo.count_regenerable_items_by_batch(
        session, [b.id for b in rows], now=utcnow()
    )
    return [_build_batch_out(b, regenerable_items=counts.get(b.id, 0)) for b in rows]


async def active_batch_id_for_user(session: AsyncSession, user_id: uuid.UUID) -> str:
    rows = await generation_repo.list_batches(session, user_id, limit=1)
    if rows and rows[0].status in RUNNING:
        return str(rows[0].id)
    return ""


async def export_batch_csv(
    session: AsyncSession, user: User, batch_id: uuid.UUID, fmt: str
) -> tuple[str, str]:
    batch = await _owned_batch(session, user, batch_id)
    items = await generation_repo.list_items(session, batch.id)
    csv_text = csv_service.build_csv(items, fmt, batch.user_context)
    filename = f"aidoforyou_{fmt}_{str(batch.id)[:8]}.csv"
    return filename, csv_text
