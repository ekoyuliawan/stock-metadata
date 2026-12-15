"""Saved additional-context presets CRUD endpoints."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import CurrentUser, DbSession, require_csrf
from app.schemas.auth import ContextPresetIn, ContextPresetOut, ContextPresetUpdate
from app.schemas.common import MessageResponse
from app.services import preset_service

router = APIRouter(prefix="/context-presets", tags=["presets"], dependencies=[Depends(require_csrf)])


@router.get("", response_model=list[ContextPresetOut])
async def list_presets(
    user: CurrentUser,
    session: DbSession,
) -> list[ContextPresetOut]:
    return await preset_service.list_presets(session, user.id)


@router.post("", response_model=ContextPresetOut, status_code=201)
async def create_preset(
    payload: ContextPresetIn,
    user: CurrentUser,
    session: DbSession,
) -> ContextPresetOut:
    return await preset_service.create_preset(session, user.id, payload)


@router.patch("/{preset_id}", response_model=ContextPresetOut)
async def update_preset(
    preset_id: uuid.UUID,
    payload: ContextPresetUpdate,
    user: CurrentUser,
    session: DbSession,
) -> ContextPresetOut:
    return await preset_service.update_preset(session, user.id, preset_id, payload)


@router.delete("/{preset_id}", response_model=MessageResponse)
async def delete_preset(
    preset_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
) -> MessageResponse:
    await preset_service.delete_preset(session, user.id, preset_id)
    return MessageResponse(message="Preset deleted.")
