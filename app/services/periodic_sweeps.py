"""Periodic sweeps: which run when in each runtime mode, isolated from one another (ADR-0002)."""

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.db.session import commit_with_retry
from app.models.enums import LogCategory
from app.repositories import log_repo
from app.services import admin_service, billing_service
from app.services.batch_lifecycle import BatchLifecycle
from app.services.temporary_previews import TemporaryPreviews
from app.services.worker_watch import WorkerWatch

log = get_logger("sweeps")


@dataclass(frozen=True, slots=True)
class Sweep:
    """One periodic sweep. Local Mode always runs it at startup, then on its own interval."""

    name: str
    task_name: str
    """Taskiq task name. Queued messages refer to it, so keep it stable across deploys."""
    work: Callable[[PeriodicSweeps], Awaitable[int]]
    cron: str | None
    """When the Production Mode scheduler sends it to the worker; None for one it never sends."""
    local_every: timedelta = timedelta(0)
    """Local Mode interval since the last success; zero means every watchdog tick."""
    local_startup_work: Callable[[PeriodicSweeps], Awaitable[int]] | None = None
    """Replaces `work` at Local Mode startup."""
    in_production_web: bool = False
    """Also runs in a Production Mode web process, at startup and on every tick."""
    at_worker_startup: bool = False


class PeriodicSweeps:
    """Runs the sweeps in `SWEEPS`. A failing sweep never stops the next one or its caller."""

    def __init__(
        self,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        previews: TemporaryPreviews,
        batches: BatchLifecycle,
        watch: WorkerWatch,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._production = settings.task_queue_backend == "taskiq"
        self._sf = session_factory
        self._previews = previews
        self._batches = batches
        self._watch = watch
        self._clock = clock
        self._last_success: dict[str, float] = {}
        # Sweeps whose current run of failures is already in the Admin log.
        self._reported: set[str] = set()

    async def run_web_startup(self) -> None:
        for sweep in self._web_sweeps():
            startup_work = None if self._production else sweep.local_startup_work
            await self._run(sweep, startup_work or sweep.work)

    async def run_due(self) -> None:
        """One watchdog tick."""
        for sweep in self._web_sweeps():
            if self._is_due(sweep):
                await self._run(sweep, sweep.work)

    async def run_worker_startup(self) -> None:
        for sweep in SWEEPS:
            if sweep.at_worker_startup:
                await self._run(sweep, sweep.work)
        await self._watch.record_beat()

    async def run(self, task_name: str) -> int:
        """Run one sweep now in the worker, returning how much it handled (0 when it failed)."""
        sweep = next(s for s in SWEEPS if s.task_name == task_name)
        count = await self._run(sweep, sweep.work)
        # A failed sweep counts too: the worker is alive, and the failure has its own log row.
        await self._watch.record_beat()
        return count

    def _web_sweeps(self) -> list[Sweep]:
        return [s for s in SWEEPS if s.in_production_web or not self._production]

    def _is_due(self, sweep: Sweep) -> bool:
        last = self._last_success.get(sweep.name)
        return last is None or self._clock() - last >= sweep.local_every.total_seconds()

    async def _run(self, sweep: Sweep, work: Callable[[PeriodicSweeps], Awaitable[int]]) -> int:
        try:
            count = await work(self)
        except Exception as exc:
            await self._report_failure(sweep, exc)
            return 0
        self._last_success[sweep.name] = self._clock()
        self._reported.discard(sweep.name)
        return count

    async def _report_failure(self, sweep: Sweep, exc: Exception) -> None:
        log.warning("periodic_sweep_failed", sweep=sweep.name, error=type(exc).__name__, exc_info=exc)
        if sweep.name in self._reported:
            return
        # Never the exception text: it can carry SQL parameters.
        details: dict[str, str | int] = {"sweep": sweep.name, "error": type(exc).__name__}
        if isinstance(exc, billing_service.SubscriptionRenewalError):
            details |= {"renewed": exc.renewed, "failed": exc.failed}
        try:
            async with self._sf() as session:
                await log_repo.add_log(
                    session, LogCategory.SYSTEM, f"Periodic sweep failed: {sweep.name}", details=details
                )
                await commit_with_retry(session)
        except Exception as write_exc:
            log.warning("periodic_sweep_log_write_failed", sweep=sweep.name, error=type(write_exc).__name__)
            return
        self._reported.add(sweep.name)

    async def _check_worker(self) -> int:
        await self._watch.check()
        return 0

    async def _recover_stale(self) -> int:
        return await self._batches.recover_stale()

    async def _recover_all_inflight(self) -> int:
        # At Local Mode startup nothing else can still be processing an Item.
        return await self._batches.recover_stale(fail_all_inflight=True)

    async def _expire_temporary_previews(self) -> int:
        async with self._sf() as session:
            count = await self._previews.expire(session)
        if count:
            log.info("temporary_previews_expired", count=count)
        return count

    async def _renew_subscriptions(self) -> int:
        return await billing_service.renew_due_subscriptions(self._sf)

    async def _prune_records(self) -> int:
        async with self._sf() as session:
            counts = await admin_service.housekeep_records(session)
            await commit_with_retry(session)
        total = counts["auth_records"] + counts["logs"]
        if total:
            log.info("db_housekeeping_completed", **counts)
        return total


# When several run together they run in this order.
SWEEPS: tuple[Sweep, ...] = (
    Sweep(
        "recovery",
        "recover_stale_jobs",
        PeriodicSweeps._recover_stale,
        cron="*/5 * * * *",
        local_startup_work=PeriodicSweeps._recover_all_inflight,
        in_production_web=True,
        at_worker_startup=True,
    ),
    Sweep("expiry", "cleanup_expired_assets", PeriodicSweeps._expire_temporary_previews, cron="*/15 * * * *"),
    Sweep("subscription_renewal", "renew_due_subscriptions", PeriodicSweeps._renew_subscriptions, cron="0 * * * *"),
    Sweep(
        "record_pruning",
        "prune_expired_records",
        PeriodicSweeps._prune_records,
        cron="15 3 * * *",
        local_every=timedelta(hours=24),
    ),
    Sweep("worker_watch", "check_worker", PeriodicSweeps._check_worker, cron=None, in_production_web=True),
)
