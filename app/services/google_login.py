"""Sign up and sign in with Google: the server-side authorization code flow (OpenID Connect)."""

import base64
import hashlib
import hmac
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlencode

import httpx
import jwt
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.constants import GOOGLE_AUTHORIZE_URL, GOOGLE_ISSUERS, GOOGLE_TOKEN_URL
from app.core.exceptions import AuthError, ConflictError
from app.core.logging import get_logger
from app.core.security import (
    OAUTH_STATE_TYPE,
    create_oauth_state_token,
    decode_token,
    decrypt_secret,
    generate_token,
    hash_password,
)
from app.db.base import utcnow
from app.db.session import commit_with_retry
from app.domain.catalog_scope import ByokUserScope
from app.domain.google_identity import (
    GOOGLE_PROVIDER,
    USERNAME_FALLBACK,
    GoogleIdentity,
    GoogleLoginFailure,
    username_base,
)
from app.models import AppSettings, User
from app.models.enums import LogCategory, UserRole
from app.repositories import log_repo, provider_repo, user_repo
from app.services import auth_service

log = get_logger("google_login")

CALLBACK_PATH = "/auth/google/callback"
STATE_SECONDS = 10 * 60
_ATTEMPTS = 3


class GoogleLoginRefused(Exception):
    def __init__(self, failure: GoogleLoginFailure) -> None:
        super().__init__(failure.value)
        self.failure = failure


@dataclass(frozen=True)
class GoogleStart:
    url: str
    state_cookie: str


@dataclass(frozen=True)
class GoogleSignIn:
    session_token: str
    linked: bool
    """True once: an account made with a password was just taken over by its Google identity."""
    models_turned_off: bool = False
    """The takeover found Models on in the account's own Connections, and turned them off."""


def _has_both_keys(cfg: AppSettings) -> bool:
    return bool(cfg.google_client_id and cfg.google_client_secret_encrypted)


def is_offered(cfg: AppSettings) -> bool:
    """Whether Google sign-in is on and has both keys."""
    return cfg.google_login_enabled and _has_both_keys(cfg)


async def offered(session: AsyncSession) -> bool:
    """For pages: whether to show the button."""
    return is_offered(await provider_repo.get_settings_row(session))


def redirect_uri(settings: Settings) -> str:
    return f"{settings.app_url.rstrip('/')}{CALLBACK_PATH}"


def _same(left: object, right: str) -> bool:
    return isinstance(left, str) and hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


class GoogleLoginService:
    """Opens its own sessions, so none is held while Google is being asked."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client: httpx.AsyncClient,
        settings: Settings,
    ) -> None:
        self._sf = session_factory
        self._client = client
        self._settings = settings

    async def _config(self) -> AppSettings:
        async with self._sf() as session:
            cfg = await provider_repo.get_settings_row(session)
        if not is_offered(cfg):
            raise GoogleLoginRefused(GoogleLoginFailure.OFF)
        return cfg

    async def start(self) -> GoogleStart:
        """The address to send the browser to, and the cookie that ties the answer to it."""
        cfg = await self._config()
        state, nonce, verifier = generate_token(32), generate_token(32), generate_token(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=")
        query = {
            "client_id": cfg.google_client_id,
            "redirect_uri": redirect_uri(self._settings),
            "response_type": "code",
            "scope": "openid email",
            "prompt": "select_account",
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge.decode("ascii"),
            "code_challenge_method": "S256",
        }
        cookie = create_oauth_state_token(
            {"state": state, "nonce": nonce, "verifier": verifier},
            timedelta(seconds=STATE_SECONDS),
            self._settings,
        )
        return GoogleStart(url=f"{GOOGLE_AUTHORIZE_URL}?{urlencode(query)}", state_cookie=cookie)

    async def finish(
        self,
        *,
        state_cookie: str | None,
        state: str | None,
        code: str | None,
        error: str | None,
        ip: str | None,
        user_agent: str | None,
        may_create: Callable[[], Awaitable[bool]],
    ) -> GoogleSignIn:
        """Turn Google's answer into a session. The writes are committed when this returns.

        `may_create` is asked before a new account is made.
        """
        cfg = await self._config()
        try:
            pending = decode_token(state_cookie or "", OAUTH_STATE_TYPE, self._settings)
        except AuthError as exc:
            raise GoogleLoginRefused(GoogleLoginFailure.EXPIRED) from exc
        if not _same(state, str(pending["state"])):
            raise GoogleLoginRefused(GoogleLoginFailure.EXPIRED)
        if error == "access_denied":
            raise GoogleLoginRefused(GoogleLoginFailure.CANCELED)
        if error or not code:
            raise await self._google_failed("GoogleRefused")
        identity = await self._identity(cfg, code, str(pending["verifier"]), str(pending["nonce"]))
        for _ in range(_ATTEMPTS):
            try:
                async with self._sf() as session:
                    result = await self._sign_in(session, identity, ip, user_agent, may_create)
                    await commit_with_retry(session)
                return result
            except ConflictError:
                # Another request made or linked the account meanwhile: look it up again.
                continue
        raise await self._google_failed("ConflictError")

    async def _identity(self, cfg: AppSettings, code: str, verifier: str, nonce: str) -> GoogleIdentity:
        """Exchange the code and read the ID token.

        It comes straight from Google over TLS, so its signature needs no check, but the claims do:
        https://developers.google.com/identity/openid-connect/openid-connect
        """
        try:
            secret = decrypt_secret(cfg.google_client_secret_encrypted, self._settings)
            response = await self._client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "code": code,
                    "client_id": cfg.google_client_id,
                    "client_secret": secret,
                    "redirect_uri": redirect_uri(self._settings),
                    "grant_type": "authorization_code",
                    "code_verifier": verifier,
                },
                timeout=10,
            )
            response.raise_for_status()
            claims = jwt.decode(
                str(response.json()["id_token"]),
                options={
                    "verify_signature": False,
                    "verify_exp": True,
                    "verify_aud": True,
                    "verify_iss": True,
                    "require": ["iss", "aud", "exp", "sub"],
                },
                audience=cfg.google_client_id,
                issuer=list(GOOGLE_ISSUERS),
            )
        except (AuthError, httpx.HTTPError, jwt.PyJWTError, KeyError, TypeError, ValueError) as exc:
            raise await self._google_failed(type(exc).__name__) from exc
        sub, email = claims.get("sub"), claims.get("email")
        if not (
            _same(claims.get("nonce"), nonce)
            and isinstance(sub, str)
            and 0 < len(sub) <= 255
            and isinstance(email, str)
            and 0 < email.find("@") < len(email) - 1
            and len(email) <= 255
        ):
            raise await self._google_failed("InvalidClaims")
        return GoogleIdentity(
            sub=sub,
            email=email.lower(),
            email_verified=claims.get("email_verified") in (True, "true"),
            hosted_domain=str(claims.get("hd") or ""),
        )

    async def _google_failed(self, error: str) -> GoogleLoginRefused:
        """Log only the error class: its text can carry the code, the secret or the address."""
        log.warning("google_login_failed", error=error)
        try:
            async with self._sf() as session:
                await log_repo.add_log(
                    session, LogCategory.AUTH, "Sign-in with Google failed.", 502, details={"error": error}
                )
                await commit_with_retry(session)
        except Exception as exc:
            log.warning("google_login_log_write_failed", error=type(exc).__name__)
        return GoogleLoginRefused(GoogleLoginFailure.GOOGLE)

    async def _sign_in(
        self,
        session: AsyncSession,
        identity: GoogleIdentity,
        ip: str | None,
        user_agent: str | None,
        may_create: Callable[[], Awaitable[bool]],
    ) -> GoogleSignIn:
        linked = turned_off = False
        user = await user_repo.get_user_by_oauth(session, GOOGLE_PROVIDER, identity.sub)
        if user is not None:
            _require_allowed(user)
        else:
            if not identity.email_verified:
                raise GoogleLoginRefused(GoogleLoginFailure.UNVERIFIED)
            user = await user_repo.get_user_by_email(session, identity.email)
            if user is None:
                if not await may_create():
                    raise GoogleLoginRefused(GoogleLoginFailure.TOO_MANY)
                user = await self._create(session, identity)
            else:
                _require_allowed(user)
                # The same `sub` here means another request linked it after the first lookup.
                if user.oauth_sub != identity.sub:
                    turned_off = await _link(session, user, identity)
                    linked = True
        user.last_login_at = utcnow()
        result = await auth_service.issue_session(session, self._settings, user, ip, user_agent)
        return GoogleSignIn(session_token=result.session_token, linked=linked, models_turned_off=turned_off)

    async def _create(self, session: AsyncSession, identity: GoogleIdentity) -> User:
        cfg = await provider_repo.get_settings_row(session)
        return await auth_service.create_contributor(
            session,
            cfg,
            email=identity.email,
            username=await _free_username(session, identity.email),
            password_hash=hash_password(generate_token(32)),
            trial_grant=True,
            oauth=(GOOGLE_PROVIDER, identity.sub),
        )


def _require_allowed(user: User) -> None:
    if user.role == UserRole.ADMIN:
        raise GoogleLoginRefused(GoogleLoginFailure.ADMIN)
    if not user.is_active:
        raise GoogleLoginRefused(GoogleLoginFailure.DISABLED)


async def _link(session: AsyncSession, user: User, identity: GoogleIdentity) -> bool:
    """Hand a password account to the Google identity that owns its address (ADR-0006).

    True when Models of the account's own Connections were on and are now off: whoever set the old password
    may have pointed one at an endpoint of theirs.
    """
    if user.oauth_sub is not None or not identity.google_is_authoritative:
        raise GoogleLoginRefused(GoogleLoginFailure.PASSWORD_NEEDED)
    claimed = await user_repo.link_oauth(
        session, user.id, GOOGLE_PROVIDER, identity.sub, password_hash=hash_password(generate_token(32))
    )
    if not claimed:
        raise ConflictError("The account was linked meanwhile.")
    await user_repo.revoke_all_sessions(session, user.id)
    return await provider_repo.deactivate_models(session, ByokUserScope(user.id)) > 0


async def _free_username(session: AsyncSession, email: str) -> str:
    base = username_base(email)
    for number in ("", "2", "3", "4", "5", "6", "7", "8", "9"):
        if not await user_repo.username_taken(session, f"{base}{number}"):
            return f"{base}{number}"
    for _ in range(20):
        candidate = f"{base}{secrets.randbelow(100_000)}"
        if not await user_repo.username_taken(session, candidate):
            return candidate
    return f"{USERNAME_FALLBACK}-{secrets.token_hex(8)}"
