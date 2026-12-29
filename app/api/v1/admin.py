"""Admin management endpoints (strictly role == 'admin')."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.api.deps import ContainerDep, DbSession, require_admin, require_csrf
from app.api.v1.catalog_router import build_scoped_catalog_router
from app.schemas.admin import (
    AdminUserOut,
    AdminUserUpdate,
    AppSettingsOut,
    AppSettingsUpdate,
    CreditAdjustRequest,
    PromptModuleIn,
    PromptModuleOut,
    PromptModuleUpdate,
)
from app.schemas.common import MessageResponse
from app.schemas.provider import ConnectionTestRequest, ConnectionTestResponse
from app.services import admin_service

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin), Depends(require_csrf)],
)
router.include_router(build_scoped_catalog_router(prefix="", tag="admin", mode="platform"))


@router.get("/settings", response_model=AppSettingsOut)
async def get_settings(session: DbSession) -> AppSettingsOut:
    return await admin_service.get_settings(session)


@router.put("/settings", response_model=AppSettingsOut)
async def update_settings(
    payload: AppSettingsUpdate,
    session: DbSession,
    container: ContainerDep,
) -> AppSettingsOut:
    return await admin_service.update_settings(session, payload, container.settings)


@router.post("/settings/reset-prompts", response_model=AppSettingsOut)
async def reset_prompts(session: DbSession, container: ContainerDep) -> AppSettingsOut:
    return await admin_service.reset_prompts_to_default(session, container.settings)


@router.get("/prompt-modules", response_model=list[PromptModuleOut])
async def list_prompt_modules(session: DbSession) -> list[PromptModuleOut]:
    rows = await admin_service.list_prompt_modules(session)
    return [PromptModuleOut.model_validate(r) for r in rows]


@router.post("/prompt-modules", response_model=PromptModuleOut, status_code=201)
async def create_prompt_module(
    payload: PromptModuleIn, session: DbSession
) -> PromptModuleOut:
    row = await admin_service.create_prompt_module(session, payload)
    return PromptModuleOut.model_validate(row)


@router.patch("/prompt-modules/{module_id}", response_model=PromptModuleOut)
async def update_prompt_module(
    module_id: uuid.UUID, payload: PromptModuleUpdate, session: DbSession
) -> PromptModuleOut:
    row = await admin_service.update_prompt_module(session, module_id, payload)
    return PromptModuleOut.model_validate(row)


@router.delete("/prompt-modules/{module_id}", response_model=MessageResponse)
async def delete_prompt_module(
    module_id: uuid.UUID, session: DbSession
) -> MessageResponse:
    await admin_service.delete_prompt_module(session, module_id)
    return MessageResponse(message="Prompt module deleted.")


@router.post("/test-connection", response_model=ConnectionTestResponse)
async def test_default_connection(
    payload: ConnectionTestRequest,
    session: DbSession,
    container: ContainerDep,
) -> ConnectionTestResponse:
    await session.commit()  # give the connection back to the pool while the Provider is called
    return await container.model_dispatcher.probe_default_platform(payload.prompt, payload.model_id)


@router.get("/users", response_model=list[AdminUserOut])
async def list_users(
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[AdminUserOut]:
    return await admin_service.list_users(session, limit=limit, offset=offset)


@router.patch("/users/{user_id}", response_model=AdminUserOut)
async def update_user(
    user_id: uuid.UUID, payload: AdminUserUpdate, session: DbSession
) -> AdminUserOut:
    return await admin_service.update_user(session, user_id, payload)


@router.post("/users/{user_id}/credits", response_model=AdminUserOut)
async def adjust_credits(
    user_id: uuid.UUID, payload: CreditAdjustRequest, session: DbSession
) -> AdminUserOut:
    return await admin_service.adjust_user_credits(session, user_id, payload)


@router.get("/logs")
async def list_logs(
    session: DbSession,
    category: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    items, total = await admin_service.list_logs_out(session, category=category, limit=limit, offset=offset)
    return {"total": total, "items": [row.model_dump(mode="json") for row in items]}


@router.delete("/logs", response_model=MessageResponse)
async def clear_logs(
    session: DbSession,
    category: Annotated[str | None, Query()] = None,
) -> MessageResponse:
    await admin_service.clear_logs(session, category=category or None)
    return MessageResponse(message="Error logs cleared.")
