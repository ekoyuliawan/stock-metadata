"""The only way the app calls a Provider with an API key (SEC-2).

Owns key choice, Key Rotation, Peak RPM, endpoint minting and egress, key health and the image capability cache.
"""

import asyncio
import random
import time
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from enum import StrEnum
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.constants import TIER_ORDER
from app.core.exceptions import DomainValidationError, NotFoundError
from app.core.logging import get_logger
from app.core.security import SecretDecryptError, decrypt_secret
from app.db.base import utcnow
from app.domain.catalog_scope import CatalogScope, scope_from_owner
from app.domain.model_dispatcher import (
    InferenceSpec,
    ModelPair,
    PingSpec,
    ProbeOutcome,
    ProviderTopology,
    VerifiedEndpoint,
    decide_key_fault,
    evaluate_ping_probe,
    evaluate_zero_model_probe,
    topology_for_slug,
)
from app.models import AIModel, AIProvider, AppSettings, ProviderApiKey
from app.models.enums import HealthProbeStatus, LogCategory
from app.repositories import log_repo, provider_repo
from app.schemas.ai import GeneratedMetadata
from app.schemas.provider import ConnectionTestResponse
from app.services import prompt_service
from app.services.ai_adapters.base import AdapterError, ProviderAdapter, humanize_adapter_error
from app.services.ai_adapters.registry import get_adapter
from app.services.rpm_pacer import RpmPacer, SlotWaits, UntimedSlotWaits
from app.services.url_guard import enforce_public_egress, verify_and_mint_endpoint

log = get_logger("metadata")

_CAP_CACHE_TTL_SECONDS = 300.0
_MAX_CAP_CACHE_ENTRIES = 256
_UNREADABLE_KEY_MESSAGE = "This stored API key cannot be read. Remove it and add it again."
_MAX_SLOT_JITTER_SECONDS = 0.1


class CallStatus(StrEnum):
    SUCCEEDED = "succeeded"
    ADAPTER_ERROR = "adapter_error"
    NO_USABLE_KEY = "no_usable_key"
    UNSUPPORTED_MEDIA = "unsupported_media"
    INVALID_URL = "invalid_url"


@dataclass(frozen=True, slots=True)
class GenerationCall:
    """Outcome of generating with one Model, including its Fallback Chain entries."""

    status: CallStatus
    fallback_chain: tuple[str, ...]
    metadata: GeneratedMetadata | None = None
    message: str = ""  # the raw text of an error
    reason: str = ""  # the same failure, worded for the owner of a BYOK Connection
    error_kind: str = ""


def _capability_cache_key(provider: AIProvider) -> tuple[uuid.UUID | None, str]:
    return provider.owner_user_id, provider.base_url.rstrip("/")


class ProviderCalls:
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

    @asynccontextmanager
    async def _egress(
        self, scope: CatalogScope, provider: AIProvider, key: ProviderApiKey, cfg: AppSettings
    ) -> AsyncIterator[tuple[ProviderAdapter, VerifiedEndpoint]]:
        """The one path to an adapter: a verified endpoint, with public egress enforced while it is in use."""
        endpoint = await verify_and_mint_endpoint(scope, provider, key, cfg, self._settings)
        if self._adapters is not None and provider.protocol in self._adapters:
            adapter = self._adapters[provider.protocol]
        else:
            adapter = get_adapter(provider.protocol)
        with enforce_public_egress(endpoint.enforce_public_ip):
            yield adapter, endpoint

    # ---- generation --------------------------------------------------------

    async def generate(
        self, pair: ModelPair, cfg: AppSettings, spec: InferenceSpec, waits: SlotWaits | None = None
    ) -> GenerationCall:
        model, provider = pair
        label = f"{provider.name}/{model.model_id}"
        chain: list[str] = []
        needs_vision = bool(spec.images)

        if needs_vision and not model.supports_vision:
            return await self._unsupported_media(provider, model, label, "model_flag")
        keys = await self._usable_keys(provider, model, label)
        if not keys:
            return GenerationCall(CallStatus.NO_USABLE_KEY, (f"{label}: no usable key",))

        scope = scope_from_owner(provider.owner_user_id)
        try:
            if needs_vision:
                vision_map = await self._vision_map(scope, provider, keys[0], cfg)
                if vision_map.get(model.model_id) is False:
                    return await self._unsupported_media(provider, model, label, "remote_capabilities")
            result = await self._rotate_keys(
                scope, pair, keys, cfg, spec, label, chain, waits or UntimedSlotWaits()
            )
        except DomainValidationError as exc:
            chain.append(f"{label}: invalid_url")
            await self._log_provider_event(
                label, "invalid_url", exc.message, 400, {"provider": provider.name, "model": model.model_id}
            )
            return GenerationCall(CallStatus.INVALID_URL, tuple(chain), message=exc.message, reason=exc.message)
        if isinstance(result, AdapterError):
            return GenerationCall(
                CallStatus.ADAPTER_ERROR,
                tuple(chain),
                message=result.message,
                reason=humanize_adapter_error(result),
                error_kind=result.kind,
            )
        return GenerationCall(CallStatus.SUCCEEDED, tuple(chain), metadata=result)

    async def _usable_keys(self, provider: AIProvider, model: AIModel, label: str) -> list[ProviderApiKey]:
        """Active keys that are not cooling down and can be read, least used first."""
        async with self._sf() as session:
            keys = await provider_repo.usable_keys(session, provider.id, utcnow())
        readable = [key for key in keys if await self._is_readable(provider, key, label)]
        if readable:
            return readable
        async with self._sf() as session:
            active_total = await provider_repo.count_active_keys(session, provider.id)
        if keys:
            reason = f"none of {len(keys)} available key(s) can be read"
        elif active_total > 0:
            reason = f"all {active_total} active key(s) in cooldown"
        else:
            reason = "no active API key configured"
        await self._log_provider_event(
            label,
            "no_usable_key",
            f"Skipped ({reason}).",
            0,
            {"provider": provider.name, "model": model.model_id, "active_keys": active_total},
        )
        return []

    async def _is_readable(self, provider: AIProvider, key: ProviderApiKey, label: str) -> bool:
        try:
            decrypt_secret(key.encrypted_key, self._settings)
        except SecretDecryptError:
            await self._record_unreadable_key(provider, key, label)
            return False
        return True

    async def _record_unreadable_key(self, provider: AIProvider, key: ProviderApiKey, label: str) -> None:
        async with self._sf() as session:
            await provider_repo.set_key_error(session, key.id, _UNREADABLE_KEY_MESSAGE)
            await session.commit()
        await self._log_provider_event(
            label,
            "unreadable_key",
            _UNREADABLE_KEY_MESSAGE,
            0,
            {"provider": provider.name, "key": key.label or str(key.id)},
        )

    async def _rotate_keys(
        self,
        scope: CatalogScope,
        pair: ModelPair,
        keys: Sequence[ProviderApiKey],
        cfg: AppSettings,
        spec: InferenceSpec,
        label: str,
        chain: list[str],
        waits: SlotWaits,
    ) -> GeneratedMetadata | AdapterError:
        _, provider = pair
        topology = topology_for_slug(provider.slug)
        max_attempts = 3 if topology == ProviderTopology.AI_GATEWAY else 2
        last = AdapterError("Provider unavailable.", kind="transient")
        for position, key in enumerate(keys, start=1):
            async with self._egress(scope, provider, key, cfg) as (adapter, endpoint):
                for attempt in range(max_attempts):
                    await self._take_slot(f"key:{key.id}", provider.peak_rpm, waits)
                    started = time.monotonic()
                    try:
                        metadata = await self._attempt(adapter, endpoint, spec, attempt, topology)
                    except AdapterError as err:
                        last = err
                        decision = decide_key_fault(
                            kind=err.kind,
                            base_cooldown_seconds=err.cooldown_seconds,
                            retry_after_seconds=err.retry_after_seconds,
                            topology=topology,
                            key_count=len(keys),
                            attempt=attempt,
                            max_attempts=max_attempts,
                            is_last_key=position == len(keys),
                            timed_out=err.http_status in (408, 504),
                        )
                        await self._record_attempt_failure(
                            pair,
                            key,
                            err,
                            label,
                            elapsed_ms=_elapsed_ms(started),
                            attempt=attempt,
                            cooldown_seconds=decision.cooldown_seconds if decision.apply_cooldown else 0,
                        )
                        chain.append(f"{label}: {err.kind}")
                        if not decision.should_retry:
                            if err.kind == "bad_request":
                                return err
                            break
                        if decision.sleep_seconds > 0:
                            await asyncio.sleep(decision.sleep_seconds)
                        continue
                    async with self._sf() as session:
                        await provider_repo.record_key_result(session, key.id, failed=False, now=utcnow())
                        await session.commit()
                    chain.append(f"{label}: ok")
                    return metadata
        return last

    async def _take_slot(self, pacer_key: str, rpm: int, waits: SlotWaits) -> None:
        """Wait for a Peak RPM slot; the caller is told only when there is something to wait for."""
        delay = await self._pacer.try_acquire(pacer_key, rpm)
        if delay <= 0:
            return
        async with waits.waiting() as still_wanted:
            while delay > 0:
                # A little apart, so that waiting Items do not all ask again at the same moment.
                await asyncio.sleep(delay + random.uniform(0, min(delay, 1.0) * _MAX_SLOT_JITTER_SECONDS))
                await still_wanted()  # before the slot is taken, so that a stopped Item costs none
                delay = await self._pacer.try_acquire(pacer_key, rpm)

    async def _attempt(
        self,
        adapter: ProviderAdapter,
        endpoint: VerifiedEndpoint,
        spec: InferenceSpec,
        attempt: int,
        topology: ProviderTopology,
    ) -> GeneratedMetadata:
        if topology == ProviderTopology.AI_GATEWAY and attempt in (0, 1):
            cap = 35.0 if attempt == 0 else 45.0
            if endpoint.timeout > cap:
                endpoint = replace(endpoint, timeout=cap)
        raw_text = await adapter.complete(self._client, endpoint, spec)
        try:
            return prompt_service.parse_model_output(raw_text)
        except ValueError as exc:
            raise AdapterError(str(exc), kind="bad_output") from exc

    async def _record_attempt_failure(
        self,
        pair: ModelPair,
        key: ProviderApiKey,
        err: AdapterError,
        label: str,
        *,
        elapsed_ms: int,
        attempt: int,
        cooldown_seconds: int,
    ) -> None:
        model, provider = pair
        now = utcnow()
        cooldown = now + timedelta(seconds=cooldown_seconds) if cooldown_seconds > 0 else None
        async with self._sf() as session:
            await provider_repo.record_key_result(
                session, key.id, failed=True, now=now, cooldown_until=cooldown, error=err.message
            )
            await log_repo.add_log(
                session,
                LogCategory.PROVIDER,
                f"{label}: {err.kind} — {err.message}"[:1000],
                err.http_status,
                {
                    "provider": provider.name,
                    "model": model.model_id,
                    "key": key.label or str(key.id),
                    "elapsed_ms": elapsed_ms,
                    "attempt": attempt + 1,
                },
            )
            await session.commit()

    async def _unsupported_media(
        self, provider: AIProvider, model: AIModel, label: str, source: str
    ) -> GenerationCall:
        message = (
            f"Model '{model.model_id}' does not support image/vision input (text-only). "
            "Select a vision-capable model or use Text Concept mode."
        )
        await self._log_provider_event(
            label,
            "unsupported_media",
            message,
            422,
            {"provider": provider.name, "model": model.model_id, "source": source},
        )
        return GenerationCall(CallStatus.UNSUPPORTED_MEDIA, (f"{label}: unsupported_media",), message=message)

    async def _log_provider_event(
        self, label: str, kind: str, message: str, http_status: int, details: dict[str, Any]
    ) -> None:
        try:
            async with self._sf() as session:
                await log_repo.add_log(
                    session, LogCategory.PROVIDER, f"{label}: {kind} — {message}"[:1000], http_status, details
                )
                await session.commit()
        except Exception as exc:
            log.warning("provider_log_write_failed", label=label, error=type(exc).__name__)

    # ---- image capability --------------------------------------------------

    def cached_vision_support(self, provider: AIProvider, model_id: str) -> bool | None:
        """What an earlier capability check learned. Never calls the Provider."""
        cached = self._cap_cache.get(_capability_cache_key(provider))
        return None if cached is None else cached[1].get(model_id)

    async def _vision_map(
        self, scope: CatalogScope, provider: AIProvider, key: ProviderApiKey, cfg: AppSettings
    ) -> Mapping[str, bool]:
        cache_key = _capability_cache_key(provider)
        now = time.monotonic()
        cached = self._cap_cache.get(cache_key)
        if cached is not None and (now - cached[0]) < _CAP_CACHE_TTL_SECONDS:
            return cached[1]
        async with self._egress(scope, provider, key, cfg) as (adapter, endpoint):
            try:
                discovered = await adapter.discover(self._client, endpoint, timeout_s=6.0)
            except Exception:
                vision_map: dict[str, bool] = {}
            else:
                vision_map = dict(discovered.vision_map)
        self._store_vision_map(cache_key, now, vision_map)
        return vision_map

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

    # ---- Connection Test ---------------------------------------------------

    async def connection_test(
        self, scope: CatalogScope, provider_id: uuid.UUID, prompt: str, model_id: str | None
    ) -> ConnectionTestResponse:
        """Discovery, then a test message. No database session is held while the Provider answers."""
        async with self._sf() as session:
            provider = await provider_repo.get_provider(session, provider_id, scope)
            if provider is None:
                raise NotFoundError("Connection not found.")
            cfg = await provider_repo.get_settings_row(session)
            keys = [k for k in (await provider_repo.list_keys(session, [provider.id]))[provider.id] if k.is_active]
            if not keys:
                raise DomainValidationError("Add at least one active API key first.")
            chosen = await _select_test_model(session, provider.id, model_id)
            await session.commit()

        key = _pick_test_key(keys)
        started = time.monotonic()
        answered_model = (model_id or "").strip()
        discovered: list[str] = []
        try:
            async with self._egress(scope, provider, key, cfg) as (adapter, endpoint):
                started = time.monotonic()
                discovery_ok, discovered, discovery_err = await _run_discovery(adapter, self._client, endpoint)
                if discovery_err is not None and (
                    discovery_err.kind == "auth" or discovery_err.http_status in (408, 0)
                ):
                    outcome = _failed_outcome(humanize_adapter_error(discovery_err))
                    discovered = []
                elif not chosen:
                    answered_model = ""
                    outcome = evaluate_zero_model_probe(
                        discovery_ok=discovery_ok,
                        discovered_count=len(discovered),
                        discovery_err_msg=(
                            humanize_adapter_error(discovery_err) if discovery_err is not None else None
                        ),
                    )
                else:
                    answered_model = chosen
                    response_text, ping_err = await _run_ping(adapter, self._client, endpoint, chosen, prompt)
                    outcome = evaluate_ping_probe(
                        discovery_ok=discovery_ok,
                        discovered_count=len(discovered),
                        chosen_model=chosen,
                        response_text=response_text,
                        ping_err_kind=ping_err.kind if ping_err is not None else None,
                        ping_err_msg=humanize_adapter_error(ping_err) if ping_err is not None else None,
                    )
        except SecretDecryptError:
            await self._record_unreadable_key(provider, key, provider.name)
            outcome = _failed_outcome(_UNREADABLE_KEY_MESSAGE)
        else:
            await self._record_connection_test(key.id, outcome)
        return ConnectionTestResponse(
            success=outcome.success,
            status=outcome.status,
            provider=provider.name,
            model_id=answered_model,
            key_hint=key.key_hint,
            latency_ms=_elapsed_ms(started),
            response_text=outcome.response_text,
            error=outcome.error,
            discovered_models=discovered,
        )

    async def _record_connection_test(self, key_id: uuid.UUID, outcome: ProbeOutcome) -> None:
        """Only a healthy Connection Test clears a cooldown; no result starts one."""
        async with self._sf() as session:
            if outcome.status == HealthProbeStatus.HEALTHY:
                await provider_repo.clear_key_health(session, key_id)
            else:
                await provider_repo.set_key_error(session, key_id, outcome.error)
            await session.commit()


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _failed_outcome(error: str) -> ProbeOutcome:
    return ProbeOutcome(HealthProbeStatus.FAILED, False, "", error[:500])


def _pick_test_key(keys: Sequence[ProviderApiKey]) -> ProviderApiKey:
    now = utcnow()
    for key in keys:
        if key.cooldown_until is None or key.cooldown_until <= now:
            return key
    return keys[0]


async def _select_test_model(
    session: AsyncSession, provider_id: uuid.UUID, requested_model_id: str | None
) -> str:
    if requested_model_id and requested_model_id.strip():
        return requested_model_id.strip()
    models = await provider_repo.list_models_for_provider(session, provider_id, active_only=True)
    if not models:
        return ""
    models.sort(key=lambda m: (not m.is_default, TIER_ORDER.get(m.tier, 99), m.fallback_priority, m.label))
    return models[0].model_id


async def _run_discovery(
    adapter: ProviderAdapter, client: httpx.AsyncClient, endpoint: VerifiedEndpoint
) -> tuple[bool, list[str], AdapterError | None]:
    try:
        res = await adapter.discover(client, endpoint, timeout_s=min(endpoint.timeout, 10.0))
        return True, list(res.model_ids[:100]), None
    except AdapterError as err:
        return False, [], err


async def _run_ping(
    adapter: ProviderAdapter,
    client: httpx.AsyncClient,
    endpoint: VerifiedEndpoint,
    model_id: str,
    prompt: str,
) -> tuple[str | None, AdapterError | None]:
    spec = PingSpec(model_id=model_id, prompt=prompt, max_output_tokens=32)
    try:
        text = await adapter.ping(client, endpoint, spec, timeout_s=min(endpoint.timeout, 15.0))
        return text[:500], None
    except AdapterError as err:
        return None, err
