"""FastAPI dependencies: container, DB session, auth, CSRF, RBAC and rate limiting."""

from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Annotated, Any

from fastapi import Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.container import Container
from app.core.config import Settings
from app.core.exceptions import AuthError, ForbiddenError, RateLimitError
from app.core.security import generate_csrf_token, verify_csrf
from app.db.session import session_scope
from app.models import User
from app.models.enums import UserRole
from app.services import auth_service

SESSION_COOKIE = "metadata_session"
CSRF_COOKIE = "metadata_csrf"
CSRF_HEADER = "x-csrf-token"


def get_container(request: Request) -> Container:
    return request.app.state.container  # type: ignore[no-any-return]


type ContainerDep = Annotated[Container, Depends(get_container)]


async def get_db(container: ContainerDep) -> AsyncIterator[AsyncSession]:
    async for session in session_scope(container.session_factory):
        yield session


# scope="function" commits before the response is sent, so a success status means the data is saved.
type DbSession = Annotated[AsyncSession, Depends(get_db, scope="function")]


def set_auth_cookies(response: Response, settings: Settings, session_token: str) -> None:
    """Sign the browser in: the session cookie and the CSRF cookie that goes with it."""
    max_age = settings.session_expire_hours * 3600
    for key, value, httponly in (
        (SESSION_COOKIE, session_token, True),
        (CSRF_COOKIE, generate_csrf_token(), False),
    ):
        response.set_cookie(
            key=key,
            value=value,
            httponly=httponly,
            samesite="lax",
            secure=settings.cookie_secure,
            max_age=max_age,
            path="/",
        )


def client_ip(request: Request) -> str | None:
    """Resolve client IP, trusting forwarded headers only from configured proxy peers."""
    peer = request.client.host if request.client else None
    container = getattr(request.app.state, "container", None)
    trusted: set[str] = container.settings.trusted_proxy_set if container is not None else set()
    if peer is None or peer not in trusted:
        return peer
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        hops = [part.strip() for part in fwd.split(",") if part.strip()]
        for hop in reversed(hops):
            if hop not in trusted:
                return hop
        if hops:
            return hops[0]
    real_ip = request.headers.get("x-real-ip", "").strip()
    return real_ip or peer


def _bearer_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


async def get_optional_user(
    request: Request,
    session: DbSession,
    container: ContainerDep,
) -> User | None:
    bearer = _bearer_token(request)
    if bearer:
        return await auth_service.user_from_access_token(session, container.settings, bearer)
    cookie_token = request.cookies.get(SESSION_COOKIE)
    if cookie_token:
        try:
            return await auth_service.user_from_session_token(session, cookie_token)
        except AuthError:
            return None
    return None


type OptionalUser = Annotated[User | None, Depends(get_optional_user)]


async def get_current_user(
    request: Request,
    session: DbSession,
    container: ContainerDep,
) -> User:
    bearer = _bearer_token(request)
    if bearer:
        return await auth_service.user_from_access_token(session, container.settings, bearer)
    cookie_token = request.cookies.get(SESSION_COOKIE)
    if cookie_token:
        return await auth_service.user_from_session_token(session, cookie_token)
    raise AuthError("Authentication required.")


type CurrentUser = Annotated[User, Depends(get_current_user)]


async def require_csrf(request: Request) -> None:
    """Enforce double-submit CSRF check on cookie-authenticated mutating requests."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    if _bearer_token(request) is not None:
        return
    if not request.cookies.get(SESSION_COOKIE):
        return
    if not verify_csrf(request.cookies.get(CSRF_COOKIE), request.headers.get(CSRF_HEADER)):
        raise ForbiddenError("CSRF validation failed.")


async def require_admin(user: CurrentUser) -> User:
    if user.role != UserRole.ADMIN:
        raise ForbiddenError("Administrator privileges required.")
    return user


type AdminUser = Annotated[User, Depends(require_admin)]


def rate_limit(
    bucket: str, max_calls: int, window_seconds: int
) -> Callable[..., Coroutine[Any, Any, None]]:
    async def _dep(
        request: Request,
        container: ContainerDep,
    ) -> None:
        ip = client_ip(request) or "unknown"
        ok, retry_after = await container.limiter.check(
            f"{bucket}:{ip}", max_calls, window_seconds
        )
        if not ok:
            raise RateLimitError(
                f"Too many requests. Try again in {retry_after}s.",
                details={"retry_after": retry_after},
            )

    return _dep
