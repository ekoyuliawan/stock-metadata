"""Server-driven Web UI routes (Jinja2 + Alpine)."""

import hashlib
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.api.deps import ContainerDep, DbSession, OptionalUser
from app.core.constants import UI_LABELS, format_ui_label
from app.core.exceptions import ForbiddenError
from app.models import User
from app.models.enums import UserRole
from app.services import web_context_service

APP_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = APP_DIR / "static"
TEMPLATES_DIR = APP_DIR / "templates"


def asset_version(static_dir: Path) -> str:
    """A short hash of the names and contents of the static files, for their addresses."""
    digest = hashlib.sha256()
    for path in sorted(static_dir.rglob("*")):
        if path.is_file():
            content = path.read_bytes()
            digest.update(f"{path.relative_to(static_dir).as_posix()}:{len(content)}:".encode())
            digest.update(content)
    return digest.hexdigest()[:10]


ASSET_VERSION = asset_version(STATIC_DIR)
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["ui_label"] = format_ui_label
templates.env.filters["number"] = "{:,}".format
templates.env.globals["UI_LABELS"] = UI_LABELS
templates.env.globals["ASSET_VERSION"] = ASSET_VERSION
router = APIRouter(include_in_schema=False)


def _login_redirect() -> RedirectResponse:
    return RedirectResponse(url="/login", status_code=302)


def _ensure_admin(user: User | None) -> RedirectResponse | None:
    if user is None:
        return _login_redirect()
    if user.role != UserRole.ADMIN:
        raise ForbiddenError("Administrator privileges required.")
    return None


@router.get("/login", response_class=HTMLResponse)
async def login_page(
    request: Request,
    session: DbSession,
    user: OptionalUser,
) -> Any:
    if user is not None:
        return RedirectResponse(url="/", status_code=302)
    ctx = await web_context_service.auth_page_ctx(request, session, "login")
    return templates.TemplateResponse(request, "auth/login.html", ctx)


@router.get("/register", response_class=HTMLResponse)
async def register_page(
    request: Request,
    session: DbSession,
    user: OptionalUser,
    container: ContainerDep,
) -> Any:
    if user is not None:
        return RedirectResponse(url="/", status_code=302)
    ctx = await web_context_service.register_page_ctx(request, session, container.settings, container.turnstile)
    return templates.TemplateResponse(request, "auth/register.html", ctx)


@router.get("/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(
    request: Request,
    session: DbSession,
    container: ContainerDep,
) -> HTMLResponse:
    ctx = await web_context_service.forgot_password_ctx(request, session, container.settings)
    return templates.TemplateResponse(request, "auth/forgot_password.html", ctx)


@router.get("/reset-password", response_class=HTMLResponse)
async def reset_password_page(
    request: Request,
    session: DbSession,
) -> HTMLResponse:
    ctx = await web_context_service.base_ctx(request, session, None, "login")
    return templates.TemplateResponse(request, "auth/reset_password.html", ctx)


@router.get("/privacy", response_class=HTMLResponse)
async def privacy_page(
    request: Request,
    session: DbSession,
    user: OptionalUser,
) -> HTMLResponse:
    ctx = await web_context_service.legal_ctx(request, session, user, "privacy")
    return templates.TemplateResponse(request, "legal/privacy.html", ctx)


@router.get("/terms", response_class=HTMLResponse)
async def terms_page(
    request: Request,
    session: DbSession,
    user: OptionalUser,
) -> HTMLResponse:
    ctx = await web_context_service.legal_ctx(request, session, user, "terms")
    return templates.TemplateResponse(request, "legal/terms.html", ctx)


@router.get("/", response_class=HTMLResponse)
async def metadata_workspace(
    request: Request,
    session: DbSession,
    user: OptionalUser,
    container: ContainerDep,
) -> Any:
    if user is None:
        return _login_redirect()
    ctx = await web_context_service.metadata_ctx(request, session, user, container.batches)
    return templates.TemplateResponse(request, "workspace/index.html", ctx)


@router.get("/history", response_class=HTMLResponse)
async def history_page(
    request: Request,
    session: DbSession,
    user: OptionalUser,
    container: ContainerDep,
) -> Any:
    if user is None:
        return _login_redirect()
    ctx = await web_context_service.history_ctx(request, session, user, container.batches)
    return templates.TemplateResponse(request, "workspace/history.html", ctx)


@router.get("/connections", response_class=HTMLResponse)
async def connections_page(
    request: Request,
    session: DbSession,
    user: OptionalUser,
    container: ContainerDep,
) -> Any:
    if user is None:
        return _login_redirect()
    ctx = await web_context_service.connections_ctx(request, session, user, container.settings)
    return templates.TemplateResponse(request, "workspace/connections.html", ctx)


@router.get("/admin", response_class=HTMLResponse)
async def admin_index() -> RedirectResponse:
    return RedirectResponse(url="/admin/settings", status_code=302)


@router.get("/admin/settings", response_class=HTMLResponse)
async def admin_settings_page(
    request: Request,
    session: DbSession,
    user: OptionalUser,
    container: ContainerDep,
) -> Any:
    redir = _ensure_admin(user)
    if redir is not None:
        return redir
    assert user is not None
    ctx = await web_context_service.admin_settings_ctx(request, session, user, container.settings)
    return templates.TemplateResponse(request, "admin/settings.html", ctx)


@router.get("/admin/providers", response_class=HTMLResponse)
async def admin_providers_page(
    request: Request,
    session: DbSession,
    user: OptionalUser,
) -> Any:
    redir = _ensure_admin(user)
    if redir is not None:
        return redir
    assert user is not None
    ctx = await web_context_service.admin_providers_ctx(request, session, user)
    return templates.TemplateResponse(request, "admin/providers.html", ctx)


@router.get("/admin/users", response_class=HTMLResponse)
async def admin_users_page(
    request: Request,
    session: DbSession,
    user: OptionalUser,
) -> Any:
    redir = _ensure_admin(user)
    if redir is not None:
        return redir
    assert user is not None
    ctx = await web_context_service.admin_users_ctx(request, session, user)
    return templates.TemplateResponse(request, "admin/users.html", ctx)


@router.get("/admin/logs", response_class=HTMLResponse)
async def admin_logs_page(
    request: Request,
    session: DbSession,
    user: OptionalUser,
    category: str | None = None,
) -> Any:
    redir = _ensure_admin(user)
    if redir is not None:
        return redir
    assert user is not None
    ctx = await web_context_service.admin_logs_ctx(request, session, user, category)
    return templates.TemplateResponse(request, "admin/logs.html", ctx)
