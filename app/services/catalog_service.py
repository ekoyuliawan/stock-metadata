"""Unified scoped Provider, Key Pool, and Model Catalog service (Admin Platform + User BYOK)."""

import hmac
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.constants import PROVIDER_PRESETS
from app.core.exceptions import AuthError, ConflictError, DomainValidationError, NotFoundError
from app.core.security import decrypt_secret, encrypt_secret, mask_key
from app.db.base import utcnow
from app.db.session import flush_or_conflict
from app.domain.catalog_scope import (
    MAX_KEYS_PER_PROVIDER,
    PLATFORM_SCOPE,
    ByokUserScope,
    CatalogScope,
    duplicate_model_message,
    plan_model_upsert,
)
from app.domain.temporary_preview import clamp_preview_limit_mb
from app.models import AIModel, AIProvider, ProviderApiKey, User
from app.models.enums import ProviderProtocol
from app.repositories import provider_repo, user_repo
from app.schemas.provider import (
    ApiKeyIn,
    ApiKeyOut,
    ModelIn,
    ModelOut,
    ModelUpdate,
    PresetOut,
    ProviderIn,
    ProviderOut,
    ProviderUpdate,
)
from app.services import billing_service
from app.services.url_guard import assert_public_url


def list_presets() -> list[PresetOut]:
    return [
        PresetOut(
            slug=p.slug, name=p.name, protocol=p.protocol, base_url=p.base_url, note=p.note, default_rpm=p.default_rpm
        )
        for p in PROVIDER_PRESETS.values()
    ]


def serialize_model_out(model: AIModel, provider_name: str, *, platform: bool) -> ModelOut:
    item = ModelOut.model_validate(model)
    item.provider_name, item.platform = provider_name, platform
    if not platform:
        item.locked, item.credit_cost = False, 0
    return item


class ScopedCatalog:
    """Request-bound provider/key/model catalog operating within a sealed CatalogScope."""

    def __init__(self, session: AsyncSession, scope: CatalogScope, settings: Settings | None = None) -> None:
        self._session, self._scope, self._settings = session, scope, settings

    async def _validate_urls(self, base_url: str | None, proxy_url: str | None) -> None:
        allow_private = (self._settings or get_settings()).allow_private_byok_urls
        for value, field in ((base_url, "Base URL"), (proxy_url, "Proxy URL")):
            if not value:
                continue
            if self._scope.enforces_ssrf:
                await assert_public_url(value, field=field, allow_private=allow_private)
            elif not value.startswith(("http://", "https://")):
                raise DomainValidationError(f"{field} must start with http:// or https://")

    async def _require_provider(self, provider_id: uuid.UUID) -> AIProvider:
        provider = await provider_repo.get_provider(self._session, provider_id, self._scope)
        if provider is None:
            raise NotFoundError("Connection not found.")
        return provider

    async def _require_key(self, provider_id: uuid.UUID, key_id: uuid.UUID) -> ProviderApiKey:
        await self._require_provider(provider_id)
        key = await provider_repo.get_key(self._session, key_id, provider_id)
        if key is None:
            raise NotFoundError("API key not found.")
        return key

    async def _require_model_pair(self, model_row_id: uuid.UUID) -> tuple[AIModel, AIProvider]:
        pair = await provider_repo.get_model_with_provider(self._session, model_row_id)
        if pair is None or pair[1].owner_user_id != self._scope.owner_user_id:
            raise NotFoundError("Model not found.")
        return pair

    async def list_providers(self) -> list[ProviderOut]:
        rows = await provider_repo.list_providers(self._session, self._scope)
        keys = await provider_repo.list_keys(self._session, [p.id for p in rows])
        out: list[ProviderOut] = []
        for p in rows:
            item = ProviderOut.model_validate(p)
            item.keys = [ApiKeyOut.model_validate(k) for k in keys.get(p.id, [])]
            out.append(item)
        return out

    async def create_provider(self, data: ProviderIn) -> ProviderOut:
        cap = self._scope.max_providers
        if cap is not None and await provider_repo.count_providers(self._session, self._scope) >= cap:
            raise ConflictError(f"You can add at most {cap} connections.")
        clean_name = data.name.strip()
        if not clean_name:
            raise DomainValidationError("Provider name is required.")
        if await provider_repo.get_provider_by_name(self._session, self._scope, clean_name) is not None:
            raise ConflictError(f"Provider '{clean_name}' already exists.")
        if data.protocol != ProviderProtocol.GEMINI_NATIVE and not data.base_url:
            raise DomainValidationError("Base URL is required for this provider type.")
        if data.use_proxy and data.protocol != ProviderProtocol.GEMINI_NATIVE:
            raise DomainValidationError("Proxy is only available for Gemini connections.")
        await self._validate_urls(data.base_url, data.custom_proxy_url)
        payload = data.model_dump()
        payload["name"] = clean_name
        provider = AIProvider(owner_user_id=self._scope.owner_user_id, **payload)
        self._session.add(provider)
        await flush_or_conflict(self._session, f"Provider '{clean_name}' already exists.")
        out = ProviderOut.model_validate(provider)
        out.keys = []
        return out

    async def update_provider(self, provider_id: uuid.UUID, data: ProviderUpdate) -> ProviderOut:
        provider = await self._require_provider(provider_id)
        changes = data.model_dump(exclude_unset=True)
        if "name" in changes and changes["name"] is not None:
            clean_name = str(changes["name"]).strip()
            if not clean_name:
                raise DomainValidationError("Provider name is required.")
            if await provider_repo.get_provider_by_name(self._session, self._scope, clean_name, exclude_id=provider.id):
                raise ConflictError(f"Provider '{clean_name}' already exists.")
            changes["name"] = clean_name
        if changes.get("use_proxy") and provider.protocol != ProviderProtocol.GEMINI_NATIVE:
            raise DomainValidationError("Proxy is only available for Gemini connections.")
        await self._validate_urls(changes.get("base_url"), changes.get("custom_proxy_url"))
        for field, value in changes.items():
            setattr(provider, field, value)
        await flush_or_conflict(self._session, f"Provider '{provider.name}' already exists.")
        keys = (await provider_repo.list_keys(self._session, [provider.id]))[provider.id]
        out = ProviderOut.model_validate(provider)
        out.keys = [ApiKeyOut.model_validate(k) for k in keys]
        return out

    async def delete_provider(self, provider_id: uuid.UUID) -> None:
        await provider_repo.delete_provider(self._session, await self._require_provider(provider_id))

    async def add_key(self, provider_id: uuid.UUID, data: ApiKeyIn) -> ApiKeyOut:
        provider = await self._require_provider(provider_id)
        existing = (await provider_repo.list_keys(self._session, [provider.id]))[provider.id]
        if len(existing) >= MAX_KEYS_PER_PROVIDER:
            raise ConflictError(f"At most {MAX_KEYS_PER_PROVIDER} keys per connection.")
        raw = data.raw_key.strip()
        if not raw:
            raise DomainValidationError("API key is required.")
        for item in existing:
            try:
                if hmac.compare_digest(decrypt_secret(item.encrypted_key, self._settings), raw):
                    raise ConflictError("This API key is already added to this connection.")
            except AuthError:
                continue
        key = ProviderApiKey(
            provider_id=provider.id, label=data.label.strip(),
            encrypted_key=encrypt_secret(raw, self._settings), key_hint=mask_key(raw),
        )
        self._session.add(key)
        await flush_or_conflict(self._session, "This API key conflicts with an existing key.")
        return ApiKeyOut.model_validate(key)

    async def delete_key(self, provider_id: uuid.UUID, key_id: uuid.UUID) -> None:
        await self._session.delete(await self._require_key(provider_id, key_id))
        await self._session.flush()

    async def reset_cooldown(self, provider_id: uuid.UUID, key_id: uuid.UUID) -> ApiKeyOut:
        key = await self._require_key(provider_id, key_id)
        key.cooldown_until, key.last_error = None, None
        await self._session.flush()
        return ApiKeyOut.model_validate(key)

    async def list_models(self) -> list[ModelOut]:
        pairs = await provider_repo.list_models(self._session, self._scope, active_only=False)
        return [serialize_model_out(m, p.name, platform=self._scope.is_platform) for m, p in pairs]

    async def create_model(self, data: ModelIn) -> ModelOut:
        provider = await self._require_provider(data.provider_id)
        clean_id, clean_label = data.model_id.strip(), data.label.strip()
        if not clean_id or not clean_label:
            raise DomainValidationError("Model ID and Display Label are required.")
        existing = await provider_repo.get_model_by_provider_and_model_id(self._session, provider.id, clean_id)
        action = plan_model_upsert(None if existing is None else existing.is_active, clean_id)
        if data.is_default:
            await provider_repo.clear_default(self._session, self._scope)
        if action == "reactivate" and existing is not None:
            for field, value in data.model_dump(exclude={"provider_id", "model_id", "label"}).items():
                setattr(existing, field, value)
            existing.label, existing.is_active, model = clean_label, True, existing
        else:
            payload = data.model_dump()
            payload["model_id"], payload["label"] = clean_id, clean_label
            model = AIModel(**payload)
            self._session.add(model)
        await flush_or_conflict(self._session, duplicate_model_message(clean_id))
        return serialize_model_out(model, provider.name, platform=self._scope.is_platform)

    async def update_model(self, model_row_id: uuid.UUID, data: ModelUpdate) -> ModelOut:
        model, provider = await self._require_model_pair(model_row_id)
        changes = data.model_dump(exclude_unset=True)
        if "model_id" in changes and changes["model_id"] is not None:
            clean_id = str(changes["model_id"]).strip()
            if not clean_id:
                raise DomainValidationError("Model ID is required.")
            if await provider_repo.get_model_by_provider_and_model_id(
                self._session, model.provider_id, clean_id, exclude_id=model.id
            ):
                raise ConflictError(duplicate_model_message(clean_id))
            changes["model_id"] = clean_id
        if "label" in changes and changes["label"] is not None:
            clean_label = str(changes["label"]).strip()
            if not clean_label:
                raise DomainValidationError("Display Label is required.")
            changes["label"] = clean_label
        if changes.get("is_default"):
            await provider_repo.clear_default(self._session, self._scope)
        for field, value in changes.items():
            setattr(model, field, value)
        await flush_or_conflict(self._session, duplicate_model_message(str(changes.get("model_id", model.model_id))))
        return serialize_model_out(model, provider.name, platform=self._scope.is_platform)

    async def delete_model(self, model_row_id: uuid.UUID) -> None:
        model, _ = await self._require_model_pair(model_row_id)
        await self._session.delete(model)
        await self._session.flush()

    async def boot_context(self, *, include_default_proxy: bool = False) -> dict[str, Any]:
        providers, models = await self.list_providers(), await self.list_models()
        result: dict[str, Any] = {
            "boot_data": {
                "presets": [p.model_dump(mode="json") for p in list_presets()],
                "providers": [p.model_dump(mode="json") for p in providers],
                "models": [m.model_dump(mode="json") for m in models],
            }
        }
        if include_default_proxy:
            cfg = await provider_repo.get_settings_row(self._session)
            result["default_proxy_available"] = bool(cfg.gemini_proxy_url)
        return result


async def models_for_user(session: AsyncSession, user: User) -> list[ModelOut]:
    """Platform models plus the user's own BYOK models with at least one active API key."""
    cfg = await provider_repo.get_settings_row(session)
    plan = await user_repo.get_plan(session, user.plan_id)
    pairs = await provider_repo.list_models(session, PLATFORM_SCOPE, active_only=True)
    pairs += await provider_repo.list_models(session, ByokUserScope(user.id), active_only=True)
    provider_ids = list({p.id for _, p in pairs})
    ready_ids = await provider_repo.active_key_provider_ids(session, provider_ids)
    usable_ids = await provider_repo.usable_key_provider_ids(session, provider_ids, utcnow())
    out: list[ModelOut] = []
    for model, provider in pairs:
        if provider.id not in ready_ids:
            continue
        access = await billing_service.check_model_access(session, user, cfg, model, provider, plan=plan)
        item = serialize_model_out(model, provider.name, platform=(provider.owner_user_id is None))
        item.locked = not access.allowed
        item.cooling_down = provider.id not in usable_ids
        item.credit_cost = access.cost
        out.append(item)
    return out


async def get_public_config(session: AsyncSession, user: User) -> dict[str, Any]:
    cfg = await provider_repo.get_settings_row(session)
    models = await models_for_user(session, user)
    return {
        "models": [m.model_dump(mode="json") for m in models],
        "max_bulk_files": cfg.max_bulk_files,
        "max_upload_mb": clamp_preview_limit_mb(cfg.max_upload_mb),
        "turnstile_enabled": cfg.turnstile_enabled,
        "turnstile_site_key": cfg.turnstile_site_key if cfg.turnstile_enabled else "",
        "default_gemini_proxy_enabled": bool(cfg.gemini_proxy_url),
        "tier_costs": {"lite": cfg.tier_cost_lite, "flash": cfg.tier_cost_flash, "pro": cfg.tier_cost_pro},
        "allow_free_byok": cfg.allow_free_byok,
    }
