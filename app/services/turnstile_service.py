"""Cloudflare Turnstile verification (fail-closed) with a clearance window."""

import time

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.constants import TURNSTILE_VERIFY_URL
from app.core.exceptions import TurnstileError
from app.core.security import decrypt_secret
from app.models import AppSettings
from app.repositories import log_repo

CLEARANCE_SECONDS = 15 * 60
MAX_CLEARED_ENTRIES = 4096


class TurnstileService:
    def __init__(self, client: httpx.AsyncClient, settings: Settings | None = None) -> None:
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

    async def verify(
        self, session: AsyncSession, cfg: AppSettings, token: str | None, ip: str | None, identity: str
    ) -> None:
        if not cfg.turnstile_enabled:
            return
        if not cfg.turnstile_secret_encrypted or not cfg.turnstile_site_key:
            await log_repo.add_log(session, "turnstile", "Turnstile enabled but keys are missing (fail-closed).", 403)
            raise TurnstileError("Security check is misconfigured. Access is blocked.")
        now = time.monotonic()
        if self._cleared.get(identity, 0.0) > now:
            return
        self._cleared.pop(identity, None)
        if not token:
            raise TurnstileError("Please complete the security check.")
        secret = decrypt_secret(cfg.turnstile_secret_encrypted, self._settings)
        try:
            resp = await self._client.post(
                TURNSTILE_VERIFY_URL,
                data={"secret": secret, "response": token, "remoteip": ip or ""},
                timeout=10,
            )
            ok = bool(resp.json().get("success"))
        except (httpx.HTTPError, ValueError) as exc:
            await log_repo.add_log(session, "turnstile", f"Turnstile verification failed: {type(exc).__name__}", 502)
            raise TurnstileError("Security check could not be completed. Try again.") from exc
        if not ok:
            raise TurnstileError("Security check failed. Refresh the page and try again.")
        self._record_clearance(identity, now)
