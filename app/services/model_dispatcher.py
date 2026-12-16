"""Unified AI execution & health-probe dispatcher (hides key rotation, SSRF pinning, and adapter dispatch)."""

import time
import uuid
from collections.abc import Mapping
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.exceptions import DomainValidationError, NotFoundError
from app.domain.catalog_scope import CatalogScope, scope_from_owner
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
from app.models import AIProvider, AppSettings, ProviderApiKey
from app.models.enums import ProviderProtocol
from app.repositories import provider_repo, user_repo
from app.schemas.ai import GeneratedMetadata
from app.schemas.provider import ConnectionTestResponse
from app.services import _ai_key_pool, billing_service, prompt_service
from app.services.ai_adapters.base import AdapterError, ProviderAdapter
from app.services.ai_adapters.registry import get_adapter
from app.services.model_dispatcher_probe import probe_default_platform, probe_provider
from app.services.rpm_pacer import RpmPacer
from app.services.url_guard import enforce_public_egress, verify_and_mint_endpoint

_CAP_CACHE_TTL_SECONDS = 300.0
_MAX_CAP_CACHE_ENTRIES = 256


class ModelDispatcher:
    """Deep dispatcher owning AI completion, tier-matched fallback, key rotation, and health probes."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client: httpx.AsyncClient,
        pacer: RpmPacer,
        settings: Settings | None = None,
        adapters: Mapping[str, ProviderAdapter] | None = None,
    ) -> None:
        self._sf = session_factory
        self._client = client
        self._pacer = pacer
        self._settings = settings
        self._adapters = dict(adapters) if adapters is not None else None
        self._cap_cache: dict[tuple[uuid.UUID | None, str], tuple[float, Mapping[str, bool]]] = {}

    def _adapter_for(self, protocol: str) -> ProviderAdapter:
        if self._adapters is not None and protocol in self._adapters:
            return self._adapters[protocol]
        return get_adapter(protocol)

    def clear_capability_cache(self) -> None:
        self._cap_cache.clear()

    async def probe(
        self,
        session: AsyncSession,
        scope: CatalogScope,
        provider_id: uuid.UUID,
        prompt: str,
        model_id: str | None,
    ) -> ConnectionTestResponse:
        return await probe_provider(
            session,
            self._client,
            scope,
            provider_id,
            prompt,
            model_id,
            self._settings,
            adapter_resolver=self._adapter_for,
        )

    async def probe_default_platform(
        self, session: AsyncSession, prompt: str, model_id: str | None
    ) -> ConnectionTestResponse:
        return await probe_default_platform(
            session, self._client, prompt, model_id, self._settings, adapter_resolver=self._adapter_for
        )

    def _store_vision_map(
        self, cache_key: tuple[uuid.UUID | None, str], now: float, vision_map: Mapping[str, bool]
    ) -> None:
        if len(self._cap_cache) >= _MAX_CAP_CACHE_ENTRIES:
            expired = [k for k, (ts, _) in self._cap_cache.items() if (now - ts) >= _CAP_CACHE_TTL_SECONDS]
            for k in expired:
                self._cap_cache.pop(k, None)
            while len(self._cap_cache) >= _MAX_CAP_CACHE_ENTRIES:
                self._cap_cache.pop(next(iter(self._cap_cache)), None)
        self._cap_cache[cache_key] = (now, dict(vision_map))

    async def _get_vision_map(
        self, scope: CatalogScope, provider: AIProvider, key: ProviderApiKey, cfg: AppSettings
    ) -> Mapping[str, bool]:
        cache_key = (provider.owner_user_id, provider.base_url.rstrip("/"))
        now = time.monotonic()
        cached = self._cap_cache.get(cache_key)
        if cached is not None and (now - cached[0]) < _CAP_CACHE_TTL_SECONDS:
            return cached[1]
        endpoint = await verify_and_mint_endpoint(scope, provider, key, cfg, self._settings)
        try:
            with enforce_public_egress(endpoint.enforce_public_ip):
                discovered = await self._adapter_for(provider.protocol).discover(
                    self._client, endpoint, timeout_s=6.0
                )
        except Exception:
            discovered_map: dict[str, bool] = {}
        else:
            discovered_map = dict(discovered.vision_map)
        self._store_vision_map(cache_key, now, discovered_map)
        return discovered_map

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

    async def _log_unsupported(
        self, provider: AIProvider, model_id: str, label: str, source: str, chain: list[str]
    ) -> str:
        msg = (
            f"Model '{model_id}' does not support image/vision input (text-only). "
            "Select a vision-capable model or use Text Concept mode."
        )
        chain.append(f"{label}: unsupported_media")
        await _ai_key_pool.log_provider_event(
            self._sf,
            label,
            "unsupported_media",
            msg,
            422,
            {"provider": provider.name, "model": model_id, "source": source},
        )
        return msg

    async def _run_candidate(
        self, pair: ModelPair, cfg: AppSettings, req_base: dict[str, Any], needs_vision: bool, chain: list[str]
    ) -> tuple[GeneratedMetadata | AdapterError | None, str | None, bool]:
        model, provider = pair
        label = f"{provider.name}/{model.model_id}"
        scope = scope_from_owner(provider.owner_user_id)
        if needs_vision and not model.supports_vision:
            return None, await self._log_unsupported(provider, model.model_id, label, "model_flag", chain), True
        keys = await _ai_key_pool.usable_keys_for(self._sf, provider, model, label, chain)
        if not keys:
            return None, None, False
        try:
            vision_map = await self._get_vision_map(scope, provider, keys[0], cfg) if needs_vision else {}
            if needs_vision and vision_map.get(model.model_id) is False:
                msg = await self._log_unsupported(provider, model.model_id, label, "remote_capabilities", chain)
                return None, msg, True
            spec = InferenceSpec(
                model_id=model.model_id,
                thinking_level=model.thinking_level,
                google_search=cfg.google_search_enabled and provider.protocol == ProviderProtocol.GEMINI_NATIVE,
                **req_base,
            )
            res = await _ai_key_pool.execute_key_pool(
                sf=self._sf,
                client=self._client,
                pacer=self._pacer,
                settings=self._settings,
                adapter_for=self._adapter_for,
                scope=scope,
                provider=provider,
                model=model,
                keys=keys,
                cfg=cfg,
                spec=spec,
                chain=chain,
                label=label,
            )
        except DomainValidationError as exc:
            chain.append(f"{label}: invalid_url")
            await _ai_key_pool.log_provider_event(
                self._sf, label, "invalid_url", exc.message, 400, {"provider": provider.name, "model": model.model_id}
            )
            return None, exc.message, False
        return res, None, False

    async def generate(
        self, *, user_id: uuid.UUID, primary_model_id: uuid.UUID, asset: AssetInput
    ) -> GenerationSuccess | GenerationFailure:
        needs_vision = bool(asset.images)
        pair, candidates, cfg, req_base = await self._load_generation_plan(primary_model_id, asset, needs_vision)
        chain: list[str] = []
        started = time.monotonic()
        last_error = "No usable API key is configured for the selected model."
        attempted: set[uuid.UUID] = set()
        unsupported = 0
        for model, provider in candidates:
            attempted.add(model.id)
            res, msg, is_unsupported = await self._run_candidate((model, provider), cfg, req_base, needs_vision, chain)
            if is_unsupported:
                unsupported += 1
            if msg is not None:
                last_error = msg
            if isinstance(res, GeneratedMetadata):
                snap = UsedModelSnapshot(model.id, model.model_id, model.label, model.tier, provider.name)
                prov = UsedProviderSnapshot(provider.id, provider.name)
                return GenerationSuccess(res, snap, prov, chain, int((time.monotonic() - started) * 1000))
            if isinstance(res, AdapterError):
                if res.kind == "bad_request":
                    return GenerationFailure("provider_rejected", res.message, chain)
                last_error = res.message
        offers = await self._manual_offers(user_id, pair, attempted, needs_vision)
        code = "unsupported_media" if unsupported == len(candidates) and unsupported > 0 else "all_models_exhausted"
        return GenerationFailure(code, last_error, chain, offers)

    async def _manual_offers(
        self, user_id: uuid.UUID, primary: ModelPair, attempted: set[uuid.UUID], needs_vision: bool
    ) -> list[dict[str, Any]]:
        async with self._sf() as session:
            scope = scope_from_owner(primary[1].owner_user_id)
            models = await provider_repo.list_models(session, scope, active_only=True)
            ready_ids = await provider_repo.active_key_provider_ids(session, list({p.id for _, p in models}))
            cfg = await provider_repo.get_settings_row(session)
            user = await user_repo.get_user(session, user_id)
            plan = await user_repo.get_plan(session, user.plan_id) if user is not None else None
            offers: list[dict[str, Any]] = []
            for m, p in manual_fallback_pool(models, primary, attempted, needs_vision):
                if p.id not in ready_ids:
                    continue
                if needs_vision and p.protocol == ProviderProtocol.OPENAI_COMPATIBLE:
                    cached = self._cap_cache.get((p.owner_user_id, p.base_url.rstrip("/")))
                    if cached is not None and cached[1].get(m.model_id) is False:
                        continue
                if user is not None:
                    access = await billing_service.check_model_access(session, user, cfg, m, p, plan=plan)
                    if not access.allowed:
                        continue
                offers.append({"id": str(m.id), "label": m.label, "tier": m.tier, "provider": p.name})
            return offers
