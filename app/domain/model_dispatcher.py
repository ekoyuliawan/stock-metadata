"""Pure model dispatcher value objects, topology classification, fallback & probe policies."""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.core.constants import PROVIDER_PRESETS, TIER_ORDER
from app.domain.item_failure import ItemFailureCode
from app.models import AIModel, AIProvider
from app.models.enums import HealthProbeStatus, ThinkingLevel
from app.schemas.ai import GeneratedMetadata

type ModelPair = tuple[AIModel, AIProvider]

# The wait before a busy direct Provider that names no wait time gets one more attempt.
BUSY_PROVIDER_WAIT_SECONDS = 5.0


class ProviderTopology(StrEnum):
    DIRECT = "direct"
    AI_GATEWAY = "ai_gateway"


def topology_for_slug(slug: str) -> ProviderTopology:
    preset = PROVIDER_PRESETS.get(slug.lower())
    if preset is not None and preset.is_ai_gateway:
        return ProviderTopology.AI_GATEWAY
    return ProviderTopology.DIRECT


@dataclass(frozen=True, slots=True)
class VerifiedEndpoint:
    """Adapter endpoint minted with explicit egress enforcement & resolved proxy."""

    protocol: str
    base_url: str
    api_key: str
    proxy_url: str = ""
    timeout: float = 85.0
    enforce_public_ip: bool = False


@dataclass(frozen=True, slots=True)
class DiscoveryResult:
    model_ids: tuple[str, ...]
    vision_map: Mapping[str, bool] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PingSpec:
    model_id: str
    prompt: str
    max_output_tokens: int = 32


@dataclass(frozen=True, slots=True)
class InferenceSpec:
    model_id: str
    system_prompt: str
    user_text: str
    json_schema: dict[str, Any] | None = None
    images: tuple[tuple[str, bytes], ...] = ()
    thinking_level: str = ThinkingLevel.HIGH
    media_resolution: str = "default"
    google_search: bool = False
    max_output_tokens: int = 8192


@dataclass
class AssetInput:
    images: list[tuple[str, bytes]] = field(default_factory=list)
    text_input: str = ""
    user_context: str = ""
    original_filename: str = ""


@dataclass(frozen=True, slots=True)
class UsedModelSnapshot:
    id: uuid.UUID
    model_id: str
    label: str
    tier: str
    provider_name: str


@dataclass(frozen=True, slots=True)
class UsedProviderSnapshot:
    id: uuid.UUID
    name: str


@dataclass(frozen=True, slots=True)
class GenerationSuccess:
    metadata: GeneratedMetadata
    model: UsedModelSnapshot
    provider: UsedProviderSnapshot
    fallback_chain: list[str]
    elapsed_ms: int


@dataclass(frozen=True, slots=True)
class GenerationFailure:
    error_code: ItemFailureCode
    message: str
    fallback_chain: list[str]
    available_fallbacks: list[dict[str, Any]] = field(default_factory=list)
    log_detail: str = ""  # for the Admin only


@dataclass(frozen=True, slots=True)
class FaultDecision:
    apply_cooldown: bool
    cooldown_seconds: int
    should_retry: bool
    sleep_seconds: float


@dataclass(frozen=True, slots=True)
class ProbeOutcome:
    status: HealthProbeStatus
    success: bool
    response_text: str
    error: str


def decide_key_fault(
    *,
    kind: str,
    base_cooldown_seconds: int,
    retry_after_seconds: float | None,
    topology: ProviderTopology,
    key_count: int,
    attempt: int,
    max_attempts: int,
    is_last_key: bool = True,
    timed_out: bool = False,
) -> FaultDecision:
    """Compute cooldown and retry policy without I/O side effects.

    A key cools down only when the app gives up on it, so a decision that retries never carries a cooldown.
    """
    is_single_key = key_count <= 1
    is_ai_gateway = topology == ProviderTopology.AI_GATEWAY
    retry_wait: float | None = None
    if attempt < max_attempts - 1 and kind != "bad_request":
        if kind == "bad_output":
            retry_wait = 0.0
        elif kind == "transient" and is_ai_gateway:
            retry_wait = min(retry_after_seconds + 0.5, 6.0) if retry_after_seconds is not None else 1.0
        elif kind in ("transient", "rate_limit") and retry_after_seconds is not None and retry_after_seconds <= 8.0:
            retry_wait = min(retry_after_seconds + 0.5, 6.0)
        # With other keys left, Key Rotation moves on at once. A second long wait after a timeout
        # could use up the Item's time limit and leave none for Auto-Fallback.
        elif kind == "transient" and retry_after_seconds is None and is_last_key and not timed_out:
            retry_wait = BUSY_PROVIDER_WAIT_SECONDS
    if retry_wait is not None:
        return FaultDecision(False, 0, True, retry_wait)
    apply_cooldown = kind == "auth" or (
        base_cooldown_seconds > 0
        and not (is_single_key and is_ai_gateway)
        and not (is_single_key and kind == "transient")
    )
    return FaultDecision(apply_cooldown, base_cooldown_seconds if apply_cooldown else 0, False, 0.0)


def select_auto_fallbacks(models: Sequence[ModelPair], primary: ModelPair, needs_vision: bool) -> list[ModelPair]:
    """Same tier only, cross-provider, same scope, honoring allow_auto_fallback and priority."""
    p_model, p_provider = primary
    out = [
        (m, p)
        for m, p in models
        if m.id != p_model.id
        and m.tier == p_model.tier
        and m.is_active
        and p.is_active
        and m.allow_auto_fallback
        and p.owner_user_id == p_provider.owner_user_id
        and (m.supports_vision or not needs_vision)
    ]
    return sorted(out, key=lambda mp: (mp[0].fallback_priority, mp[0].label))


def manual_fallback_pool(
    models: Sequence[ModelPair], primary: ModelPair, exclude_ids: set[uuid.UUID], needs_vision: bool
) -> list[ModelPair]:
    """All tiers within the same catalog, ordered same-tier first then tier descending."""
    p_model, p_provider = primary
    out = [
        (m, p)
        for m, p in models
        if m.id not in exclude_ids
        and m.is_active
        and p.is_active
        and p.owner_user_id == p_provider.owner_user_id
        and (m.supports_vision or not needs_vision)
    ]
    return sorted(
        out,
        key=lambda mp: (
            0 if mp[0].tier == p_model.tier else 1,
            -TIER_ORDER.get(mp[0].tier, 0),
            mp[0].fallback_priority,
            mp[0].label,
        ),
    )


def evaluate_zero_model_probe(
    *, discovery_ok: bool, discovered_count: int, discovery_err_msg: str | None
) -> ProbeOutcome:
    if discovery_ok:
        msg = (
            f"Connected ({discovered_count} models available). Click a model chip below to register it."
            if discovered_count
            else "Connected — endpoint reachable. Register a model ID below."
        )
        return ProbeOutcome(HealthProbeStatus.HEALTHY, True, msg, "")
    err_msg = (discovery_err_msg or "Add a model ID or check your endpoint URL.")[:500]
    return ProbeOutcome(HealthProbeStatus.FAILED, False, "", err_msg)


def evaluate_ping_probe(
    *,
    discovery_ok: bool,
    discovered_count: int,
    chosen_model: str,
    response_text: str | None,
    ping_err_kind: str | None,
    ping_err_msg: str | None,
) -> ProbeOutcome:
    if ping_err_kind is None and response_text is not None:
        return ProbeOutcome(HealthProbeStatus.HEALTHY, True, response_text[:500], "")
    human_err = (ping_err_msg or "Upstream provider request failed.")[:500]
    if discovery_ok and ping_err_kind != "auth":
        degraded_msg = (
            f"Gateway & API key are valid ({discovered_count} models discovered), "
            f"but test ping to '{chosen_model}' failed: {human_err} "
            "Try pinging or selecting another model."
        )[:500]
        return ProbeOutcome(HealthProbeStatus.DEGRADED, False, "", degraded_msg)
    return ProbeOutcome(HealthProbeStatus.FAILED, False, "", human_err)
