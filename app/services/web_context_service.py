"""View-model context builders for server-driven HTML routes (zero direct repository imports)."""

import json
from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.constants import (
    GOOGLE_LINKED_MODELS_OFF_NOTICE,
    GOOGLE_LINKED_NOTICE,
    GOOGLE_LOGIN_ERRORS,
    LEGAL_CONTACT_EMAIL,
    LEGAL_LAST_UPDATED,
    LEGAL_OPERATOR_NAME,
    REGISTRATION_CLOSED_MESSAGE,
    format_ui_label,
)
from app.domain.catalog_scope import PLATFORM_SCOPE, ByokUserScope
from app.domain.temporary_preview import clamp_preview_limit_mb
from app.models import User
from app.repositories import provider_repo
from app.services import (
    admin_service,
    auth_service,
    billing_service,
    catalog_service,
    google_login,
    preset_service,
)
from app.services.batch_lifecycle import BatchLifecycle
from app.services.catalog_service import ScopedCatalog
from app.services.turnstile_service import TurnstileService


async def base_ctx(
    request: Request,
    session: AsyncSession,
    user: User | None,
    active_nav: str,
) -> dict[str, Any]:
    plan_slug, trial_active = ("", False) if user is None else await billing_service.user_nav_summary(session, user)
    return {
        "request": request,
        "user": user,
        "plan_slug": plan_slug,
        "trial_active": trial_active,
        "active_nav": active_nav,
    }


async def auth_page_ctx(
    request: Request, session: AsyncSession, active_nav: str, *, error: str = ""
) -> dict[str, Any]:
    cfg = await admin_service.get_settings(session)
    ctx = await base_ctx(request, session, None, active_nav)
    ctx["google_enabled"] = await google_login.offered(session)
    if error in GOOGLE_LOGIN_ERRORS:
        ctx["boot_data"] = {"error": GOOGLE_LOGIN_ERRORS[error]}
    ctx["turnstile_enabled"] = cfg.turnstile_enabled
    ctx["turnstile_site_key"] = cfg.turnstile_site_key if cfg.turnstile_enabled else ""
    return ctx


async def register_page_ctx(
    request: Request, session: AsyncSession, settings: Settings, turnstile: TurnstileService
) -> dict[str, Any]:
    cfg = await admin_service.get_settings(session)
    ctx = await auth_page_ctx(request, session, "register")
    ctx["trial_credits"] = cfg.trial_credits
    ctx["trial_days"] = cfg.trial_days
    ctx["trial_credits_google_only"] = cfg.trial_credits_google_only
    ctx["registration_open"] = await auth_service.registration_open(settings, turnstile)
    ctx["registration_closed_message"] = REGISTRATION_CLOSED_MESSAGE
    return ctx


async def forgot_password_ctx(request: Request, session: AsyncSession, settings: Settings) -> dict[str, Any]:
    ctx = await base_ctx(request, session, None, "login")
    ctx["email_enabled"] = settings.email_enabled
    return ctx


def linked_notice(code: str | None) -> str:
    """The sentence for a one-time notice left by the last request."""
    notices = {"google_linked": GOOGLE_LINKED_NOTICE, "google_linked_models_off": GOOGLE_LINKED_MODELS_OFF_NOTICE}
    return notices.get(code or "", "")


async def legal_ctx(
    request: Request, session: AsyncSession, user: User | None, page: str
) -> dict[str, Any]:
    cfg = await admin_service.get_settings(session)
    ctx = await base_ctx(request, session, user, page)
    ctx.update(
        {
            "operator_name": LEGAL_OPERATOR_NAME,
            "contact_email": LEGAL_CONTACT_EMAIL,
            "last_updated": LEGAL_LAST_UPDATED,
            "trial_credits": cfg.trial_credits,
            "trial_days": cfg.trial_days,
            "trial_credits_google_only": cfg.trial_credits_google_only,
            "google_enabled": await google_login.offered(session),
        }
    )
    return ctx


async def metadata_ctx(
    request: Request, session: AsyncSession, user: User, batches: BatchLifecycle
) -> dict[str, Any]:
    cfg = await admin_service.get_settings(session)
    models = await catalog_service.models_for_user(session, user)
    presets = await preset_service.list_presets(session, user.id)
    initial_batch_id = await batches.active_batch_id(user.id)
    ctx = await base_ctx(request, session, user, "metadata")
    max_preview_mb = clamp_preview_limit_mb(cfg.max_upload_mb)
    ctx.update(
        {
            "cfg": cfg,
            "max_preview_mb": max_preview_mb,
            "turnstile_site_key": cfg.turnstile_site_key if cfg.turnstile_enabled else "",
            "boot_data": {
                "models": [m.model_dump(mode="json") for m in models],
                "presets": [p.model_dump(mode="json") for p in presets],
                "initialBatchId": initial_batch_id,
                "userCredits": user.credit_balance,
                "maxBulk": cfg.max_bulk_files,
                "maxMb": max_preview_mb,
            },
        }
    )
    return ctx


HISTORY_LIMIT = 50


async def history_ctx(
    request: Request, session: AsyncSession, user: User, batches: BatchLifecycle
) -> dict[str, Any]:
    recent = await batches.list_for_contributor(user.id, limit=HISTORY_LIMIT, with_names=True)
    entries = await billing_service.list_credit_history(session, user.id, limit=HISTORY_LIMIT)
    ctx = await base_ctx(request, session, user, "history")
    ctx["boot_data"] = {
        "balance": user.credit_balance,
        "batches": [
            batch.model_dump(
                mode="json",
                include={
                    "id",
                    "input_mode",
                    "status",
                    "total_items",
                    "completed_items",
                    "failed_items",
                    "created_at",
                    "first_item_name",
                },
            )
            for batch in recent
        ],
        "credits": [
            {
                "id": str(entry.id),
                "reason": entry.reason,
                "label": format_ui_label(entry.reason, "ledger_reason"),
                "delta": entry.delta,
                "balance_after": entry.balance_after,
                "note": entry.note,
                "created_at": entry.created_at.isoformat(),
            }
            for entry in entries
        ],
    }
    return ctx


async def connections_ctx(
    request: Request, session: AsyncSession, user: User, settings: Settings
) -> dict[str, Any]:
    ctx = await base_ctx(request, session, user, "connections")
    ctx.update(await ScopedCatalog(session, ByokUserScope(user.id)).boot_context(include_default_proxy=True))
    ctx["boot_data"]["allow_private_urls"] = settings.allow_private_byok_urls
    return ctx


async def admin_settings_ctx(
    request: Request, session: AsyncSession, user: User, settings: Settings
) -> dict[str, Any]:
    settings_out = await admin_service.get_settings(session)
    modules = await admin_service.list_prompt_modules(session)
    ctx = await base_ctx(request, session, user, "admin_settings")
    ctx["boot_data"] = {
        "registrationNeedsTurnstile": settings.registration_needs_turnstile,
        "googleRedirectUri": google_login.redirect_uri(settings),
        "settings": settings_out.model_dump(mode="json"),
        "modules": [
            {
                "id": str(m.id),
                "slug": m.slug,
                "title": m.title,
                "trigger_condition": m.trigger_condition,
                "content": m.content,
                "is_active": m.is_active,
                "sort_order": m.sort_order,
            }
            for m in modules
        ],
    }
    return ctx


async def admin_providers_ctx(request: Request, session: AsyncSession, user: User) -> dict[str, Any]:
    ctx = await base_ctx(request, session, user, "admin_providers")
    ctx.update(await ScopedCatalog(session, PLATFORM_SCOPE).boot_context())
    cfg = await provider_repo.get_settings_row(session)
    ctx["boot_data"]["tier_costs"] = {
        "lite": cfg.tier_cost_lite, "flash": cfg.tier_cost_flash, "pro": cfg.tier_cost_pro,
    }
    return ctx


async def admin_users_ctx(request: Request, session: AsyncSession, user: User) -> dict[str, Any]:
    users = await admin_service.list_users(session, limit=200)
    ctx = await base_ctx(request, session, user, "admin_users")
    ctx["boot_data"] = {
        "users": [u.model_dump(mode="json") for u in users],
        "currentUserId": str(user.id),
    }
    return ctx


async def admin_logs_ctx(
    request: Request, session: AsyncSession, user: User, category: str | None
) -> dict[str, Any]:
    logs, total = await admin_service.list_logs_out(session, category=category or None, limit=100)
    formatted_logs = [
        {
            "id": row.id,
            "category": row.category,
            "http_status": row.http_status,
            "message": row.message,
            "request_id": row.request_id,
            "created_at": row.created_at,
            "details": row.details,
            "details_json": json.dumps(row.details, indent=2, ensure_ascii=False),
        }
        for row in logs
    ]
    ctx = await base_ctx(request, session, user, "admin_logs")
    ctx.update({"logs": formatted_logs, "total": total, "category": category or ""})
    return ctx
