"""Server-driven Web UI routes (Jinja2 + Alpine)."""

import hashlib
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.api.deps import ContainerDep, DbSession, OptionalUser, client_ip, set_auth_cookies
from app.container import Container
from app.core.constants import UI_LABELS, format_ui_label
from app.core.exceptions import ForbiddenError
from app.domain.google_identity import GoogleLoginFailure
from app.models import User
from app.models.enums import UserRole
from app.services import web_context_service
from app.services.google_login import STATE_SECONDS, GoogleLoginRefused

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

GOOGLE_COOKIE = "metadata_google"
GOOGLE_COOKIE_PATH = "/auth/google"
NOTICE_COOKIE = "metadata_notice"


def _login_redirect() -> RedirectResponse:
    return RedirectResponse(url="/login", status_code=302)


def _ensure_admin(user: User | None) -> RedirectResponse | None:
    if user is None:
        return _login_redirect()
    if user.role != UserRole.ADMIN:
        raise ForbiddenError("Administrator privileges required.")
    return None


def _google_refused(failure: GoogleLoginFailure) -> RedirectResponse:
    return RedirectResponse(url=f"/login?error={failure.value}", status_code=302)


async def _within_limit(
    request: Request, container: Container, bucket: str, max_calls: int = 20, window_seconds: int = 60
) -> bool:
    ok, _ = await container.limiter.check(f"{bucket}:{client_ip(request) or 'unknown'}", max_calls, window_seconds)
    return ok


@router.get("/auth/google")
async def google_start(request: Request, container: ContainerDep) -> RedirectResponse:
    if not await _within_limit(request, container, "auth_google_start"):
        return _google_refused(GoogleLoginFailure.TOO_MANY)
    try:
        start = await container.google_login.start()
    except GoogleLoginRefused as refused:
        return _google_refused(refused.failure)
    response = RedirectResponse(url=start.url, status_code=302)
    response.set_cookie(
        GOOGLE_COOKIE,
        start.state_cookie,
        max_age=STATE_SECONDS,
        path=GOOGLE_COOKIE_PATH,
        httponly=True,
        samesite="lax",
        secure=container.settings.cookie_secure,
    )
    return response


@router.get("/auth/google/callback")
async def google_callback(
    request: Request,
    container: ContainerDep,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    if not await _within_limit(request, container, "auth_google_callback"):
        return _google_refused(GoogleLoginFailure.TOO_MANY)
    try:
        signed_in = await container.google_login.finish(
            state_cookie=request.cookies.get(GOOGLE_COOKIE),
            state=state,
            code=code,
            error=error,
            ip=client_ip(request),
            user_agent=request.headers.get("user-agent"),
            # The bucket of email registration: one address makes that many accounts an hour either way.
            may_create=lambda: _within_limit(request, container, "auth_register", 10, 3600),
        )
    except GoogleLoginRefused as refused:
        response = _google_refused(refused.failure)
    else:
        response = RedirectResponse(url="/", status_code=302)
        set_auth_cookies(response, container.settings, signed_in.session_token)
        if signed_in.linked:
            response.set_cookie(
                NOTICE_COOKIE,
                "google_linked_models_off" if signed_in.models_turned_off else "google_linked",
                max_age=60,
                httponly=True,
                samesite="lax",
                secure=container.settings.cookie_secure,
            )
    response.delete_cookie(GOOGLE_COOKIE, path=GOOGLE_COOKIE_PATH)
    return response


@router.get("/login", response_class=HTMLResponse)
async def login_page(
    request: Request,
    session: DbSession,
    user: OptionalUser,
    error: str = "",
) -> Any:
    if user is not None:
        return RedirectResponse(url="/", status_code=302)
    ctx = await web_context_service.auth_page_ctx(request, session, "login", error=error)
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
    notice = request.cookies.get(NOTICE_COOKIE)
    ctx["notice"] = web_context_service.linked_notice(notice)
    response = templates.TemplateResponse(request, "workspace/index.html", ctx)
    if notice:
        response.delete_cookie(NOTICE_COOKIE)
    return response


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
