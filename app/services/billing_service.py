"""Plans, Trial Window, tier pricing and payment-gateway abstraction."""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import ConflictError, DomainValidationError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.session import commit_with_retry
from app.domain.billing import initial_period_end, is_subscription_renewal_eligible, next_billing_period_end
from app.domain.credit_history import CreditEntry
from app.models import AppSettings, Plan, User
from app.models.enums import CreditReason, ModelTier, PlanSlug
from app.repositories import credit_repo, user_repo

log = get_logger("billing")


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


async def list_credit_history(session: AsyncSession, user_id: uuid.UUID, *, limit: int = 50) -> list[CreditEntry]:
    return await credit_repo.list_history(session, user_id, limit=limit)


async def activate_plan(
    session: AsyncSession, user: User, plan_slug: str, *, now: datetime | None = None
) -> Plan:
    plan = await user_repo.get_plan_by_slug(session, plan_slug)
    if plan is None:
        raise DomainValidationError(f"Unknown plan: {plan_slug}")
    ref_now = now or utcnow()
    await user_repo.cancel_active_subscriptions(session, user.id, now=ref_now)
    user.plan_id = plan.id
    if plan.slug != PlanSlug.TRIAL:
        user.trial_expires_at = user.trial_expires_at if plan.slug == PlanSlug.BYOK_FREE else None
    period_end = initial_period_end(ref_now, plan_allowance=plan.monthly_credits)
    await user_repo.add_subscription(session, user.id, plan.id, current_period_end=period_end)
    if plan.monthly_credits > 0:
        await credit_repo.grant(
            session,
            user.id,
            plan.monthly_credits,
            CreditReason.PLAN_ALLOWANCE,
            note=f"Plan {plan.slug} allowance",
        )
    return plan


@dataclass(frozen=True, slots=True)
class _RenewalCandidate:
    subscription_id: uuid.UUID
    user_id: uuid.UUID
    plan_id: uuid.UUID
    expected_period_end: datetime


class SubscriptionRenewalError(RuntimeError):
    """A renewal sweep finished, but some Subscriptions could not be renewed."""

    def __init__(self, *, renewed: int, failed: int) -> None:
        super().__init__(f"{failed} subscription renewal(s) failed, {renewed} renewed")
        self.renewed = renewed
        self.failed = failed


async def _renew_subscription(
    session_factory: async_sessionmaker[AsyncSession], cand: _RenewalCandidate, ref_now: datetime
) -> bool:
    """Claim the due period and grant its allowance in one transaction."""
    next_end = next_billing_period_end(cand.expected_period_end, ref_now)
    async with session_factory() as session:
        claimed = await user_repo.advance_subscription_period_cas(
            session,
            cand.subscription_id,
            expected_period_end=cand.expected_period_end,
            next_period_end=next_end,
            now=ref_now,
        )
        if not claimed:
            return False
        plan = await user_repo.get_plan(session, cand.plan_id)
        if plan is None or not plan.is_active or plan.monthly_credits <= 0:
            await session.rollback()
            return False
        await credit_repo.grant(
            session,
            cand.user_id,
            plan.monthly_credits,
            CreditReason.PLAN_ALLOWANCE,
            note=f"Plan {plan.slug} allowance renewal",
        )
        await commit_with_retry(session)
        return True


async def renew_due_subscriptions(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
) -> int:
    ref_now = now or utcnow()
    async with session_factory() as session:
        due_rows = await user_repo.list_due_active_subscriptions(session, ref_now)
        candidates = [
            _RenewalCandidate(
                subscription_id=sub.id,
                user_id=sub.user_id,
                plan_id=sub.plan_id,
                expected_period_end=sub.current_period_end,
            )
            for sub, user, plan in due_rows
            if sub.current_period_end is not None
            and is_subscription_renewal_eligible(
                subscription_status=sub.status,
                current_period_end=sub.current_period_end,
                contributor_is_active=user.is_active,
                contributor_plan_id=user.plan_id,
                subscription_plan_id=sub.plan_id,
                plan_is_active=plan.is_active,
                plan_allowance=plan.monthly_credits,
                now=ref_now,
            )
        ]

    renewed = failed = 0
    for cand in candidates:
        try:
            if await _renew_subscription(session_factory, cand, ref_now):
                renewed += 1
        except Exception as exc:
            failed += 1
            log.warning(
                "subscription_renewal_failed",
                subscription_id=str(cand.subscription_id),
                error=type(exc).__name__,
                exc_info=exc,
            )
    if renewed:
        log.info("subscriptions_renewed", count=renewed)
    if failed:
        raise SubscriptionRenewalError(renewed=renewed, failed=failed)
    return renewed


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
