"""User, plan, session, reset-token and context-preset persistence."""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import utcnow
from app.models import ContextPreset, PasswordResetToken, Plan, Subscription, User, UserSession
from app.models.enums import SubscriptionStatus, UserRole


async def get_user(session: AsyncSession, user_id: uuid.UUID) -> User | None:
    return await session.get(User, user_id)


async def lock_user(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Hold the account's row until commit, so its requests that need this take turns.

    Uses a write rather than FOR UPDATE, which SQLite ignores.
    """
    await session.execute(
        update(User)
        .where(User.id == user_id)
        .values(updated_at=User.updated_at)
        .execution_options(synchronize_session=False)
    )


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    return await session.scalar(select(User).where(User.email == email.lower()))


async def get_user_by_identifier(session: AsyncSession, identifier: str) -> User | None:
    ident = identifier.strip()
    return await session.scalar(
        select(User).where(or_(User.email == ident.lower(), func.lower(User.username) == ident.lower()))
    )


async def get_user_by_oauth(session: AsyncSession, provider: str, sub: str) -> User | None:
    return await session.scalar(select(User).where(User.oauth_provider == provider, User.oauth_sub == sub))


async def link_oauth(
    session: AsyncSession, user_id: uuid.UUID, provider: str, sub: str, *, password_hash: str
) -> bool:
    """Link an account that has no identity yet. False when another request linked it first."""
    claimed = await session.scalar(
        update(User)
        .where(User.id == user_id, User.oauth_sub.is_(None))
        .values(oauth_provider=provider, oauth_sub=sub, password_hash=password_hash)
        .returning(User.id)
        .execution_options(synchronize_session="fetch")
    )
    return claimed is not None


async def record_password_login(session: AsyncSession, user_id: uuid.UUID, password_hash: str) -> bool:
    """Stamp the login, only while the password that was checked is still the account's.

    The write also takes the row, so a takeover (ADR-0006) waits and then revokes the session made after it.
    """
    stamped = await session.scalar(
        update(User)
        .where(User.id == user_id, User.password_hash == password_hash)
        .values(last_login_at=utcnow())
        .returning(User.id)
        .execution_options(synchronize_session="fetch")
    )
    return stamped is not None


async def username_taken(session: AsyncSession, username: str) -> bool:
    found = await session.scalar(select(User.id).where(func.lower(User.username) == username.lower()))
    return found is not None


async def list_users(session: AsyncSession, limit: int = 200, offset: int = 0) -> list[User]:
    result = await session.scalars(select(User).order_by(User.created_at.desc()).limit(limit).offset(offset))
    return list(result.all())


async def list_users_with_plan_slugs(
    session: AsyncSession, limit: int = 200, offset: int = 0
) -> list[tuple[User, str]]:
    stmt = (
        select(User, Plan.slug)
        .outerjoin(Plan, Plan.id == User.plan_id)
        .order_by(User.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = await session.execute(stmt)
    return [(user, str(slug or "")) for user, slug in rows.all()]


async def list_active_admin_emails(session: AsyncSession) -> list[str]:
    result = await session.scalars(
        select(User.email).where(User.role == UserRole.ADMIN, User.is_active.is_(True)).order_by(User.email)
    )
    return list(result.all())


async def prune_expired_auth_records(session: AsyncSession, now: datetime) -> int:
    revoked_cutoff = now - timedelta(days=7)
    used_cutoff = now - timedelta(days=1)
    sess_res = await session.execute(
        delete(UserSession).where(
            or_(UserSession.expires_at < now, UserSession.revoked_at < revoked_cutoff)
        )
    )
    tok_res = await session.execute(
        delete(PasswordResetToken).where(
            or_(PasswordResetToken.expires_at < now, PasswordResetToken.used_at < used_cutoff)
        )
    )
    return int(sess_res.rowcount or 0) + int(tok_res.rowcount or 0)  # type: ignore[attr-defined]


async def get_plan(session: AsyncSession, plan_id: uuid.UUID | None) -> Plan | None:
    return None if plan_id is None else await session.get(Plan, plan_id)


async def get_plan_by_slug(session: AsyncSession, slug: str) -> Plan | None:
    return await session.scalar(select(Plan).where(Plan.slug == slug))


async def cancel_active_subscriptions(
    session: AsyncSession, user_id: uuid.UUID, *, now: datetime | None = None
) -> int:
    res = await session.execute(
        update(Subscription)
        .where(Subscription.user_id == user_id, Subscription.status == SubscriptionStatus.ACTIVE)
        .values(status=SubscriptionStatus.CANCELED, updated_at=now or utcnow())
        .execution_options(synchronize_session="fetch")
    )
    return int(res.rowcount or 0)  # type: ignore[attr-defined]


async def add_subscription(
    session: AsyncSession,
    user_id: uuid.UUID,
    plan_id: uuid.UUID,
    *,
    current_period_end: datetime | None = None,
) -> Subscription:
    sub = Subscription(
        user_id=user_id,
        plan_id=plan_id,
        status=SubscriptionStatus.ACTIVE,
        current_period_end=current_period_end,
    )
    session.add(sub)
    await session.flush()
    return sub


async def list_subscriptions_for_user(session: AsyncSession, user_id: uuid.UUID) -> list[Subscription]:
    result = await session.scalars(
        select(Subscription)
        .where(Subscription.user_id == user_id)
        .order_by(Subscription.created_at.asc(), Subscription.id.asc())
    )
    return list(result.all())


async def list_due_active_subscriptions(
    session: AsyncSession, now: datetime
) -> list[tuple[Subscription, User, Plan]]:
    stmt = (
        select(Subscription, User, Plan)
        .join(User, User.id == Subscription.user_id)
        .join(Plan, Plan.id == Subscription.plan_id)
        .where(
            Subscription.status == SubscriptionStatus.ACTIVE,
            Subscription.current_period_end.is_not(None),
            Subscription.current_period_end <= now,
        )
        .order_by(Subscription.current_period_end.asc(), Subscription.id.asc())
    )
    rows = await session.execute(stmt)
    return [(sub, user, plan) for sub, user, plan in rows.all()]


async def advance_subscription_period_cas(
    session: AsyncSession,
    subscription_id: uuid.UUID,
    *,
    expected_period_end: datetime,
    next_period_end: datetime,
    now: datetime | None = None,
) -> bool:
    eligible = (
        select(Plan.id)
        .select_from(User)
        .join(Plan, Plan.id == Subscription.plan_id)
        .where(
            User.id == Subscription.user_id,
            User.is_active.is_(True),
            User.plan_id == Subscription.plan_id,
            Plan.is_active.is_(True),
            Plan.monthly_credits > 0,
        )
        .exists()
    )
    claimed = await session.scalar(
        update(Subscription)
        .where(
            Subscription.id == subscription_id,
            Subscription.status == SubscriptionStatus.ACTIVE,
            Subscription.current_period_end == expected_period_end,
            eligible,
        )
        .values(
            current_period_end=next_period_end,
            updated_at=now or utcnow(),
        )
        .returning(Subscription.id)
        .execution_options(synchronize_session="fetch")
    )
    return claimed is not None


async def create_session(
    session: AsyncSession,
    user_id: uuid.UUID,
    token_hash: str,
    expires_at: datetime,
    ip: str | None,
    user_agent: str | None,
) -> UserSession:
    row = UserSession(
        user_id=user_id,
        token_hash=token_hash,
        expires_at=expires_at,
        ip_address=ip,
        user_agent=(user_agent or "")[:255] or None,
    )
    session.add(row)
    await session.flush()
    return row


async def get_session_by_hash(session: AsyncSession, token_hash: str) -> UserSession | None:
    return await session.scalar(select(UserSession).where(UserSession.token_hash == token_hash))


async def get_session_by_id(session: AsyncSession, session_id: uuid.UUID) -> UserSession | None:
    return await session.get(UserSession, session_id)


async def revoke_session(session: AsyncSession, row: UserSession) -> None:
    row.revoked_at = utcnow()
    await session.flush()


async def revoke_all_sessions(session: AsyncSession, user_id: uuid.UUID) -> None:
    await session.execute(
        update(UserSession)
        .where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )


async def create_reset_token(
    session: AsyncSession, user_id: uuid.UUID, token_hash: str, expires_at: datetime
) -> PasswordResetToken:
    row = PasswordResetToken(user_id=user_id, token_hash=token_hash, expires_at=expires_at)
    session.add(row)
    await session.flush()
    return row


async def get_reset_token(session: AsyncSession, token_hash: str) -> PasswordResetToken | None:
    return await session.scalar(select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash))


async def list_presets(session: AsyncSession, user_id: uuid.UUID) -> list[ContextPreset]:
    result = await session.scalars(
        select(ContextPreset).where(ContextPreset.user_id == user_id).order_by(ContextPreset.name)
    )
    return list(result.all())


async def get_preset_by_name(
    session: AsyncSession, user_id: uuid.UUID, name: str, *, exclude_id: uuid.UUID | None = None
) -> ContextPreset | None:
    stmt = select(ContextPreset).where(ContextPreset.user_id == user_id, ContextPreset.name == name)
    if exclude_id is not None:
        stmt = stmt.where(ContextPreset.id != exclude_id)
    return await session.scalar(stmt)


async def get_preset(session: AsyncSession, user_id: uuid.UUID, preset_id: uuid.UUID) -> ContextPreset | None:
    return await session.scalar(
        select(ContextPreset).where(ContextPreset.user_id == user_id, ContextPreset.id == preset_id)
    )


async def create_preset(session: AsyncSession, user_id: uuid.UUID, name: str, content: str) -> ContextPreset:
    row = ContextPreset(user_id=user_id, name=name, content=content)
    session.add(row)
    await session.flush()
    return row


async def delete_preset(session: AsyncSession, row: ContextPreset) -> None:
    await session.delete(row)
    await session.flush()
