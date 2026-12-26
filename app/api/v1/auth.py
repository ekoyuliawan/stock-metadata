"""Authentication, profile, credits ledger and public metadata configuration endpoints."""

import uuid
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response

from app.api.deps import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    ContainerDep,
    CurrentUser,
    DbSession,
    client_ip,
    rate_limit,
    require_csrf,
)
from app.container import Container
from app.core.constants import REGISTRATION_CLOSED_MESSAGE
from app.core.exceptions import AuthError, ForbiddenError
from app.core.security import decode_token, generate_csrf_token
from app.schemas.auth import (
    CreditTransactionOut,
    ForgotPasswordRequest,
    LoginRequest,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TokenResponse,
    UserProfile,
)
from app.schemas.common import MessageResponse
from app.services import auth_service, catalog_service

router = APIRouter(tags=["auth"])


def _set_auth_cookies(response: Response, container: Container, session_token: str) -> None:
    max_age = container.settings.session_expire_hours * 3600
    response.set_cookie(
        key=SESSION_COOKIE,
        value=session_token,
        httponly=True,
        samesite="lax",
        secure=container.settings.cookie_secure,
        max_age=max_age,
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE,
        value=generate_csrf_token(),
        httponly=False,
        samesite="lax",
        secure=container.settings.cookie_secure,
        max_age=max_age,
        path="/",
    )


@router.post(
    "/auth/register",
    response_model=TokenResponse,
    status_code=201,
    dependencies=[Depends(rate_limit("auth_register", 10, 3600))],
)
async def register(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    session: DbSession,
    container: ContainerDep,
) -> TokenResponse:
    if not await auth_service.registration_open(container.settings, container.turnstile):
        raise ForbiddenError(REGISTRATION_CLOSED_MESSAGE)
    ip = client_ip(request)
    await container.turnstile.verify(payload.cf_turnstile_response, ip, identity=None)
    user = await auth_service.register(
        session, container.settings, payload.email, payload.username, payload.password
    )
    res = await auth_service.login(
        session,
        container.settings,
        user.email,
        payload.password,
        ip,
        request.headers.get("user-agent"),
    )
    _set_auth_cookies(response, container, res.session_token)
    return TokenResponse(
        access_token=res.access_token,
        refresh_token=res.refresh_token,
        expires_in=res.expires_in,
    )


@router.post(
    "/auth/login",
    response_model=TokenResponse,
    dependencies=[Depends(rate_limit("auth_login", 15, 60))],
)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    session: DbSession,
    container: ContainerDep,
) -> TokenResponse:
    ip = client_ip(request)
    await container.turnstile.verify(payload.cf_turnstile_response, ip, identity=f"login:{ip}")
    res = await auth_service.login(
        session,
        container.settings,
        payload.identifier,
        payload.password,
        ip,
        request.headers.get("user-agent"),
    )
    _set_auth_cookies(response, container, res.session_token)
    return TokenResponse(
        access_token=res.access_token,
        refresh_token=res.refresh_token,
        expires_in=res.expires_in,
    )


@router.post("/auth/refresh", response_model=TokenResponse)
async def refresh_token(
    payload: RefreshRequest,
    session: DbSession,
    container: ContainerDep,
) -> TokenResponse:
    res = await auth_service.refresh(session, container.settings, payload.refresh_token)
    return TokenResponse(
        access_token=res.access_token,
        refresh_token=res.refresh_token,
        expires_in=res.expires_in,
    )


@router.post("/auth/logout", response_model=MessageResponse, dependencies=[Depends(require_csrf)])
async def logout(
    request: Request,
    response: Response,
    session: DbSession,
    container: ContainerDep,
) -> MessageResponse:
    cookie_token = request.cookies.get(SESSION_COOKIE)
    sid: uuid.UUID | None = None
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        try:
            claims = decode_token(auth[7:].strip(), "access", container.settings)
            if claims.get("sid"):
                sid = uuid.UUID(str(claims["sid"]))
        except AuthError, ValueError:
            sid = None
    await auth_service.logout(session, session_token=cookie_token, session_id=sid)
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    return MessageResponse(message="Signed out.")


@router.get("/auth/me", response_model=UserProfile)
async def me(
    user: CurrentUser,
    session: DbSession,
) -> UserProfile:
    return await auth_service.get_user_profile(session, user)


@router.post(
    "/auth/forgot-password",
    response_model=MessageResponse,
    dependencies=[Depends(rate_limit("auth_forgot", 5, 60))],
)
async def forgot_password(
    payload: ForgotPasswordRequest,
    tasks: BackgroundTasks,
    container: ContainerDep,
) -> MessageResponse:
    if not container.settings.email_enabled:
        return MessageResponse(
            message="Password reset by email is not available. Please contact the administrator."
        )
    tasks.add_task(
        auth_service.send_password_reset,
        container.session_factory,
        container.settings,
        container.mail,
        payload.email,
    )
    return MessageResponse(message="If that email exists, a reset link has been sent.")


@router.post("/auth/reset-password", response_model=MessageResponse)
async def reset_password(
    payload: ResetPasswordRequest,
    session: DbSession,
) -> MessageResponse:
    await auth_service.confirm_password_reset(session, payload.token, payload.password)
    return MessageResponse(message="Password updated. Please sign in.")


@router.get("/auth/credits/transactions", response_model=list[CreditTransactionOut])
async def credit_transactions(
    user: CurrentUser,
    session: DbSession,
) -> list[CreditTransactionOut]:
    return await auth_service.list_credit_transactions(session, user.id, limit=100)


@router.get("/config/public")
async def public_config(
    user: CurrentUser,
    session: DbSession,
) -> dict[str, Any]:
    return await catalog_service.get_public_config(session, user)
