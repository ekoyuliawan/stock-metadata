"""May this Contributor use this Model? The one answer for the Model list, Fallback Offer, and Batch commands."""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, DomainValidationError, ForbiddenError, NotFoundError
from app.models import AIModel, AIProvider, AppSettings, Plan, User
from app.models.enums import KeySource, ModelTier, PlanSlug, UserRole
from app.repositories import provider_repo, user_repo
from app.services import billing_service

PAID_PLANS = {PlanSlug.PRO, PlanSlug.AGENCY}
_UNAVAILABLE = "Selected model is not available."
_TEXT_ONLY = "This model is text-only and cannot read images. Choose a vision-capable model."


@dataclass(frozen=True, slots=True)
class ModelAccess:
    model: AIModel
    provider: AIProvider
    allowed: bool  # by the Plan rule
    reason: str
    cost: int
    key_source: KeySource
    cooling_down: bool  # every active API key is cooling down


async def resolve(
    session: AsyncSession, user: User, model_row_id: uuid.UUID, *, needs_vision: bool, now: datetime
) -> ModelAccess:
    """The Model a Batch command is about to reserve Credits for, or the error that rejects it."""
    pair = await provider_repo.get_model_with_provider(session, model_row_id)
    if pair is None or not _is_visible(user, *pair):
        raise NotFoundError(_UNAVAILABLE)
    results = await evaluate_many(session, user, [pair], now=now)
    if not results:
        if pair[1].owner_user_id is None:
            raise NotFoundError(_UNAVAILABLE)
        raise ConflictError("This connection has no active API key. Add one in API Connections.")
    access = results[0]
    if not access.allowed:
        raise ForbiddenError(access.reason)
    if needs_vision and not access.model.supports_vision:
        raise DomainValidationError(_TEXT_ONLY)
    return access


async def evaluate_many(
    session: AsyncSession, user: User, pairs: Sequence[tuple[AIModel, AIProvider]], *, now: datetime
) -> list[ModelAccess]:
    """One result per pair, in input order. Plan-denied pairs stay, marked as not allowed.

    Drops pairs that are inactive, another Contributor's, or on a Provider without an active API key.
    """
    visible = [(m, p) for m, p in pairs if _is_visible(user, m, p)]
    cfg = await provider_repo.get_settings_row(session)
    plan = await user_repo.get_plan(session, user.plan_id)
    provider_ids = list({p.id for _, p in visible})
    ready_ids = await provider_repo.active_key_provider_ids(session, provider_ids)
    usable_ids = await provider_repo.usable_key_provider_ids(session, provider_ids, now)
    out: list[ModelAccess] = []
    for model, provider in visible:
        if provider.id not in ready_ids:
            continue
        allowed, reason, cost, key_source = _plan_rule(user, cfg, plan, model, provider, now)
        out.append(ModelAccess(model, provider, allowed, reason, cost, key_source, provider.id not in usable_ids))
    return out


def _is_visible(user: User, model: AIModel, provider: AIProvider) -> bool:
    """Active, and in the Platform Catalog or this Contributor's own BYOK Connections."""
    return model.is_active and provider.is_active and provider.owner_user_id in (None, user.id)


def _plan_rule(
    user: User, cfg: AppSettings, plan: Plan | None, model: AIModel, provider: AIProvider, now: datetime
) -> tuple[bool, str, int, KeySource]:
    slug = plan.slug if plan else PlanSlug.TRIAL
    if provider.owner_user_id is not None:
        ok = (
            cfg.allow_free_byok
            or slug in PAID_PLANS
            or user.role == UserRole.ADMIN
            or billing_service.trial_active(user, now)
        )
        return ok, "" if ok else "BYOK requires an active plan.", 0, KeySource.BYOK
    cost = billing_service.tier_cost(cfg, model.tier)
    if user.role == UserRole.ADMIN:
        return True, "", cost, KeySource.PLATFORM
    if slug == PlanSlug.BYOK_FREE:
        return (
            False,
            (
                "The BYOK Free plan is limited to BYOK Connections and does not include "
                "Platform Catalog models. Use a BYOK Connection in API Connections or "
                "upgrade to a paid plan."
            ),
            cost,
            KeySource.PLATFORM,
        )
    if slug == PlanSlug.TRIAL:
        if not billing_service.trial_active(user, now):
            return (
                False,
                (
                    "Your trial has ended. Connect your own API key in API Connections (BYOK) "
                    "or contact an administrator to upgrade."
                ),
                cost,
                KeySource.PLATFORM,
            )
        if model.tier == ModelTier.PRO:
            return False, "Pro models are not available during the trial.", cost, KeySource.PLATFORM
    elif model.tier == ModelTier.PRO and plan is not None and not plan.allow_pro_tier:
        return False, "Your plan does not include Pro models.", cost, KeySource.PLATFORM
    return True, "", cost, KeySource.PLATFORM
