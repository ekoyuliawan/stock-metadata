"""Shared FastAPI router factory for scoped provider, key-pool, model, and health-probe routes."""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends

from app.api.deps import ContainerDep, CurrentUser, DbSession, require_admin, require_csrf
from app.domain.catalog_scope import PLATFORM_SCOPE, ByokUserScope, CatalogScope
from app.schemas.common import MessageResponse
from app.schemas.provider import (
    ApiKeyIn,
    ApiKeyOut,
    ConnectionTestRequest,
    ConnectionTestResponse,
    ModelIn,
    ModelOut,
    ModelUpdate,
    PresetOut,
    ProviderIn,
    ProviderOut,
    ProviderUpdate,
)
from app.services import catalog_service
from app.services.catalog_service import ScopedCatalog


def build_scoped_catalog_router(
    *,
    prefix: str,
    tag: str,
    mode: Literal["platform", "byok"],
    include_presets: bool = False,
) -> APIRouter:
    """Register the 12 symmetric catalog/key/probe routes scoped by Admin Platform vs. BYOK User."""
    is_platform = mode == "platform"
    router_deps = [Depends(require_admin), Depends(require_csrf)] if is_platform else [Depends(require_csrf)]
    router = APIRouter(prefix=prefix, tags=[tag], dependencies=router_deps)

    async def resolve_scope(user: CurrentUser) -> CatalogScope:
        return PLATFORM_SCOPE if is_platform else ByokUserScope(user.id)

    type ScopeDep = Annotated[CatalogScope, Depends(resolve_scope)]

    async def get_catalog(
        scope: ScopeDep,
        session: DbSession,
        container: ContainerDep,
    ) -> ScopedCatalog:
        return ScopedCatalog(session, scope, container.settings)

    type CatalogDep = Annotated[ScopedCatalog, Depends(get_catalog)]

    if include_presets:
        @router.get("/presets", response_model=list[PresetOut], operation_id=f"{tag}_list_presets")
        async def list_presets(_: CurrentUser) -> list[PresetOut]:
            return catalog_service.list_presets()

    @router.get("/providers", response_model=list[ProviderOut], operation_id=f"{tag}_list_providers")
    async def list_providers(cat: CatalogDep) -> list[ProviderOut]:
        return await cat.list_providers()

    @router.post("/providers", response_model=ProviderOut, status_code=201, operation_id=f"{tag}_create_provider")
    async def create_provider(payload: ProviderIn, cat: CatalogDep) -> ProviderOut:
        return await cat.create_provider(payload)

    @router.patch("/providers/{provider_id}", response_model=ProviderOut, operation_id=f"{tag}_update_provider")
    async def update_provider(
        provider_id: uuid.UUID, payload: ProviderUpdate, cat: CatalogDep
    ) -> ProviderOut:
        return await cat.update_provider(provider_id, payload)

    @router.delete("/providers/{provider_id}", response_model=MessageResponse, operation_id=f"{tag}_delete_provider")
    async def delete_provider(provider_id: uuid.UUID, cat: CatalogDep) -> MessageResponse:
        await cat.delete_provider(provider_id)
        return MessageResponse(message="Provider deleted." if is_platform else "Connection deleted.")

    @router.post(
        "/providers/{provider_id}/keys", response_model=ApiKeyOut, status_code=201, operation_id=f"{tag}_add_key"
    )
    async def add_key(
        provider_id: uuid.UUID, payload: ApiKeyIn, cat: CatalogDep
    ) -> ApiKeyOut:
        return await cat.add_key(provider_id, payload)

    @router.delete(
        "/providers/{provider_id}/keys/{key_id}", response_model=MessageResponse, operation_id=f"{tag}_delete_key"
    )
    async def delete_key(
        provider_id: uuid.UUID, key_id: uuid.UUID, cat: CatalogDep
    ) -> MessageResponse:
        await cat.delete_key(provider_id, key_id)
        return MessageResponse(message="API key removed.")

    @router.post(
        "/providers/{provider_id}/keys/{key_id}/reset-cooldown",
        response_model=ApiKeyOut,
        operation_id=f"{tag}_reset_cooldown",
    )
    async def reset_cooldown(
        provider_id: uuid.UUID, key_id: uuid.UUID, cat: CatalogDep
    ) -> ApiKeyOut:
        return await cat.reset_cooldown(provider_id, key_id)

    @router.get("/models", response_model=list[ModelOut], operation_id=f"{tag}_list_models")
    async def list_models(cat: CatalogDep) -> list[ModelOut]:
        return await cat.list_models()

    @router.post("/models", response_model=ModelOut, status_code=201, operation_id=f"{tag}_create_model")
    async def create_model(payload: ModelIn, cat: CatalogDep) -> ModelOut:
        return await cat.create_model(payload)

    @router.patch("/models/{model_id}", response_model=ModelOut, operation_id=f"{tag}_update_model")
    async def update_model(
        model_id: uuid.UUID, payload: ModelUpdate, cat: CatalogDep
    ) -> ModelOut:
        return await cat.update_model(model_id, payload)

    @router.delete("/models/{model_id}", response_model=MessageResponse, operation_id=f"{tag}_delete_model")
    async def delete_model(model_id: uuid.UUID, cat: CatalogDep) -> MessageResponse:
        await cat.delete_model(model_id)
        return MessageResponse(message="Model deleted." if is_platform else "Model removed.")

    @router.post(
        "/providers/{provider_id}/test", response_model=ConnectionTestResponse, operation_id=f"{tag}_test_provider"
    )
    async def test_provider(
        provider_id: uuid.UUID,
        payload: ConnectionTestRequest,
        scope: ScopeDep,
        session: DbSession,
        container: ContainerDep,
    ) -> ConnectionTestResponse:
        await session.commit()  # give the connection back to the pool while the Provider is called
        return await container.model_dispatcher.probe(scope, provider_id, payload.prompt, payload.model_id)

    return router
