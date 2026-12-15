"""Saved additional-context preset management service."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, DomainValidationError, NotFoundError
from app.db.session import flush_or_conflict
from app.repositories import user_repo
from app.schemas.auth import ContextPresetIn, ContextPresetOut, ContextPresetUpdate


async def list_presets(session: AsyncSession, user_id: uuid.UUID) -> list[ContextPresetOut]:
    rows = await user_repo.list_presets(session, user_id)
    return [ContextPresetOut.model_validate(r) for r in rows]


async def create_preset(session: AsyncSession, user_id: uuid.UUID, payload: ContextPresetIn) -> ContextPresetOut:
    name = payload.name.strip()
    content = payload.content.strip()
    if not name or not content:
        raise DomainValidationError("Preset name and content are required.")
    if await user_repo.get_preset_by_name(session, user_id, name) is not None:
        raise ConflictError(f"Preset '{name}' already exists.")
    try:
        row = await user_repo.create_preset(session, user_id, name, content)
    except Exception as exc:
        await flush_or_conflict(session, f"Preset '{name}' already exists.")
        raise ConflictError(f"Preset '{name}' already exists.") from exc
    return ContextPresetOut.model_validate(row)


async def update_preset(
    session: AsyncSession, user_id: uuid.UUID, preset_id: uuid.UUID, payload: ContextPresetUpdate
) -> ContextPresetOut:
    row = await user_repo.get_preset(session, user_id, preset_id)
    if row is None:
        raise NotFoundError("Preset not found.")
    changes = payload.model_dump(exclude_unset=True)
    if "name" in changes and changes["name"] is not None:
        clean_name = str(changes["name"]).strip()
        if not clean_name:
            raise DomainValidationError("Preset name is required.")
        if await user_repo.get_preset_by_name(session, user_id, clean_name, exclude_id=row.id) is not None:
            raise ConflictError(f"Preset '{clean_name}' already exists.")
        row.name = clean_name
    if "content" in changes and changes["content"] is not None:
        clean_content = str(changes["content"]).strip()
        if not clean_content:
            raise DomainValidationError("Preset content is required.")
        row.content = clean_content
    await flush_or_conflict(session, f"Preset '{row.name}' already exists.")
    return ContextPresetOut.model_validate(row)


async def delete_preset(session: AsyncSession, user_id: uuid.UUID, preset_id: uuid.UUID) -> None:
    row = await user_repo.get_preset(session, user_id, preset_id)
    if row is None:
        raise NotFoundError("Preset not found.")
    await user_repo.delete_preset(session, row)
