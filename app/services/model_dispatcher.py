"""Generation plan, Auto-Fallback order, Fallback Offers and result snapshots over ProviderCalls."""

import time
import uuid
from collections.abc import Mapping
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.exceptions import DomainValidationError, NotFoundError
from app.db.base import utcnow
from app.domain import item_failure
from app.domain.catalog_scope import PLATFORM_SCOPE, CatalogScope, scope_from_owner
from app.domain.item_failure import ItemFailureCode
from app.domain.model_dispatcher import (
    AssetInput,
    GenerationFailure,
    GenerationSuccess,
    InferenceSpec,
    ModelPair,
    UsedModelSnapshot,
    UsedProviderSnapshot,
    manual_fallback_pool,
    select_auto_fallbacks,
)
from app.models import AppSettings
from app.models.enums import ProviderProtocol
from app.repositories import provider_repo, user_repo
from app.schemas.provider import ConnectionTestResponse
from app.services import model_access, prompt_service
from app.services.ai_adapters.base import ProviderAdapter
from app.services.provider_calls import CallStatus, GenerationCall, ProviderCalls
from app.services.rpm_pacer import RpmPacer, SlotWaits


class ModelDispatcher:
    """Deep dispatcher owning AI completion, tier-matched fallback and Connection Test entry points."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client: httpx.AsyncClient,
        pacer: RpmPacer,
        settings: Settings | None = None,
        adapters: Mapping[str, ProviderAdapter] | None = None,
    ) -> None:
        self._sf = session_factory
        self._calls = ProviderCalls(session_factory, client, pacer, settings, adapters)

    async def probe(
        self, scope: CatalogScope, provider_id: uuid.UUID, prompt: str, model_id: str | None
    ) -> ConnectionTestResponse:
        return await self._calls.connection_test(scope, provider_id, prompt, model_id)

    async def probe_default_platform(self, prompt: str, model_id: str | None) -> ConnectionTestResponse:
        async with self._sf() as session:
            pairs = await provider_repo.list_models(session, PLATFORM_SCOPE, active_only=True)
        if not pairs:
            raise DomainValidationError("No active platform models are configured.")
        if model_id:
            chosen_pair = next(((m, p) for m, p in pairs if m.model_id == model_id), None)
            if chosen_pair is None:
                raise NotFoundError(f"Active platform model '{model_id}' not found.")
        else:
            chosen_pair = next(((m, p) for m, p in pairs if m.is_default), pairs[0])
        model, provider = chosen_pair
        return await self.probe(PLATFORM_SCOPE, provider.id, prompt, model_id or model.model_id)

    async def _load_generation_plan(
        self, primary_model_id: uuid.UUID, asset: AssetInput, needs_vision: bool
    ) -> tuple[ModelPair, list[ModelPair], AppSettings, dict[str, Any]]:
        async with self._sf() as session:
            pair = await provider_repo.get_model_with_provider(session, primary_model_id)
            if pair is None:
                raise NotFoundError("Selected model no longer exists.")
            scope = scope_from_owner(pair[1].owner_user_id)
            cfg = await provider_repo.get_settings_row(session)
            modules = await provider_repo.list_modules(session, active_only=True)
            scope_models = await provider_repo.list_models(session, scope, active_only=True)
            system_prompt = prompt_service.build_system_prompt(cfg.base_prompt, modules)
        candidates = [pair, *select_auto_fallbacks(scope_models, pair, needs_vision)]
        request_base: dict[str, Any] = {
            "system_prompt": system_prompt,
            "user_text": prompt_service.build_user_text(
                text_input=asset.text_input,
                user_context=asset.user_context,
                has_image=needs_vision,
                original_filename=asset.original_filename,
            ),
            "images": tuple(asset.images),
            "json_schema": prompt_service.build_json_schema(),
            "media_resolution": cfg.media_resolution,
        }
        return pair, candidates, cfg, request_base

    async def generate(
        self,
        *,
        user_id: uuid.UUID,
        primary_model_id: uuid.UUID,
        asset: AssetInput,
        waits: SlotWaits | None = None,
    ) -> GenerationSuccess | GenerationFailure:
        needs_vision = bool(asset.images)
        pair, candidates, cfg, req_base = await self._load_generation_plan(primary_model_id, asset, needs_vision)
        chain: list[str] = []
        started = time.monotonic()
        byok = pair[1].owner_user_id is not None  # every Auto-Fallback candidate shares this catalog
        failed: GenerationCall | None = None  # the last candidate the Provider or the URL check refused
        text_only: GenerationCall | None = None
        attempted: set[uuid.UUID] = set()
        unsupported = 0
        for model, provider in candidates:
            attempted.add(model.id)
            spec = InferenceSpec(
                model_id=model.model_id,
                thinking_level=model.thinking_level,
                google_search=cfg.google_search_enabled and provider.protocol == ProviderProtocol.GEMINI_NATIVE,
                **req_base,
            )
            call = await self._calls.generate((model, provider), cfg, spec, waits)
            chain.extend(call.fallback_chain)
            if call.status is CallStatus.SUCCEEDED:
                assert call.metadata is not None
                snap = UsedModelSnapshot(model.id, model.model_id, model.label, model.tier, provider.name)
                prov = UsedProviderSnapshot(provider.id, provider.name)
                return GenerationSuccess(call.metadata, snap, prov, chain, int((time.monotonic() - started) * 1000))
            if call.status is CallStatus.UNSUPPORTED_MEDIA:
                unsupported += 1
                text_only = call
            if call.error_kind == "bad_request":
                message = item_failure.byok_rejected(call.reason) if byok else item_failure.PLATFORM_REJECTED
                return GenerationFailure(
                    ItemFailureCode.PROVIDER_REJECTED, message, chain, log_detail=call.message
                )
            if call.status in (CallStatus.ADAPTER_ERROR, CallStatus.INVALID_URL):
                failed = call
        offers = await self._manual_offers(user_id, pair, attempted, needs_vision)
        if text_only is not None and unsupported == len(candidates):
            return GenerationFailure(ItemFailureCode.UNSUPPORTED_MEDIA, text_only.message, chain, offers)
        if byok:
            message = (
                item_failure.byok_exhausted(failed.reason)
                if failed
                else item_failure.NO_USABLE_BYOK_KEY
            )
        else:
            message = item_failure.PLATFORM_EXHAUSTED
        detailed = failed or text_only
        return GenerationFailure(
            ItemFailureCode.ALL_MODELS_EXHAUSTED,
            message,
            chain,
            offers,
            log_detail=detailed.message if detailed else "No usable API key is configured for the selected model.",
        )

    async def _manual_offers(
        self, user_id: uuid.UUID, primary: ModelPair, attempted: set[uuid.UUID], needs_vision: bool
    ) -> list[dict[str, Any]]:
        async with self._sf() as session:
            scope = scope_from_owner(primary[1].owner_user_id)
            models = await provider_repo.list_models(session, scope, active_only=True)
            user = await user_repo.get_user(session, user_id)
            if user is None:
                return []
            pool: list[ModelPair] = []
            for m, p in manual_fallback_pool(models, primary, attempted, needs_vision):
                if (
                    needs_vision
                    and p.protocol == ProviderProtocol.OPENAI_COMPATIBLE
                    and self._calls.cached_vision_support(p, m.model_id) is False
                ):
                    continue
                pool.append((m, p))
            return [
                {"id": str(a.model.id), "label": a.model.label, "tier": a.model.tier, "provider": a.provider.name}
                for a in await model_access.evaluate_many(session, user, pool, now=utcnow())
                if a.allowed
            ]
