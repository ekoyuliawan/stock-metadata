"""Ephemeral Temporary Preview persistence and TTL cleanup over local transit storage."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainValidationError, NotFoundError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.domain.temporary_preview import (
    HEADER_BYTES,
    PREVIEW_TTL,
    clamp_preview_limit_mb,
    sanitize_original_filename,
    validate_preview_magic_bytes,
)
from app.models import TemporaryPreview, User
from app.models.enums import PreviewStatus
from app.repositories import generation_repo, provider_repo
from app.services.transit_storage import TransitStorage

log = get_logger("storage")


class TemporaryPreviews:
    """Manages short-lived client temporary previews in local shared transit."""

    def __init__(self, storage: TransitStorage) -> None:
        self.storage = storage

    async def max_preview_mb(self, session: AsyncSession) -> int:
        cfg = await provider_repo.get_settings_row(session)
        return clamp_preview_limit_mb(cfg.max_upload_mb)

    async def store(
        self, session: AsyncSession, user: User, *, filename: str, data: bytes
    ) -> TemporaryPreview:
        max_mb = await self.max_preview_mb(session)
        if not data:
            raise DomainValidationError("Optimized asset payload is empty.")
        if len(data) > max_mb * 1024 * 1024:
            raise DomainValidationError(f"Optimized asset exceeds the {max_mb} MB limit.")
        mime_type = validate_preview_magic_bytes(data[:HEADER_BYTES])
        safe_name = sanitize_original_filename(filename)
        asset_id = uuid.uuid7()
        key = f"u/{user.id}/{asset_id}"
        await self.storage.put(key, data, mime_type)
        asset = TemporaryPreview(
            id=asset_id,
            user_id=user.id,
            original_filename=safe_name,
            mime_type=mime_type,
            size_bytes=len(data),
            storage_key=key,
            status=PreviewStatus.UPLOADED,
            expires_at=utcnow() + PREVIEW_TTL,
        )
        try:
            session.add(asset)
            await session.flush()
        except Exception:
            await self._best_effort_delete(key)
            raise
        return asset

    async def delete_owned(self, session: AsyncSession, user: User, asset_id: uuid.UUID) -> None:
        asset = await generation_repo.get_asset_for_user(session, asset_id, user.id)
        if asset is None:
            raise NotFoundError("Asset not found.")
        await self.purge(session, asset)

    async def purge(self, session: AsyncSession, asset: TemporaryPreview, *, expired: bool = False) -> None:
        await self._best_effort_delete(asset.storage_key)
        asset.status = PreviewStatus.EXPIRED if expired else PreviewStatus.DELETED
        asset.deleted_at = utcnow()
        await session.flush()

    async def gc_expired(self, session: AsyncSession) -> int:
        now = utcnow()
        rows = await generation_repo.expired_assets(session, now)
        for asset in rows:
            await self.purge(session, asset, expired=True)
        orphans = await self.storage.sweep_orphans(PREVIEW_TTL)
        return len(rows) + orphans

    async def _best_effort_delete(self, key: str) -> None:
        try:
            await self.storage.delete(key)
        except Exception as exc:
            log.warning("asset_delete_failed", key=key, error=type(exc).__name__)
