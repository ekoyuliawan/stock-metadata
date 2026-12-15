"""Ephemeral inspection-proxy asset persistence and TTL cleanup over local transit storage."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainValidationError, NotFoundError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.domain.media_proxy import (
    HEADER_BYTES,
    PROXY_TTL,
    clamp_proxy_limit_mb,
    sanitize_original_filename,
    validate_proxy_magic_bytes,
)
from app.models import EphemeralAsset, User
from app.models.enums import AssetStatus
from app.repositories import generation_repo, provider_repo
from app.services.transit_storage import TransitStorage

log = get_logger("storage")


class AssetService:
    """Manages short-lived client inspection proxies in local shared transit."""

    def __init__(self, storage: TransitStorage) -> None:
        self.storage = storage

    async def max_proxy_mb(self, session: AsyncSession) -> int:
        cfg = await provider_repo.get_settings_row(session)
        return clamp_proxy_limit_mb(cfg.max_upload_mb)

    async def store_proxy(
        self, session: AsyncSession, user: User, *, filename: str, data: bytes
    ) -> EphemeralAsset:
        max_mb = await self.max_proxy_mb(session)
        if not data:
            raise DomainValidationError("Optimized asset payload is empty.")
        if len(data) > max_mb * 1024 * 1024:
            raise DomainValidationError(f"Optimized asset exceeds the {max_mb} MB limit.")
        mime_type = validate_proxy_magic_bytes(data[:HEADER_BYTES])
        safe_name = sanitize_original_filename(filename)
        asset_id = uuid.uuid7()
        key = f"u/{user.id}/{asset_id}"
        await self.storage.put(key, data, mime_type)
        asset = EphemeralAsset(
            id=asset_id,
            user_id=user.id,
            original_filename=safe_name,
            mime_type=mime_type,
            size_bytes=len(data),
            storage_key=key,
            status=AssetStatus.UPLOADED,
            expires_at=utcnow() + PROXY_TTL,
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

    async def purge(self, session: AsyncSession, asset: EphemeralAsset, *, expired: bool = False) -> None:
        await self._best_effort_delete(asset.storage_key)
        asset.status = AssetStatus.EXPIRED if expired else AssetStatus.DELETED
        asset.deleted_at = utcnow()
        await session.flush()

    async def gc_expired(self, session: AsyncSession) -> int:
        now = utcnow()
        rows = await generation_repo.expired_assets(session, now)
        for asset in rows:
            await self.purge(session, asset, expired=True)
        orphans = await self.storage.sweep_orphans(PROXY_TTL)
        return len(rows) + orphans

    async def _best_effort_delete(self, key: str) -> None:
        try:
            await self.storage.delete(key)
        except Exception as exc:
            log.warning("asset_delete_failed", key=key, error=type(exc).__name__)
