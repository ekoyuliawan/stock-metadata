"""Admin operations: settings, prompt modules, users, logs and default connection test."""

import uuid
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.config import get_settings as get_app_settings
from app.core.default_prompts import load_default_prompts
from app.core.exceptions import ConflictError, DomainValidationError, NotFoundError
from app.core.security import encrypt_secret
from app.db.base import utcnow
from app.db.session import flush_or_conflict
from app.domain.temporary_preview import clamp_preview_limit_mb
from app.models import AppSettings, PromptModule, SystemErrorLog, User
from app.repositories import credit_repo, log_repo, provider_repo, user_repo
from app.schemas.admin import (
    AdminUserOut,
    AdminUserUpdate,
    AppSettingsOut,
    AppSettingsUpdate,
    CreditAdjustRequest,
    LogOut,
    PromptModuleIn,
    PromptModuleUpdate,
)
from app.services import billing_service
from app.services.url_guard import assert_public_url


def serialize_settings(cfg: AppSettings) -> AppSettingsOut:
    out = AppSettingsOut.model_validate(cfg)
    out.max_upload_mb = clamp_preview_limit_mb(cfg.max_upload_mb)
    out.turnstile_secret_set = bool(cfg.turnstile_secret_encrypted)
    out.google_client_secret_set = bool(cfg.google_client_secret_encrypted)
    return out


async def get_settings(session: AsyncSession) -> AppSettingsOut:
    cfg = await provider_repo.get_settings_row(session)
    return serialize_settings(cfg)


async def update_settings(
    session: AsyncSession, data: AppSettingsUpdate, settings: Settings | None = None
) -> AppSettingsOut:
    cfg = await provider_repo.get_settings_row(session)
    changes = data.model_dump(exclude_unset=True)
    secret = changes.pop("turnstile_secret", None)
    if secret is not None:
        cleaned = secret.strip()
        cfg.turnstile_secret_encrypted = encrypt_secret(cleaned, settings) if cleaned else ""
    google_secret = changes.pop("google_client_secret", None)
    if google_secret is not None:
        cleaned = google_secret.strip()
        cfg.google_client_secret_encrypted = encrypt_secret(cleaned, settings) if cleaned else ""
    if changes.get("google_client_id"):
        # Copied from Google's console, often with a space or a line break at the end.
        changes["google_client_id"] = str(changes["google_client_id"]).strip()
    if changes.get("gemini_proxy_url"):
        url = str(changes["gemini_proxy_url"]).strip().rstrip("/")
        allow_private = (settings or get_app_settings()).allow_private_byok_urls
        await assert_public_url(url, field="Gemini Proxy URL", allow_private=allow_private)
        changes["gemini_proxy_url"] = url
    for field, value in changes.items():
        setattr(cfg, field, value)
    await session.flush()
    return serialize_settings(cfg)


async def reset_prompts_to_default(session: AsyncSession, settings: Settings) -> AppSettingsOut:
    try:
        prompts = load_default_prompts(settings)
    except RuntimeError as exc:
        raise ConflictError(f"{exc}. Nothing was changed.") from exc
    if not prompts.private:  # the generic built-in text would silently replace the real prompts
        raise ConflictError("The private prompts file is missing, so nothing can be restored. Nothing was changed.")
    cfg = await provider_repo.get_settings_row(session)
    cfg.base_prompt = prompts.base_prompt
    existing = {m.slug: m for m in await provider_repo.list_modules(session)}
    for idx, mod in enumerate(prompts.modules):
        row = existing.get(mod.slug)
        if row is None:
            session.add(PromptModule(sort_order=idx, **mod.model_dump()))
        else:
            row.title = mod.title
            row.trigger_condition = mod.trigger_condition
            row.content = mod.content
            row.is_active = True
            row.sort_order = idx
    await session.flush()
    return serialize_settings(cfg)


async def list_prompt_modules(session: AsyncSession) -> list[PromptModule]:
    return await provider_repo.list_modules(session)


async def create_prompt_module(session: AsyncSession, data: PromptModuleIn) -> PromptModule:
    prompt_slug = data.slug.strip()
    if not prompt_slug:
        raise DomainValidationError("Module slug is required.")
    if await provider_repo.get_module_by_slug(session, prompt_slug) is not None:
        raise ConflictError(f"Module '{prompt_slug}' already exists.")
    payload = data.model_dump()
    payload["slug"] = prompt_slug
    mod = PromptModule(**payload)
    session.add(mod)
    await flush_or_conflict(session, f"Module '{prompt_slug}' already exists.")
    return mod


async def update_prompt_module(
    session: AsyncSession, module_id: uuid.UUID, data: PromptModuleUpdate
) -> PromptModule:
    mod = await provider_repo.get_module(session, module_id)
    if mod is None:
        raise NotFoundError("Prompt module not found.")
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(mod, field, value)
    await session.flush()
    return mod


async def delete_prompt_module(session: AsyncSession, module_id: uuid.UUID) -> None:
    mod = await provider_repo.get_module(session, module_id)
    if mod is None:
        raise NotFoundError("Prompt module not found.")
    await session.delete(mod)
    await session.flush()


async def serialize_user(session: AsyncSession, user: User, *, plan_slug: str | None = None) -> AdminUserOut:
    if plan_slug is None:
        plan = await user_repo.get_plan(session, user.plan_id)
        resolved_slug = plan.slug if plan else ""
    else:
        resolved_slug = plan_slug
    out = AdminUserOut.model_validate(user)
    out.plan_slug = resolved_slug
    return out


async def list_users(session: AsyncSession, limit: int = 200, offset: int = 0) -> list[AdminUserOut]:
    rows = await user_repo.list_users_with_plan_slugs(session, limit=limit, offset=offset)
    return [await serialize_user(session, u, plan_slug=slug) for u, slug in rows]


async def update_user(
    session: AsyncSession, user_id: uuid.UUID, data: AdminUserUpdate
) -> AdminUserOut:
    user = await user_repo.get_user(session, user_id)
    if user is None:
        raise NotFoundError("User not found.")
    if data.role is not None:
        user.role = data.role
    if data.is_active is not None:
        user.is_active = data.is_active
    if data.plan_slug is not None:
        await billing_service.activate_plan(session, user, data.plan_slug)
    await flush_or_conflict(session, "User update conflicted with an existing record.")
    return await serialize_user(session, user)


async def adjust_user_credits(
    session: AsyncSession, user_id: uuid.UUID, data: CreditAdjustRequest
) -> AdminUserOut:
    user = await user_repo.get_user(session, user_id)
    if user is None:
        raise NotFoundError("User not found.")
    await credit_repo.adjust(session, user.id, data.delta, data.note or None)
    await session.refresh(user)
    return await serialize_user(session, user)


async def list_logs(
    session: AsyncSession, category: str | None = None, limit: int = 100, offset: int = 0
) -> tuple[list[SystemErrorLog], int]:
    return await log_repo.list_logs(session, category=category, limit=limit, offset=offset)


async def list_logs_out(
    session: AsyncSession, category: str | None = None, limit: int = 100, offset: int = 0
) -> tuple[list[LogOut], int]:
    rows, total = await log_repo.list_logs(session, category=category, limit=limit, offset=offset)
    return [LogOut.model_validate(r) for r in rows], total


async def clear_logs(session: AsyncSession, category: str | None = None) -> None:
    await log_repo.clear_logs(session, category=category)


async def housekeep_records(session: AsyncSession, *, log_retention_days: int = 30) -> dict[str, int]:
    now = utcnow()
    auth_pruned = await user_repo.prune_expired_auth_records(session, now)
    logs_pruned = await log_repo.prune_old_logs(session, now - timedelta(days=log_retention_days))
    await session.flush()
    return {"auth_records": auth_pruned, "logs": logs_pruned}
