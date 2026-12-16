"""Two-stage provider health probe (discovery -> lightweight ping) with 3-state feedback."""

import time
import uuid
from collections.abc import Callable, Sequence

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.constants import TIER_ORDER
from app.core.exceptions import DomainValidationError, NotFoundError
from app.db.base import utcnow
from app.domain.catalog_scope import PLATFORM_SCOPE, CatalogScope
from app.domain.model_dispatcher import (
    PingSpec,
    ProbeOutcome,
    VerifiedEndpoint,
    evaluate_ping_probe,
    evaluate_zero_model_probe,
)
from app.models import AIProvider, ProviderApiKey
from app.models.enums import HealthProbeStatus
from app.repositories import provider_repo
from app.schemas.provider import ConnectionTestResponse
from app.services.ai_adapters.base import AdapterError, ProviderAdapter, humanize_adapter_error
from app.services.ai_adapters.registry import get_adapter
from app.services.url_guard import enforce_public_egress, verify_and_mint_endpoint

AdapterResolver = Callable[[str], ProviderAdapter]


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _pick_probe_key(keys: Sequence[ProviderApiKey]) -> ProviderApiKey:
    now = utcnow()
    for key in keys:
        if key.cooldown_until is None or key.cooldown_until <= now:
            return key
    return keys[0]


async def _select_probe_model(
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


async def _apply_key_health(session: AsyncSession, key: ProviderApiKey, outcome: ProbeOutcome) -> None:
    if outcome.poison_key_error:
        await provider_repo.set_key_probe_error(session, key.id, outcome.error)
    else:
        await provider_repo.clear_key_health(session, key.id)
    await session.flush()


def _to_response(
    *,
    outcome: ProbeOutcome,
    provider_name: str,
    model_id: str,
    key_hint: str,
    started: float,
    discovered: list[str],
) -> ConnectionTestResponse:
    return ConnectionTestResponse(
        success=outcome.success,
        status=outcome.status,
        provider=provider_name,
        model_id=model_id,
        key_hint=key_hint,
        latency_ms=_elapsed_ms(started),
        response_text=outcome.response_text,
        error=outcome.error,
        discovered_models=discovered,
    )


async def probe_provider(
    session: AsyncSession,
    client: httpx.AsyncClient,
    scope: CatalogScope,
    provider_id: uuid.UUID,
    prompt: str,
    model_id: str | None,
    settings: Settings | None = None,
    *,
    adapter_resolver: AdapterResolver = get_adapter,
) -> ConnectionTestResponse:
    provider: AIProvider | None = await provider_repo.get_provider(session, provider_id, scope)
    if provider is None:
        raise NotFoundError("Connection not found.")
    cfg = await provider_repo.get_settings_row(session)
    keys = [k for k in (await provider_repo.list_keys(session, [provider.id]))[provider.id] if k.is_active]
    if not keys:
        raise DomainValidationError("Add at least one active API key first.")

    key = _pick_probe_key(keys)
    endpoint = await verify_and_mint_endpoint(scope, provider, key, cfg, settings)
    adapter = adapter_resolver(provider.protocol)
    started = time.monotonic()

    with enforce_public_egress(endpoint.enforce_public_ip):
        discovery_ok, discovered, discovery_err = await _run_discovery(adapter, client, endpoint)
        if discovery_err is not None and (discovery_err.kind == "auth" or discovery_err.http_status in (408, 0)):
            err_msg = humanize_adapter_error(discovery_err)[:500]
            outcome = ProbeOutcome(HealthProbeStatus.FAILED, False, "", err_msg, True)
            await _apply_key_health(session, key, outcome)
            return _to_response(
                outcome=outcome,
                provider_name=provider.name,
                model_id=(model_id or "").strip(),
                key_hint=key.key_hint,
                started=started,
                discovered=[],
            )
        chosen = await _select_probe_model(session, provider.id, model_id)
        if not chosen:
            outcome = evaluate_zero_model_probe(
                discovery_ok=discovery_ok,
                discovered_count=len(discovered),
                discovery_err_msg=humanize_adapter_error(discovery_err) if discovery_err is not None else None,
            )
            await _apply_key_health(session, key, outcome)
            return _to_response(
                outcome=outcome,
                provider_name=provider.name,
                model_id="",
                key_hint=key.key_hint,
                started=started,
                discovered=discovered,
            )
        response_text, ping_err = await _run_ping(adapter, client, endpoint, chosen, prompt)

    outcome = evaluate_ping_probe(
        discovery_ok=discovery_ok,
        discovered_count=len(discovered),
        chosen_model=chosen,
        response_text=response_text,
        ping_err_kind=ping_err.kind if ping_err is not None else None,
        ping_err_msg=humanize_adapter_error(ping_err) if ping_err is not None else None,
    )
    await _apply_key_health(session, key, outcome)
    return _to_response(
        outcome=outcome,
        provider_name=provider.name,
        model_id=chosen,
        key_hint=key.key_hint,
        started=started,
        discovered=discovered,
    )


async def probe_default_platform(
    session: AsyncSession,
    client: httpx.AsyncClient,
    prompt: str,
    model_id: str | None,
    settings: Settings | None = None,
    *,
    adapter_resolver: AdapterResolver = get_adapter,
) -> ConnectionTestResponse:
    pairs = await provider_repo.list_models(session, PLATFORM_SCOPE, active_only=True)
    if not pairs:
        raise DomainValidationError("No active platform models are configured.")
    chosen_pair = None
    if model_id:
        chosen_pair = next(((m, p) for m, p in pairs if m.model_id == model_id), None)
        if chosen_pair is None:
            raise NotFoundError(f"Active platform model '{model_id}' not found.")
    else:
        chosen_pair = next(((m, p) for m, p in pairs if m.is_default), pairs[0])
    model, provider = chosen_pair
    return await probe_provider(
        session,
        client,
        PLATFORM_SCOPE,
        provider.id,
        prompt,
        model_id or model.model_id,
        settings,
        adapter_resolver=adapter_resolver,
    )
