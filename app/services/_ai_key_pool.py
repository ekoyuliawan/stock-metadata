"""Internal key rotation, cooldown recording, and upstream attempt execution for ModelDispatcher."""

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.db.base import utcnow
from app.domain.catalog_scope import CatalogScope
from app.domain.model_dispatcher import (
    InferenceSpec,
    ProviderTopology,
    VerifiedEndpoint,
    decide_key_fault,
    topology_for_slug,
)
from app.models import AIModel, AIProvider, AppSettings, ProviderApiKey
from app.models.enums import LogCategory
from app.repositories import log_repo, provider_repo
from app.schemas.ai import GeneratedMetadata
from app.services import prompt_service
from app.services.ai_adapters.base import AdapterError, ProviderAdapter
from app.services.rpm_pacer import RpmPacer
from app.services.url_guard import enforce_public_egress, verify_and_mint_endpoint

log = get_logger("metadata")


async def log_provider_event(
    sf: async_sessionmaker[AsyncSession],
    label: str,
    kind: str,
    message: str,
    http_status: int = 0,
    details: dict[str, Any] | None = None,
) -> None:
    try:
        async with sf() as session:
            await log_repo.add_log(
                session, LogCategory.PROVIDER, f"{label}: {kind} — {message}"[:1000], http_status, details or {}
            )
            await session.commit()
    except Exception as exc:
        log.warning("provider_log_write_failed", label=label, error=type(exc).__name__)


async def usable_keys_for(
    sf: async_sessionmaker[AsyncSession], provider: AIProvider, model: AIModel, label: str, chain: list[str]
) -> list[ProviderApiKey]:
    async with sf() as session:
        keys = await provider_repo.usable_keys(session, provider.id, utcnow())
        if keys:
            return keys
        active_total = await provider_repo.count_active_keys(session, provider.id)
    reason = f"all {active_total} active key(s) in cooldown" if active_total > 0 else "no active API key configured"
    chain.append(f"{label}: no usable key")
    await log_provider_event(
        sf,
        label,
        "no_usable_key",
        f"Skipped ({reason}).",
        0,
        {"provider": provider.name, "model": model.model_id, "active_keys": active_total},
    )
    return []


async def _record_attempt_failure(
    sf: async_sessionmaker[AsyncSession],
    provider: AIProvider,
    model: AIModel,
    key: ProviderApiKey,
    err: AdapterError,
    label: str,
    elapsed_ms: int,
    attempt: int,
    cooldown_seconds: int,
) -> None:
    cooldown = utcnow() + timedelta(seconds=cooldown_seconds) if cooldown_seconds > 0 else None
    async with sf() as session:
        await provider_repo.record_key_result(
            session, key.id, failed=True, cooldown_until=cooldown, error=err.message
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


async def _run_key_attempt(
    adapter: ProviderAdapter,
    client: httpx.AsyncClient,
    endpoint: VerifiedEndpoint,
    spec: InferenceSpec,
    attempt: int,
    topo: ProviderTopology,
) -> GeneratedMetadata:
    ep = endpoint
    if topo == ProviderTopology.AI_GATEWAY and attempt in (0, 1):
        cap = 35.0 if attempt == 0 else 45.0
        if endpoint.timeout > cap:
            ep = replace(endpoint, timeout=cap)
    with enforce_public_egress(ep.enforce_public_ip):
        raw_text = await adapter.complete(client, ep, spec)
    try:
        return prompt_service.parse_model_output(raw_text)
    except ValueError as exc:
        raise AdapterError(str(exc), kind="bad_output") from exc


async def execute_key_pool(
    *,
    sf: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    pacer: RpmPacer,
    settings: Settings | None,
    adapter_for: Callable[[str], ProviderAdapter],
    scope: CatalogScope,
    provider: AIProvider,
    model: AIModel,
    keys: Sequence[ProviderApiKey],
    cfg: AppSettings,
    spec: InferenceSpec,
    chain: list[str],
    label: str,
) -> GeneratedMetadata | AdapterError:
    last = AdapterError("Provider unavailable.", kind="transient")
    topo = topology_for_slug(provider.slug)
    max_attempts = 3 if topo == ProviderTopology.AI_GATEWAY else 2
    adapter = adapter_for(provider.protocol)
    for key in keys:
        endpoint = await verify_and_mint_endpoint(scope, provider, key, cfg, settings)
        for attempt in range(max_attempts):
            await pacer.acquire(f"key:{key.id}", provider.peak_rpm)
            t0 = time.monotonic()
            try:
                parsed = await _run_key_attempt(adapter, client, endpoint, spec, attempt, topo)
            except AdapterError as err:
                last = err
                dec = decide_key_fault(
                    kind=err.kind,
                    base_cooldown_seconds=err.cooldown_seconds,
                    retry_after_seconds=err.retry_after_seconds,
                    topology=topo,
                    key_count=len(keys),
                    attempt=attempt,
                    max_attempts=max_attempts,
                )
                await _record_attempt_failure(
                    sf, provider, model, key, err, label, int((time.monotonic() - t0) * 1000),
                    attempt, dec.cooldown_seconds if dec.apply_cooldown else 0,
                )
                chain.append(f"{label}: {err.kind}")
                if not dec.should_retry:
                    if err.kind == "bad_request":
                        return err
                    break
                if dec.sleep_seconds > 0:
                    await asyncio.sleep(dec.sleep_seconds)
                continue
            async with sf() as session:
                await provider_repo.record_key_result(session, key.id, failed=False)
                await session.commit()
            chain.append(f"{label}: ok")
            return parsed
    return last
