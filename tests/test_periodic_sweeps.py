"""Behavioral tests for the periodic sweeps: schedule, failure isolation and reporting (#33)."""

import contextlib
import sqlite3
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import TaskiqEvents, TaskiqMessage, TaskiqState
from taskiq.receiver import Receiver

import app.worker.main as worker
from app.container import Container
from app.core.config import Settings
from app.db.base import utcnow
from app.main import create_app
from app.models import SystemErrorLog, UserSession
from app.models.enums import LogCategory, PlanSlug
from app.repositories import credit_repo, log_repo, user_repo
from app.services import admin_service, billing_service
from app.services.batch_lifecycle import BatchLifecycle
from app.services.periodic_sweeps import PeriodicSweeps
from app.services.temporary_previews import TemporaryPreviews
from app.services.worker_watch import (
    InMemoryWorkerHeartbeat,
    RedisWorkerHeartbeat,
    WorkerHeartbeat,
    WorkerWatch,
)
from tests.conftest import (
    bootstrap_sqlite_schema,
    build_local_file_settings,
    register_contributor,
    stop_watchdog,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _sweeps(
    container: Container,
    *,
    production: bool = False,
    session_factory: Any = None,
    clock: Callable[[], float] | None = None,
    heartbeat: WorkerHeartbeat | None = None,
) -> PeriodicSweeps:
    """A fresh PeriodicSweeps over the running app's services."""
    settings = container.settings
    if production:
        settings = settings.model_copy(update={"task_queue_backend": "taskiq"})
    factory = session_factory or container.session_factory
    return PeriodicSweeps(
        settings,
        factory,
        container.previews,
        container.batches,
        WorkerWatch(heartbeat or InMemoryWorkerHeartbeat(), factory, settings, container.mail),
        clock=clock or _Clock(),
    )


def _stub_sweeps(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    """Replace the work behind every sweep, keyed by the sweep's name."""
    stubs = {
        "recovery": AsyncMock(return_value=0),
        "expiry": AsyncMock(return_value=0),
        "subscription_renewal": AsyncMock(return_value=0),
        "record_pruning": AsyncMock(return_value={"auth_records": 0, "logs": 0}),
    }
    monkeypatch.setattr(BatchLifecycle, "recover_stale", stubs["recovery"])
    monkeypatch.setattr(TemporaryPreviews, "expire", stubs["expiry"])
    monkeypatch.setattr(billing_service, "renew_due_subscriptions", stubs["subscription_renewal"])
    monkeypatch.setattr(admin_service, "housekeep_records", stubs["record_pruning"])
    return stubs


def _await_counts(stubs: dict[str, AsyncMock]) -> dict[str, int]:
    return {name: stub.await_count for name, stub in stubs.items()}


async def _local_settings(tmp_path: Path) -> Settings:
    settings = build_local_file_settings(tmp_path / "sweeps.db", tmp_path / "transit")
    await bootstrap_sqlite_schema(settings)
    return settings


@contextlib.asynccontextmanager
async def _running_app(settings: Settings) -> AsyncIterator[FastAPI]:
    """The app after its startup sweeps, with the watchdog stopped so only the test runs sweeps."""
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        await stop_watchdog(app)
        yield app


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


async def _register_due_subscriptions(app: FastAPI, *prefixes: str) -> list[uuid.UUID]:
    """One Pro Contributor per prefix, each due for renewal; the first one is the oldest."""
    async with _client(app) as client:
        for prefix in prefixes:
            await register_contributor(client, email=f"{prefix}@test.example", username=prefix)
    ids: list[uuid.UUID] = []
    async with app.state.container.session_factory() as session:
        for age, prefix in enumerate(prefixes):
            contributor = await user_repo.get_user_by_email(session, f"{prefix}@test.example")
            assert contributor is not None
            await billing_service.activate_plan(
                session, contributor, PlanSlug.PRO, now=utcnow() - timedelta(days=40 - age)
            )
            ids.append(contributor.id)
        await session.commit()
    return ids


async def _balance_and_period_end(app: FastAPI, user_id: uuid.UUID) -> tuple[int, Any]:
    async with app.state.container.session_factory() as session:
        user = await user_repo.get_user(session, user_id)
        assert user is not None
        subscription = (await user_repo.list_subscriptions_for_user(session, user_id))[-1]
        return user.credit_balance, subscription.current_period_end


def _fail_grants_for(monkeypatch: pytest.MonkeyPatch, user_id: uuid.UUID) -> None:
    real_grant = credit_repo.grant

    async def _grant(session: AsyncSession, contributor_id: uuid.UUID, *args: Any, **kwargs: Any) -> Any:
        if contributor_id == user_id:
            raise RuntimeError("Simulated grant fault: secret SQL parameters")
        return await real_grant(session, contributor_id, *args, **kwargs)

    monkeypatch.setattr(credit_repo, "grant", _grant)


async def _add_old_and_recent_records(app: FastAPI, prefix: str) -> None:
    """One log and one login session past retention, and one of each still inside it."""
    now = utcnow()
    async with app.state.container.session_factory() as session:
        user = await user_repo.get_user_by_email(session, "admin@test.example")
        assert user is not None
        for age, label in ((timedelta(days=31), "old"), (timedelta(days=1), "recent")):
            session.add(
                SystemErrorLog(category=LogCategory.AUTH, message=f"{prefix}-{label}", created_at=now - age)
            )
            session.add(
                UserSession(
                    user_id=user.id,
                    token_hash=f"{prefix}-{label}",
                    expires_at=now - timedelta(minutes=1) if label == "old" else now + timedelta(days=1),
                )
            )
        await session.commit()


async def _remaining_records(app: FastAPI, prefix: str) -> tuple[list[str], list[str]]:
    async with app.state.container.session_factory() as session:
        logs = await session.scalars(
            select(SystemErrorLog.message).where(SystemErrorLog.message.startswith(prefix))
        )
        sessions = await session.scalars(
            select(UserSession.token_hash).where(UserSession.token_hash.startswith(prefix))
        )
        return sorted(logs.all()), sorted(sessions.all())


async def _sweep_log_rows(app: FastAPI) -> list[SystemErrorLog]:
    async with app.state.container.session_factory() as session:
        rows, _total = await log_repo.list_logs(session, category=LogCategory.SYSTEM)
        return rows


async def test_local_mode_startup_prunes_old_records_and_keeps_recent_ones(tmp_path: Path) -> None:
    settings = await _local_settings(tmp_path)
    async with _running_app(settings) as app:
        await _add_old_and_recent_records(app, "startup")

    async with _running_app(settings) as app:
        assert await _remaining_records(app, "startup") == (["startup-recent"], ["startup-recent"])


async def test_one_failing_renewal_does_not_block_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        oldest, second, third = await _register_due_subscriptions(app, "oldest", "second", "third")
        before = {uid: await _balance_and_period_end(app, uid) for uid in (oldest, second, third)}
        factory = app.state.container.session_factory

        with monkeypatch.context() as patch:
            _fail_grants_for(patch, oldest)
            with contextlib.suppress(Exception):
                await billing_service.renew_due_subscriptions(factory)

        assert await _balance_and_period_end(app, oldest) == before[oldest]
        for uid in (second, third):
            balance, period_end = await _balance_and_period_end(app, uid)
            assert balance == before[uid][0] + 500
            assert period_end > utcnow()

        assert await billing_service.renew_due_subscriptions(factory) == 1
        assert (await _balance_and_period_end(app, oldest))[0] == before[oldest][0] + 500
        for uid in (second, third):
            assert (await _balance_and_period_end(app, uid))[0] == before[uid][0] + 500


async def test_worker_starts_when_its_startup_recovery_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = (await _local_settings(tmp_path)).model_copy(update={"task_queue_backend": "taskiq"})
    stubs = _stub_sweeps(monkeypatch)
    stubs["recovery"].side_effect = RuntimeError("Simulated Recovery fault")
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    beat = AsyncMock()
    monkeypatch.setattr(RedisWorkerHeartbeat, "beat", beat)

    state = TaskiqState()
    for event in (TaskiqEvents.WORKER_STARTUP, TaskiqEvents.WORKER_SHUTDOWN):
        for handler in worker.broker.event_handlers[event]:
            await cast(Awaitable[None], handler(state))

    assert _await_counts(stubs) == {
        "recovery": 1,
        "expiry": 0,
        "subscription_renewal": 0,
        "record_pruning": 0,
    }
    # The web process may be working on an Item, so the worker only recovers stale ones.
    assert not stubs["recovery"].await_args_list[0].kwargs.get("fail_all_inflight")
    # A fresh deploy is ready at once, also when a startup sweep failed.
    assert beat.await_count == 1


async def test_pruning_retries_a_locked_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        await _add_old_and_recent_records(app, "locked")
        container = app.state.container
        real_factory = container.session_factory
        commit_attempts = 0

        @contextlib.asynccontextmanager
        async def _locked_once() -> AsyncIterator[AsyncSession]:
            async with real_factory() as session:
                real_commit = session.commit

                async def _commit() -> None:
                    nonlocal commit_attempts
                    commit_attempts += 1
                    if commit_attempts == 1:
                        raise DBAPIError("COMMIT", {}, sqlite3.OperationalError("database is locked"))
                    await real_commit()

                monkeypatch.setattr(session, "commit", _commit)
                yield session

        await _sweeps(container, session_factory=_locked_once).run("prune_expired_records")

        assert commit_attempts == 2
        assert await _remaining_records(app, "locked") == (["locked-recent"], ["locked-recent"])


TASKS = {
    "recover_stale_jobs": ("recovery", "*/5 * * * *"),
    "cleanup_expired_assets": ("expiry", "*/15 * * * *"),
    "renew_due_subscriptions": ("subscription_renewal", "0 * * * *"),
    "prune_expired_records": ("record_pruning", "15 3 * * *"),
}


async def test_scheduler_sends_each_sweep_to_the_worker_on_its_cron(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        stubs = _stub_sweeps(monkeypatch)
        monkeypatch.setitem(worker.broker.state.data, "container", app.state.container)
        receiver = Receiver(broker=worker.broker)

        for task_name, (sweep_name, cron) in TASKS.items():
            task = worker.broker.find_task(task_name)
            assert task is not None
            assert task.labels["schedule"] == [{"cron": cron}]

            before = stubs[sweep_name].await_count
            message = TaskiqMessage(task_id=task_name, task_name=task_name, labels={}, args=[], kwargs={})
            result = await receiver.run_task(task.original_func, message)
            assert not result.is_err, result.error
            assert stubs[sweep_name].await_count == before + 1
        assert sum(_await_counts(stubs).values()) == len(TASKS)
        # The web process checks on the worker, so the scheduler never sends that to the worker.
        assert worker.broker.find_task("check_worker") is None


async def test_production_web_process_only_runs_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        stubs = _stub_sweeps(monkeypatch)
        sweeps = _sweeps(app.state.container, production=True)

        await sweeps.run_web_startup()
        await sweeps.run_due()

        assert _await_counts(stubs) == {
            "recovery": 2,
            "expiry": 0,
            "subscription_renewal": 0,
            "record_pruning": 0,
        }
        # Production Mode never fails in-flight Items that another process may own.
        assert all(not call.kwargs.get("fail_all_inflight") for call in stubs["recovery"].await_args_list)


async def test_local_mode_fails_every_inflight_item_only_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        stubs = _stub_sweeps(monkeypatch)
        sweeps = _sweeps(app.state.container)

        await sweeps.run_web_startup()
        await sweeps.run_due()

        calls = [call.kwargs.get("fail_all_inflight", False) for call in stubs["recovery"].await_args_list]
        assert calls == [True, False]


async def test_local_mode_prunes_again_only_after_24_hours(tmp_path: Path) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        clock = _Clock()
        sweeps = _sweeps(app.state.container, clock=clock)
        await sweeps.run_web_startup()

        await _add_old_and_recent_records(app, "later")
        clock.now = timedelta(hours=23, minutes=59).total_seconds()
        await sweeps.run_due()
        assert await _remaining_records(app, "later") == (
            ["later-old", "later-recent"],
            ["later-old", "later-recent"],
        )

        clock.now = timedelta(hours=24).total_seconds()
        await sweeps.run_due()
        assert await _remaining_records(app, "later") == (["later-recent"], ["later-recent"])


async def test_failed_pruning_is_tried_again_on_the_next_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        stubs = _stub_sweeps(monkeypatch)
        stubs["record_pruning"].side_effect = [RuntimeError("fault"), {"auth_records": 0, "logs": 0}]
        sweeps = _sweeps(app.state.container)

        await sweeps.run_web_startup()
        await sweeps.run_due()
        await sweeps.run_due()

        assert stubs["record_pruning"].await_count == 2


@pytest.mark.parametrize("failing", ["recovery", "expiry", "subscription_renewal", "record_pruning"])
async def test_a_failing_sweep_does_not_stop_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        stubs = _stub_sweeps(monkeypatch)
        stubs[failing].side_effect = RuntimeError("fault")

        await _sweeps(app.state.container).run_web_startup()

        assert set(_await_counts(stubs).values()) == {1}


async def test_repeated_failures_log_once_until_the_sweep_succeeds_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        stubs = _stub_sweeps(monkeypatch)
        stubs["expiry"].side_effect = RuntimeError("secret SQL parameters")
        sweeps = _sweeps(app.state.container)

        await sweeps.run_due()
        await sweeps.run_due()
        rows = await _sweep_log_rows(app)
        assert [row.details for row in rows] == [{"sweep": "expiry", "error": "RuntimeError"}]
        assert "secret" not in rows[0].message

        stubs["expiry"].side_effect = None
        await sweeps.run_due()
        stubs["expiry"].side_effect = RuntimeError("fault")
        await sweeps.run_due()
        assert len(await _sweep_log_rows(app)) == 2


async def test_failed_admin_log_write_is_tried_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        stubs = _stub_sweeps(monkeypatch)
        stubs["expiry"].side_effect = RuntimeError("fault")
        sweeps = _sweeps(app.state.container)

        with monkeypatch.context() as patch:
            patch.setattr(log_repo, "add_log", AsyncMock(side_effect=RuntimeError("log table locked")))
            await sweeps.run_due()
        assert await _sweep_log_rows(app) == []

        await sweeps.run_due()
        assert len(await _sweep_log_rows(app)) == 1


async def test_renewal_failure_reports_how_many_were_renewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        oldest, _, _ = await _register_due_subscriptions(app, "oldest", "second", "third")
        _fail_grants_for(monkeypatch, oldest)

        await _sweeps(app.state.container).run("renew_due_subscriptions")

        assert [row.details for row in await _sweep_log_rows(app)] == [
            {"sweep": "subscription_renewal", "error": "SubscriptionRenewalError", "renewed": 2, "failed": 1}
        ]


@pytest.mark.parametrize("fails", [False, True], ids=["succeeds", "fails"])
async def test_a_worker_sweep_records_a_beat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        stubs = _stub_sweeps(monkeypatch)
        if fails:
            stubs["expiry"].side_effect = RuntimeError("fault")
        heartbeat = AsyncMock(spec=InMemoryWorkerHeartbeat)

        await _sweeps(app.state.container, production=True, heartbeat=heartbeat).run("cleanup_expired_assets")

        assert heartbeat.beat.await_count == 1


async def test_a_beat_that_cannot_be_recorded_does_not_fail_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        stubs = _stub_sweeps(monkeypatch)
        stubs["expiry"].return_value = 3
        heartbeat = AsyncMock(spec=InMemoryWorkerHeartbeat)
        heartbeat.beat.side_effect = ConnectionError("Redis is gone")

        sweeps = _sweeps(app.state.container, production=True, heartbeat=heartbeat)

        assert await sweeps.run("cleanup_expired_assets") == 3
        assert await _sweep_log_rows(app) == []


async def test_a_sweep_in_the_web_process_records_no_beat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        _stub_sweeps(monkeypatch)
        for production in (False, True):
            heartbeat = AsyncMock(spec=InMemoryWorkerHeartbeat)
            heartbeat.is_alive.return_value = True
            heartbeat.clear_outage_reported.return_value = False
            sweeps = _sweeps(app.state.container, production=production, heartbeat=heartbeat)

            await sweeps.run_web_startup()
            await sweeps.run_due()

            assert heartbeat.beat.await_count == 0
            # It checks on the worker at startup and on every tick.
            assert heartbeat.is_alive.await_count == 2


async def test_an_unreachable_heartbeat_is_a_failed_sweep_not_an_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running_app(await _local_settings(tmp_path)) as app:
        _stub_sweeps(monkeypatch)
        heartbeat = AsyncMock(spec=InMemoryWorkerHeartbeat)
        heartbeat.is_alive.side_effect = ConnectionError("Redis is gone")

        await _sweeps(app.state.container, production=True, heartbeat=heartbeat).run_due()

        assert heartbeat.mark_outage_reported.await_count == 0
        assert [row.details for row in await _sweep_log_rows(app)] == [
            {"sweep": "worker_watch", "error": "ConnectionError"}
        ]
