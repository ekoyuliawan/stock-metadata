"""Temporary Preview lifecycle: store, claim, read, Purge, and Expiry over local Transit."""

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictError,
    DomainValidationError,
    NotFoundError,
    RateLimitError,
    StorageError,
)
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.session import commit_with_retry
from app.domain import item_failure
from app.domain.item_failure import ItemFailureCode
from app.domain.temporary_preview import (
    HEADER_BYTES,
    MAX_INLINE_MEDIA_BYTES,
    PREVIEW_TTL,
    clamp_preview_limit_mb,
    clean_original_filename,
    exceeds_preview_quota,
    validate_preview_magic_bytes,
)
from app.models import TemporaryPreview, User
from app.models.enums import PreviewStatus
from app.repositories import generation_repo, provider_repo, user_repo
from app.services.transit_storage import TransitStorage

log = get_logger("previews")


@dataclass(frozen=True, slots=True)
class LoadedPreview:
    mime_type: str
    content: bytes


@dataclass(frozen=True, slots=True)
class PreviewLoadFailure:
    error_code: ItemFailureCode
    message: str
    log_detail: str = ""  # for the Admin only


_EXPIRED = PreviewLoadFailure(ItemFailureCode.ASSET_EXPIRED, item_failure.ASSET_EXPIRED)


class TemporaryPreviews:
    """Owns every Temporary Preview from upload until it leaves Transit.

    Methods that end a preview's life commit the caller's session first and delete
    the file afterwards, so a failed commit never leaves a row without its file.
    """

    def __init__(self, storage: TransitStorage, *, clock: Callable[[], datetime] = utcnow) -> None:
        self._storage = storage
        self._clock = clock

    async def max_preview_mb(self, session: AsyncSession) -> int:
        cfg = await provider_repo.get_settings_row(session)
        return clamp_preview_limit_mb(cfg.max_upload_mb)

    async def store(
        self, session: AsyncSession, user: User, *, filename: str, data: bytes
    ) -> TemporaryPreview:
        max_mb = await self.max_preview_mb(session)
        if not data:
            raise DomainValidationError("The temporary preview is empty.")
        if len(data) > max_mb * 1024 * 1024:
            raise DomainValidationError(f"The temporary preview exceeds the {max_mb} MB limit.")
        mime_type = validate_preview_magic_bytes(data[:HEADER_BYTES])
        stored_name = clean_original_filename(filename)
        await self._reserve_quota(session, user.id, len(data))
        preview_id = uuid.uuid7()
        key = f"u/{user.id}/{preview_id}"
        await self._storage.put(key, data, mime_type)
        preview = TemporaryPreview(
            id=preview_id,
            user_id=user.id,
            original_filename=stored_name,
            mime_type=mime_type,
            size_bytes=len(data),
            storage_key=key,
            status=PreviewStatus.UPLOADED,
            expires_at=self._clock() + PREVIEW_TTL,
        )
        try:
            session.add(preview)
            await session.flush()
        except Exception:
            await self._delete_file(key)
            raise
        return preview

    async def _reserve_quota(self, session: AsyncSession, user_id: uuid.UUID, new_bytes: int) -> None:
        """Refuse an upload past the account's limit; the lock keeps simultaneous uploads in line."""
        cfg = await provider_repo.get_settings_row(session)
        await user_repo.lock_user(session, user_id)
        count, size = await generation_repo.active_preview_usage(session, user_id, now=self._clock())
        if exceeds_preview_quota(
            active_count=count, active_bytes=size, new_bytes=new_bytes, max_bulk_files=cfg.max_bulk_files
        ):
            raise RateLimitError(
                "You have too many temporary previews in use. "
                "Wait for your running Batch to finish, or try again in up to 30 minutes."
            )

    async def lock_available(
        self, session: AsyncSession, user_id: uuid.UUID, preview_ids: Sequence[uuid.UUID], *, now: datetime
    ) -> dict[uuid.UUID, TemporaryPreview]:
        """Return the Contributor's still-usable previews by id, safe from deletion until commit."""
        ids = list(await generation_repo.lock_available_previews(session, list(preview_ids), user_id, now=now))
        return {p.id: p for p in await generation_repo.list_previews_for_user(session, ids, user_id)}

    async def validate_for_batch(
        self, session: AsyncSession, user_id: uuid.UUID, preview_ids: Sequence[uuid.UUID], *, now: datetime
    ) -> list[TemporaryPreview]:
        """Return the previews in submitted order, or reject the whole Batch.

        Each preview must be the Contributor's own, unexpired, and not yet used by any Item.
        The unique index on Items settles two submits that pass this check at the same time.
        """
        ids = list(preview_ids)
        available = await self.lock_available(session, user_id, ids, now=now)
        found = {p.id: p for p in await generation_repo.list_previews_for_user(session, ids, user_id)}
        used = await generation_repo.preview_ids_used_by_items(session, ids)
        claimed: dict[uuid.UUID, TemporaryPreview] = {}
        for preview_id in ids:
            preview = found.get(preview_id)
            if preview is None:
                raise NotFoundError("One of the temporary previews was not found.")
            name = preview.original_filename
            if preview_id in claimed:
                raise DomainValidationError(f"The temporary preview for '{name}' is listed more than once.")
            if preview_id in used:
                raise ConflictError(
                    f"The temporary preview for '{name}' was already used. Please add the file again."
                )
            if preview_id not in available:
                raise ConflictError(f"The temporary preview for '{name}' expired. Please add the file again.")
            claimed[preview_id] = preview
        return list(claimed.values())

    async def load(self, storage_key: str | None) -> LoadedPreview | PreviewLoadFailure:
        """Read and re-verify a preview's bytes for AI inspection."""
        if not storage_key:
            return _EXPIRED
        try:
            raw = await self._storage.get(storage_key)
        except StorageError as exc:
            return PreviewLoadFailure(
                ItemFailureCode.STORAGE_ERROR, item_failure.STORAGE_ERROR, log_detail=exc.message
            )
        if raw is None:
            return _EXPIRED
        if len(raw) > MAX_INLINE_MEDIA_BYTES:
            return PreviewLoadFailure(ItemFailureCode.UNSUPPORTED_MEDIA, item_failure.PREVIEW_TOO_LARGE)
        try:
            return LoadedPreview(validate_preview_magic_bytes(raw[:HEADER_BYTES]), raw)
        except DomainValidationError:
            return PreviewLoadFailure(ItemFailureCode.UNSUPPORTED_MEDIA, item_failure.PREVIEW_NOT_AN_IMAGE)

    async def delete_owned(self, session: AsyncSession, user: User, preview_id: uuid.UUID) -> None:
        # Hold the row first, so a concurrent submit or Retry is either visible below or sees the delete.
        await self.lock_available(session, user.id, [preview_id], now=self._clock())
        preview = await generation_repo.get_preview_for_user(session, preview_id, user.id)
        if preview is None:
            raise NotFoundError("Temporary preview not found.")
        if await generation_repo.preview_has_active_item(session, preview_id):
            raise ConflictError("This temporary preview is still being processed. Cancel the batch first.")
        await self._retire_and_commit(session, [preview], PreviewStatus.DELETED)

    async def purge_and_commit(
        self, session: AsyncSession, user_id: uuid.UUID, preview_id: uuid.UUID
    ) -> None:
        """Commit the caller's transaction with the preview Purged, then delete its file."""
        preview = await generation_repo.get_preview_for_user(session, preview_id, user_id)
        await self._retire_and_commit(session, [preview] if preview else [], PreviewStatus.DELETED)

    async def expire(self, session: AsyncSession) -> int:
        """Remove previews past their lifetime, plus files no row accounts for."""
        rows = await generation_repo.expired_previews(session, self._clock())
        await self._retire_and_commit(session, rows, PreviewStatus.EXPIRED)
        return len(rows) + await self._storage.sweep_orphans(PREVIEW_TTL)

    async def _retire_and_commit(
        self, session: AsyncSession, previews: Sequence[TemporaryPreview], status: PreviewStatus
    ) -> None:
        now = self._clock()
        for preview in previews:
            preview.status = status
            preview.deleted_at = now
            preview.updated_at = now
        await commit_with_retry(session)
        for preview in previews:
            await self._delete_file(preview.storage_key)

    async def _delete_file(self, key: str) -> None:
        try:
            await self._storage.delete(key)
        except Exception as exc:
            log.warning("preview_delete_failed", key=key, error=type(exc).__name__)
