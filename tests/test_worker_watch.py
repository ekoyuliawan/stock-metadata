"""Noticing a stopped worker or scheduler: the heartbeat, the alarm and `/readyz` (#80)."""

import os
import smtplib
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import select

from app.models import SystemErrorLog, User
from app.models.enums import LogCategory, UserRole
from app.repositories import log_repo
from app.services.worker_watch import (
    InMemoryWorkerHeartbeat,
    RedisWorkerHeartbeat,
    WorkerHeartbeat,
    WorkerWatch,
)
from tests.conftest import ADMIN_EMAIL, register_contributor

SECOND_ADMIN = "second@test.example"
INACTIVE_ADMIN = "gone@test.example"
CONTRIBUTOR = "painter@test.example"
OUTAGE = (
    "The worker has not finished any scheduled work for 12 minutes. Check the worker and scheduler containers."
)
RECOVERED = "The worker is finishing scheduled work again."


@pytest.fixture(params=["memory", "redis"])
async def heartbeat(request: pytest.FixtureRequest) -> AsyncIterator[WorkerHeartbeat]:
    if request.param == "memory":
        yield InMemoryWorkerHeartbeat()
        return
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("needs Redis: scripts/check.py redis tests/test_worker_watch.py")
    redis = Redis.from_url(url)
    try:
        await redis.delete("worker:alive", "worker:outage_reported")
        yield RedisWorkerHeartbeat(redis)
    finally:
        await redis.aclose()


async def test_the_worker_is_alive_after_a_beat(heartbeat: WorkerHeartbeat) -> None:
    await heartbeat.beat()
    assert await heartbeat.is_alive()


async def test_an_outage_is_reported_once_until_it_is_cleared(heartbeat: WorkerHeartbeat) -> None:
    assert not await heartbeat.clear_outage_reported()
    assert await heartbeat.mark_outage_reported()
    assert not await heartbeat.mark_outage_reported()
    assert await heartbeat.clear_outage_reported()
    assert await heartbeat.mark_outage_reported()


async def test_a_beat_in_redis_expires_after_12_minutes() -> None:
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("needs Redis: scripts/check.py redis tests/test_worker_watch.py")
    redis = Redis.from_url(url)
    try:
        await redis.delete("worker:alive")
        beats = RedisWorkerHeartbeat(redis)
        assert not await beats.is_alive()
        await beats.beat()
        assert 715 < await redis.ttl("worker:alive") <= 720
    finally:
        await redis.aclose()


class _Heartbeat(InMemoryWorkerHeartbeat):
    """A heartbeat the test can stop."""

    def __init__(self) -> None:
        super().__init__()
        self.alive = False

    async def is_alive(self) -> bool:
        return self.alive


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Mail:
    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.sent: list[tuple[str, str]] = []
        self.rows_at_send: list[int] = []
        self.failing: set[str] = set()

    async def send(self, to: str, subject: str, body: str) -> None:
        self.rows_at_send.append(len(await _rows(self.app)))
        if to in self.failing:
            raise smtplib.SMTPRecipientsRefused({to: (550, body.encode())})
        self.sent.append((to, body))


async def _rows(app: FastAPI) -> list[SystemErrorLog]:
    """The system rows of the Admin log, oldest first."""
    async with app.state.container.session_factory() as session:
        rows, _total = await log_repo.list_logs(session, category=LogCategory.SYSTEM)
        return rows[::-1]


async def _messages(app: FastAPI) -> list[str]:
    return [row.message for row in await _rows(app)]


@pytest.fixture
async def accounts(test_app: FastAPI) -> None:
    """Beside the bootstrap Admin: a second one, an inactive one and a Contributor."""
    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for email, username in ((SECOND_ADMIN, "second"), (INACTIVE_ADMIN, "gone"), (CONTRIBUTOR, "painter")):
            await register_contributor(client, email=email, username=username)
    async with test_app.state.container.session_factory() as session:
        for email, active in ((SECOND_ADMIN, True), (INACTIVE_ADMIN, False)):
            user = await session.scalar(select(User).where(User.email == email))
            assert user is not None
            user.role, user.is_active = UserRole.ADMIN, active
        await session.commit()


def _watch(app: FastAPI, heartbeat: WorkerHeartbeat, clock: _Clock, mail: _Mail, *, smtp: bool = True) -> WorkerWatch:
    container = app.state.container
    settings = container.settings.model_copy(
        update={"smtp_host": "smtp.test.example" if smtp else "", "app_url": "https://stock.test.example"}
    )
    return WorkerWatch(heartbeat, container.session_factory, settings, mail, clock=clock)


async def test_no_alarm_in_the_first_12_minutes(test_app: FastAPI, accounts: None) -> None:
    clock, mail = _Clock(), _Mail(test_app)
    watch = _watch(test_app, _Heartbeat(), clock, mail)

    await watch.check()
    clock.now += 12 * 60 - 1
    await watch.check()

    assert await _rows(test_app) == []
    assert mail.sent == []


async def test_one_outage_gives_one_row_and_one_email_per_active_admin(
    test_app: FastAPI, accounts: None
) -> None:
    clock, mail, heartbeat = _Clock(), _Mail(test_app), _Heartbeat()
    watch = _watch(test_app, heartbeat, clock, mail)

    clock.now += 12 * 60
    await watch.check()
    await watch.check()
    # A restarted web process shares the heartbeat, so it stays quiet too.
    restarted = _watch(test_app, heartbeat, clock, mail)
    clock.now += 12 * 60
    await restarted.check()

    assert await _messages(test_app) == [OUTAGE]
    assert sorted(to for to, _ in mail.sent) == [ADMIN_EMAIL, SECOND_ADMIN]
    assert all(OUTAGE in body and "https://stock.test.example" in body for _, body in mail.sent)
    # The row is committed before the first email leaves.
    assert mail.rows_at_send == [1, 1]


async def test_the_return_is_logged_once_without_email_and_the_next_outage_reports_again(
    test_app: FastAPI, accounts: None
) -> None:
    clock, mail, heartbeat = _Clock(), _Mail(test_app), _Heartbeat()
    watch = _watch(test_app, heartbeat, clock, mail)
    clock.now += 12 * 60
    await watch.check()

    heartbeat.alive = True
    await watch.check()
    await watch.check()
    assert await _messages(test_app) == [OUTAGE, RECOVERED]
    assert len(mail.sent) == 2

    heartbeat.alive = False
    await watch.check()
    assert await _messages(test_app) == [OUTAGE, RECOVERED, OUTAGE]
    assert len(mail.sent) == 4


async def test_without_smtp_only_the_row_is_written(test_app: FastAPI, accounts: None) -> None:
    clock, mail = _Clock(), _Mail(test_app)
    watch = _watch(test_app, _Heartbeat(), clock, mail, smtp=False)

    clock.now += 12 * 60
    await watch.check()

    assert await _messages(test_app) == [OUTAGE]
    assert mail.sent == []


async def test_a_failed_email_is_logged_by_class_and_does_not_repeat_the_alarm(
    test_app: FastAPI, accounts: None
) -> None:
    clock, mail = _Clock(), _Mail(test_app)
    mail.failing = {ADMIN_EMAIL}
    watch = _watch(test_app, _Heartbeat(), clock, mail)

    clock.now += 12 * 60
    await watch.check()
    await watch.check()

    # One Admin's failure does not keep the email from the next one.
    assert [to for to, _ in mail.sent] == [SECOND_ADMIN]
    rows = await _rows(test_app)
    assert [row.message for row in rows] == [OUTAGE, "Worker alarm email could not be sent."]
    assert rows[1].details == {"error": "SMTPRecipientsRefused"}


async def test_an_alarm_that_cannot_be_logged_is_tried_again(
    test_app: FastAPI, accounts: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock, mail, heartbeat = _Clock(), _Mail(test_app), _Heartbeat()
    watch = _watch(test_app, heartbeat, clock, mail)
    clock.now += 12 * 60

    with monkeypatch.context() as patch:
        patch.setattr(log_repo, "add_log", AsyncMock(side_effect=RuntimeError("log table locked")))
        with pytest.raises(RuntimeError):
            await watch.check()
    assert mail.sent == []

    await watch.check()
    assert await _messages(test_app) == [OUTAGE]
    assert len(mail.sent) == 2


async def test_a_return_that_cannot_be_logged_is_tried_again(
    test_app: FastAPI, accounts: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock, heartbeat = _Clock(), _Heartbeat()
    watch = _watch(test_app, heartbeat, clock, _Mail(test_app))
    clock.now += 12 * 60
    await watch.check()
    heartbeat.alive = True

    with monkeypatch.context() as patch:
        patch.setattr(log_repo, "add_log", AsyncMock(side_effect=RuntimeError("log table locked")))
        with pytest.raises(RuntimeError):
            await watch.check()

    await watch.check()
    assert await _messages(test_app) == [OUTAGE, RECOVERED]


async def _readyz(app: FastAPI) -> tuple[int, dict[str, Any]]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get("/readyz")
    return res.status_code, res.json()


async def test_local_mode_is_ready_with_a_worker(test_app: FastAPI) -> None:
    assert await _readyz(test_app) == (
        200,
        {"status": "ready", "db": True, "storage": True, "redis": True, "worker": True},
    )


@pytest.mark.parametrize("answer", [False, ConnectionError("Redis is gone")], ids=["no beat", "unreachable"])
async def test_readiness_is_degraded_without_a_beat(
    test_app: FastAPI, monkeypatch: pytest.MonkeyPatch, answer: bool | Exception
) -> None:
    async def _is_alive() -> bool:
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(test_app.state.container.heartbeat, "is_alive", _is_alive)

    assert await _readyz(test_app) == (
        503,
        {"status": "degraded", "db": True, "storage": True, "redis": True, "worker": False},
    )
