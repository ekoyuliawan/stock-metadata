"""Plan / trial / BYOK access rules, tier pricing and payment-gateway abstraction."""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, DomainValidationError
from app.db.base import utcnow
from app.models import AIModel, AIProvider, AppSettings, CreditTransaction, Plan, User
from app.models.enums import CreditReason, KeySource, ModelTier, PlanSlug, UserRole
from app.repositories import credit_repo, user_repo

PAID_PLANS = {PlanSlug.PRO, PlanSlug.AGENCY}
_UNSET = object()


@dataclass(frozen=True)
class Access:
    allowed: bool
    reason: str
    cost: int
    key_source: str  # platform | byok


def tier_cost(cfg: AppSettings, tier: str) -> int:
    costs: dict[str, int] = {
        ModelTier.LITE.value: cfg.tier_cost_lite,
        ModelTier.FLASH.value: cfg.tier_cost_flash,
        ModelTier.PRO.value: cfg.tier_cost_pro,
    }
    return costs.get(tier, cfg.tier_cost_pro)


def trial_active(user: User, now: datetime | None = None) -> bool:
    return user.trial_expires_at is not None and user.trial_expires_at > (now or utcnow())


async def user_nav_summary(session: AsyncSession, user: User) -> tuple[str, bool]:
    plan = await user_repo.get_plan(session, user.plan_id)
    return (plan.slug if plan else ""), trial_active(user)


async def list_credit_transactions(
    session: AsyncSession, user_id: uuid.UUID, *, limit: int = 50
) -> list[CreditTransaction]:
    return await credit_repo.list_transactions(session, user_id, limit=limit)


async def check_model_access(
    session: AsyncSession,
    user: User,
    cfg: AppSettings,
    model: AIModel,
    provider: AIProvider,
    *,
    plan: Plan | object | None = _UNSET,
) -> Access:
    resolved_plan = await user_repo.get_plan(session, user.plan_id) if plan is _UNSET else plan
    assert resolved_plan is None or isinstance(resolved_plan, Plan)
    slug = resolved_plan.slug if resolved_plan else PlanSlug.TRIAL
    if provider.owner_user_id is not None:
        if provider.owner_user_id != user.id:
            return Access(False, "This connection belongs to another account.", 0, KeySource.BYOK)
        ok = cfg.allow_free_byok or slug in PAID_PLANS or user.role == UserRole.ADMIN or trial_active(user)
        return Access(ok, "" if ok else "BYOK requires an active plan.", 0, KeySource.BYOK)
    cost = tier_cost(cfg, model.tier)
    if user.role == UserRole.ADMIN:
        return Access(True, "", cost, KeySource.PLATFORM)
    if slug == PlanSlug.BYOK_FREE:
        return Access(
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
        if not trial_active(user):
            return Access(
                False,
                (
                    "Your trial has ended. Connect your own API key in API Connections (BYOK) "
                    "or contact an administrator to upgrade."
                ),
                cost,
                KeySource.PLATFORM,
            )
        if model.tier == ModelTier.PRO:
            return Access(False, "Pro models are not available during the trial.", cost, KeySource.PLATFORM)
    elif model.tier == ModelTier.PRO and resolved_plan is not None and not resolved_plan.allow_pro_tier:
        return Access(False, "Your plan does not include Pro models.", cost, KeySource.PLATFORM)
    return Access(True, "", cost, KeySource.PLATFORM)


async def activate_plan(session: AsyncSession, user: User, plan_slug: str) -> Plan:
    plan = await user_repo.get_plan_by_slug(session, plan_slug)
    if plan is None:
        raise DomainValidationError(f"Unknown plan: {plan_slug}")
    user.plan_id = plan.id
    if plan.slug != PlanSlug.TRIAL:
        user.trial_expires_at = user.trial_expires_at if plan.slug == PlanSlug.BYOK_FREE else None
    await user_repo.add_subscription(session, user.id, plan.id)
    if plan.monthly_credits > 0:
        await credit_repo.grant(
            session, user.id, plan.monthly_credits, CreditReason.PURCHASE, note=f"Plan {plan.slug} credits"
        )
    return plan


def trial_expiry(cfg: AppSettings, now: datetime | None = None) -> datetime:
    return (now or utcnow()) + timedelta(days=cfg.trial_days)


class PaymentGateway(Protocol):
    name: str

    async def create_checkout(self, user_id: uuid.UUID, plan_slug: str) -> str: ...

    async def handle_webhook(self, payload: bytes, signature: str) -> None: ...


class ManualAdminPaymentGateway:
    """Placeholder gateway: plans and top-ups are granted by an administrator."""

    name = "manual"

    async def create_checkout(self, user_id: uuid.UUID, plan_slug: str) -> str:
        raise ConflictError("Online payment is not enabled yet. Please contact the administrator.")

    async def handle_webhook(self, payload: bytes, signature: str) -> None:
        raise ConflictError("No payment provider is configured.")
