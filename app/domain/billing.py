"""Pure 30-day Plan Allowance billing period and renewal eligibility policy."""

import uuid
from datetime import datetime, timedelta
from typing import Final

from app.models.enums import SubscriptionStatus

BILLING_PERIOD_DAYS: Final[int] = 30
BILLING_PERIOD: Final[timedelta] = timedelta(days=BILLING_PERIOD_DAYS)


def initial_period_end(now: datetime, *, monthly_credits: int) -> datetime | None:
    """Return initial 30-day period end for paid Plans, or None for zero-credit Plans."""
    return now + BILLING_PERIOD if monthly_credits > 0 else None


def next_billing_period_end(current_period_end: datetime, now: datetime) -> datetime:
    """Advance period end by 30 days, resetting to now + 30 days if more than one period elapsed."""
    candidate = current_period_end + BILLING_PERIOD
    return candidate if candidate > now else now + BILLING_PERIOD


def is_subscription_renewal_eligible(
    *,
    subscription_status: str,
    current_period_end: datetime | None,
    user_is_active: bool,
    user_plan_id: uuid.UUID | None,
    subscription_plan_id: uuid.UUID,
    plan_is_active: bool,
    plan_monthly_credits: int,
    now: datetime,
) -> bool:
    """Check whether an active Subscription is due and eligible for Plan Allowance renewal."""
    return (
        subscription_status == SubscriptionStatus.ACTIVE
        and current_period_end is not None
        and current_period_end <= now
        and user_is_active
        and user_plan_id == subscription_plan_id
        and plan_is_active
        and plan_monthly_credits > 0
    )
