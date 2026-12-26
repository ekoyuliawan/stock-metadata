"""Cloudflare Turnstile verification (fail-closed) with a clearance window."""

import time

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.constants import TURNSTILE_VERIFY_URL
from app.core.exceptions import AuthError, TurnstileError
from app.core.logging import get_logger
from app.core.security import decrypt_secret
from app.db.session import commit_with_retry
from app.models import AppSettings
from app.models.enums import LogCategory
from app.repositories import log_repo, provider_repo

log = get_logger("turnstile")

CLEARANCE_SECONDS = 15 * 60
MAX_CLEARED_ENTRIES = 4096


def _has_both_keys(cfg: AppSettings) -> bool:
    return bool(cfg.turnstile_site_key and cfg.turnstile_secret_encrypted)


class TurnstileService:
    """Reads its own settings and keeps its own audit log, so callers only pass the attempt to verify."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client: httpx.AsyncClient,
        settings: Settings | None = None,
    ) -> None:
        self._sf = session_factory
        self._client = client
        self._settings = settings
        self._cleared: dict[str, float] = {}

    def _record_clearance(self, identity: str, now: float) -> None:
        if len(self._cleared) >= MAX_CLEARED_ENTRIES:
            expired = [k for k, exp in self._cleared.items() if exp <= now]
            for k in expired:
                self._cleared.pop(k, None)
            while len(self._cleared) >= MAX_CLEARED_ENTRIES:
                self._cleared.pop(next(iter(self._cleared)), None)
        self._cleared[identity] = now + CLEARANCE_SECONDS

    async def _audit(self, message: str, http_status: int) -> None:
        """Save in a separate session: the caller's is rolled back when the attempt is blocked."""
        try:
            async with self._sf() as session:
                await log_repo.add_log(session, LogCategory.TURNSTILE, message, http_status)
                await commit_with_retry(session)
        except Exception as exc:
            log.warning("turnstile_log_write_failed", error=type(exc).__name__)

    async def is_ready(self) -> bool:
        """Whether Turnstile is on and has both keys."""
        async with self._sf() as session:
            cfg = await provider_repo.get_settings_row(session)
        return cfg.turnstile_enabled and _has_both_keys(cfg)

    async def verify(self, token: str | None, ip: str | None, *, identity: str | None) -> None:
        """Return when the attempt may proceed; raise TurnstileError when it is blocked.

        A passed check clears ``identity`` for a while. With ``None`` every attempt needs its own answer.
        """
        async with self._sf() as session:
            cfg = await provider_repo.get_settings_row(session)
        if not cfg.turnstile_enabled:
            return
        if not _has_both_keys(cfg):
            await self._audit("Turnstile enabled but keys are missing (fail-closed).", 403)
            raise TurnstileError("Security check is misconfigured. Access is blocked.")
        now = time.monotonic()
        if identity is not None:
            if self._cleared.get(identity, 0.0) > now:
                return
            self._cleared.pop(identity, None)
        if not token:
            raise TurnstileError("Please complete the security check.")
        try:
            secret = decrypt_secret(cfg.turnstile_secret_encrypted, self._settings)
        except AuthError as exc:
            await self._audit(
                "Turnstile secret cannot be decrypted, ENCRYPTION_KEY may have changed (fail-closed).", 403
            )
            raise TurnstileError("Security check is misconfigured. Access is blocked.") from exc
        try:
            resp = await self._client.post(
                TURNSTILE_VERIFY_URL,
                data={"secret": secret, "response": token, "remoteip": ip or ""},
                timeout=10,
            )
            ok = bool(resp.json().get("success"))
        except (httpx.HTTPError, ValueError) as exc:
            await self._audit(f"Turnstile verification failed: {type(exc).__name__}", 502)
            raise TurnstileError("Security check could not be completed. Try again.") from exc
        if not ok:
            raise TurnstileError("Security check failed. Refresh the page and try again.")
        if identity is not None:
            self._record_clearance(identity, now)
