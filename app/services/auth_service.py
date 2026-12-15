"""Registration, login, sessions and password reset."""

import asyncio
import smtplib
import uuid
from dataclasses import dataclass
from datetime import timedelta
from email.message import EmailMessage

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import AuthError, ConflictError, DomainValidationError, ForbiddenError
from app.core.logging import get_logger
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    generate_token,
    hash_password,
    sha256_hex,
    verify_password,
)
from app.db.base import utcnow
from app.db.session import flush_or_conflict
from app.models import User, UserSession
from app.models.enums import CreditReason, PlanSlug, UserRole
from app.repositories import credit_repo, provider_repo, user_repo
from app.schemas.auth import CreditTransactionOut, UserProfile
from app.services import billing_service
from app.services.turnstile_service import TurnstileService

log = get_logger("auth")
_DUMMY_HASH = hash_password("dummy-password-for-timing")


@dataclass
class LoginResult:
    user: User
    session_token: str
    session_id: uuid.UUID
    access_token: str
    refresh_token: str
    expires_in: int


async def register(session: AsyncSession, settings: Settings, email: str, username: str, password: str) -> User:
    if await user_repo.get_user_by_email(session, email):
        raise ConflictError("Email is already registered.")
    if await user_repo.username_taken(session, username):
        raise ConflictError("Username is already taken.")
    cfg = await provider_repo.get_settings_row(session)
    plan = await user_repo.get_plan_by_slug(session, PlanSlug.TRIAL)
    user = User(
        email=email.lower(),
        username=username,
        password_hash=hash_password(password),
        role=UserRole.MEMBER,
        plan_id=plan.id if plan else None,
        credit_balance=0,
        trial_expires_at=billing_service.trial_expiry(cfg),
    )
    session.add(user)
    await flush_or_conflict(session, "Email or username is already registered.")
    if cfg.trial_credits > 0:
        await credit_repo.grant(session, user.id, cfg.trial_credits, CreditReason.TRIAL_GRANT, note="Trial credits")
    await session.refresh(user)
    return user


async def _issue_session(
    session: AsyncSession, settings: Settings, user: User, ip: str | None, user_agent: str | None
) -> LoginResult:
    raw = generate_token(32)
    row = await user_repo.create_session(
        session, user.id, sha256_hex(raw), utcnow() + timedelta(hours=settings.session_expire_hours), ip, user_agent
    )
    return LoginResult(
        user=user,
        session_token=raw,
        session_id=row.id,
        access_token=create_access_token(str(user.id), settings, sid=str(row.id)),
        refresh_token=create_refresh_token(str(user.id), str(row.id), settings),
        expires_in=settings.access_token_expire_minutes * 60,
    )


async def login(
    session: AsyncSession, settings: Settings, identifier: str, password: str, ip: str | None, user_agent: str | None
) -> LoginResult:
    user = await user_repo.get_user_by_identifier(session, identifier)
    if user is None:
        verify_password(password, _DUMMY_HASH)
        raise AuthError("Invalid credentials.")
    if not verify_password(password, user.password_hash):
        raise AuthError("Invalid credentials.")
    if not user.is_active:
        raise ForbiddenError("This account is disabled.")
    user.last_login_at = utcnow()
    return await _issue_session(session, settings, user, ip, user_agent)


async def _valid_session(session: AsyncSession, row: UserSession | None) -> UserSession:
    if row is None or row.revoked_at is not None or row.expires_at <= utcnow():
        raise AuthError("Session expired. Please sign in again.")
    return row


async def _active_user(session: AsyncSession, user_id: uuid.UUID) -> User:
    user = await user_repo.get_user(session, user_id)
    if user is None or not user.is_active:
        raise AuthError("Account not available.")
    return user


async def user_from_session_token(session: AsyncSession, raw_token: str) -> User:
    row = await _valid_session(session, await user_repo.get_session_by_hash(session, sha256_hex(raw_token)))
    return await _active_user(session, row.user_id)


async def user_from_access_token(session: AsyncSession, settings: Settings, token: str) -> User:
    payload = decode_token(token, "access", settings)
    sid = payload.get("sid")
    if sid:
        await _valid_session(session, await user_repo.get_session_by_id(session, uuid.UUID(str(sid))))
    return await _active_user(session, uuid.UUID(str(payload["sub"])))


async def refresh(session: AsyncSession, settings: Settings, refresh_token: str) -> LoginResult:
    payload = decode_token(refresh_token, "refresh", settings)
    row = await _valid_session(session, await user_repo.get_session_by_id(session, uuid.UUID(str(payload["sid"]))))
    user = await _active_user(session, row.user_id)
    return LoginResult(
        user=user,
        session_token="",
        session_id=row.id,
        access_token=create_access_token(str(user.id), settings, sid=str(row.id)),
        refresh_token=refresh_token,
        expires_in=settings.access_token_expire_minutes * 60,
    )


async def logout(
    session: AsyncSession, *, session_token: str | None = None, session_id: uuid.UUID | None = None
) -> None:
    row: UserSession | None = None
    if session_token:
        row = await user_repo.get_session_by_hash(session, sha256_hex(session_token))
    elif session_id:
        row = await user_repo.get_session_by_id(session, session_id)
    if row is not None and row.revoked_at is None:
        await user_repo.revoke_session(session, row)


async def _send_email(settings: Settings, to: str, subject: str, body: str) -> None:
    if not settings.smtp_host:
        log.warning("email_not_sent_smtp_disabled", subject=subject)
        return

    def _send() -> None:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = settings.smtp_from, to, subject
        msg.set_content(body)
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20) as smtp:
            smtp.starttls()
            if settings.smtp_user:
                smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(msg)

    await asyncio.to_thread(_send)


async def request_password_reset(session: AsyncSession, settings: Settings, email: str) -> None:
    """Always succeeds silently to avoid account enumeration."""
    user = await user_repo.get_user_by_email(session, email)
    if user is None or not user.is_active:
        return
    raw = generate_token(32)
    await user_repo.create_reset_token(session, user.id, sha256_hex(raw), utcnow() + timedelta(hours=1))
    link = f"{settings.app_url.rstrip('/')}/reset-password?token={raw}"
    await _send_email(settings, user.email, "Reset your password", f"Open this link within 1 hour:\n{link}")


async def confirm_password_reset(session: AsyncSession, token: str, new_password: str) -> None:
    row = await user_repo.get_reset_token(session, sha256_hex(token))
    if row is None or row.used_at is not None or row.expires_at <= utcnow():
        raise DomainValidationError("Reset link is invalid or has expired.")
    user = await _active_user(session, row.user_id)
    user.password_hash = hash_password(new_password)
    row.used_at = utcnow()
    await user_repo.revoke_all_sessions(session, user.id)


async def verify_auth_turnstile(
    session: AsyncSession,
    turnstile: TurnstileService,
    token: str | None,
    ip: str | None,
    identity: str,
) -> None:
    cfg = await provider_repo.get_settings_row(session)
    await turnstile.verify(session, cfg, token, ip, identity=identity)


async def get_user_profile(session: AsyncSession, user: User) -> UserProfile:
    plan = await user_repo.get_plan(session, user.plan_id)
    out = UserProfile.model_validate(user)
    out.plan_slug = plan.slug if plan else ""
    out.trial_active = billing_service.trial_active(user)
    return out


async def list_credit_transactions(
    session: AsyncSession, user_id: uuid.UUID, limit: int = 100
) -> list[CreditTransactionOut]:
    rows = await credit_repo.list_transactions(session, user_id, limit=limit)
    return [CreditTransactionOut.model_validate(r) for r in rows]
