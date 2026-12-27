"""Notice when the worker or the scheduler stops finishing scheduled work (ADR-0002).

The worker records a beat after every sweep. The scheduler sends one at least every 5 minutes, so a
beat covers the scheduler, the queue and the worker together. The web process looks for it.
"""

import time
from collections.abc import Callable
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.db.session import commit_with_retry
from app.models.enums import LogCategory
from app.repositories import log_repo, user_repo
from app.services.mail import MailSender

log = get_logger("worker_watch")

BEAT_LIFETIME_SECONDS = 12 * 60
"""Survives one missed round of the 5-minute Recovery."""

OUTAGE_MESSAGE = (
    "The worker has not finished any scheduled work for 12 minutes. Check the worker and scheduler containers."
)
RECOVERED_MESSAGE = "The worker is finishing scheduled work again."

_BEAT_KEY = "worker:alive"
_REPORTED_KEY = "worker:outage_reported"


class WorkerHeartbeat(Protocol):
    async def beat(self) -> None: ...

    async def is_alive(self) -> bool: ...

    async def mark_outage_reported(self) -> bool:
        """True only for the first caller, until the mark is cleared."""
        ...

    async def clear_outage_reported(self) -> bool:
        """True if there was a mark."""
        ...


class InMemoryWorkerHeartbeat:
    """Local Mode: the worker is part of the web process, so it is always alive."""

    def __init__(self) -> None:
        self._reported = False

    async def beat(self) -> None:
        return None

    async def is_alive(self) -> bool:
        return True

    async def mark_outage_reported(self) -> bool:
        first, self._reported = not self._reported, True
        return first

    async def clear_outage_reported(self) -> bool:
        was_reported, self._reported = self._reported, False
        return was_reported


class RedisWorkerHeartbeat:
    def __init__(self, redis: Any) -> None:
        self._redis = redis

    async def beat(self) -> None:
        await self._redis.set(_BEAT_KEY, 1, ex=BEAT_LIFETIME_SECONDS)

    async def is_alive(self) -> bool:
        return bool(await self._redis.exists(_BEAT_KEY))

    async def mark_outage_reported(self) -> bool:
        return bool(await self._redis.set(_REPORTED_KEY, 1, nx=True))

    async def clear_outage_reported(self) -> bool:
        return bool(await self._redis.delete(_REPORTED_KEY))


class WorkerWatch:
    """Raises one alarm per outage, in the Admin log and by email to the active Admins."""

    def __init__(
        self,
        heartbeat: WorkerHeartbeat,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        mail: MailSender,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._heartbeat = heartbeat
        self._sf = session_factory
        self._settings = settings
        self._mail = mail
        self._clock = clock
        self._started = clock()

    async def record_beat(self) -> None:
        """Called by the worker. Never fails the work it follows."""
        try:
            await self._heartbeat.beat()
        except Exception as exc:
            log.warning("worker_beat_not_recorded", error=type(exc).__name__)

    async def check(self) -> None:
        """Called by the web process. An unreachable heartbeat raises: it says nothing about the worker."""
        if await self._heartbeat.is_alive():
            await self._report_return()
        # A deploy or a restore starts the worker together with the web process.
        elif self._clock() - self._started >= BEAT_LIFETIME_SECONDS:
            await self._report_outage()

    async def _report_outage(self) -> None:
        if not await self._heartbeat.mark_outage_reported():
            return
        try:
            async with self._sf() as session:
                await log_repo.add_log(session, LogCategory.SYSTEM, OUTAGE_MESSAGE)
                admins = await user_repo.list_active_admin_emails(session) if self._settings.email_enabled else []
                await commit_with_retry(session)
        except Exception:
            await self._heartbeat.clear_outage_reported()
            raise
        log.error("worker_outage_reported")
        for address in admins:
            await self._email(address)

    async def _report_return(self) -> None:
        if not await self._heartbeat.clear_outage_reported():
            return
        try:
            async with self._sf() as session:
                await log_repo.add_log(session, LogCategory.SYSTEM, RECOVERED_MESSAGE)
                await commit_with_retry(session)
        except Exception:
            await self._heartbeat.mark_outage_reported()
            raise
        log.info("worker_returned")

    async def _email(self, address: str) -> None:
        subject = f"{self._settings.app_name}: no scheduled work finished"
        body = f"{OUTAGE_MESSAGE}\n\n{self._settings.app_url}\n"
        try:
            await self._mail.send(address, subject, body)
        except Exception as exc:
            await self._report_email_failure(type(exc).__name__)

    async def _report_email_failure(self, error: str) -> None:
        """Record only the error class: its text can carry the address or the server's reply."""
        log.error("worker_alarm_email_failed", error=error)
        try:
            async with self._sf() as session:
                await log_repo.add_log(
                    session, LogCategory.SYSTEM, "Worker alarm email could not be sent.", details={"error": error}
                )
                await commit_with_retry(session)
        except Exception as exc:
            log.warning("worker_alarm_log_write_failed", error=type(exc).__name__)
