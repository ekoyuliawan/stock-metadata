"""A success response means the request's writes are committed, observed over HTTP."""

import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from email.message import EmailMessage
from typing import Self

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import Connection, event
from sqlalchemy.exc import OperationalError

from tests.conftest import register_contributor

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture
async def client(test_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    # Like a real server, answer 500 instead of raising the app's error into the test.
    transport = httpx.ASGITransport(app=test_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        yield http


@contextmanager
def failing_commits(app: FastAPI) -> Iterator[None]:
    """Make the database refuse every commit, as a full disk or a lost connection would."""

    def _refuse(_conn: Connection) -> None:
        raise OperationalError("COMMIT", None, sqlite3.OperationalError("disk I/O error"))

    engine = app.state.container.engine.sync_engine
    event.listen(engine, "commit", _refuse)
    try:
        yield
    finally:
        event.remove(engine, "commit", _refuse)


async def test_temporary_preview_is_not_reported_created_when_the_commit_fails(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    headers = await register_contributor(client, email="up@test.example", username="up_u")
    with failing_commits(test_app):
        res = await client.post("/api/v1/assets", headers={**headers, "X-Original-Filename": "mug.png"}, content=PNG)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "internal_error"


async def test_registration_signs_nobody_in_when_the_commit_fails(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    account = {"email": "lost@test.example", "username": "lost_u", "password": "StrongPassword123!"}
    with failing_commits(test_app):
        res = await client.post("/api/v1/auth/register", json=account)
    assert res.status_code == 500
    assert "set-cookie" not in res.headers

    login = await client.post(
        "/api/v1/auth/login", json={"identifier": account["email"], "password": account["password"]}
    )
    assert login.status_code == 401


class _FakeSmtp:
    """Boundary double for smtplib.SMTP that keeps the messages it is asked to send."""

    sent: list[EmailMessage]

    def __init__(self, _host: str, _port: int, *, timeout: float) -> None:
        self.timeout = timeout

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def starttls(self, *, context: object) -> None:
        return None

    def send_message(self, msg: EmailMessage) -> None:
        self.sent.append(msg)


@pytest.fixture
def mailbox(test_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> list[EmailMessage]:
    sent: list[EmailMessage] = []
    monkeypatch.setattr(_FakeSmtp, "sent", sent, raising=False)
    monkeypatch.setattr("smtplib.SMTP", _FakeSmtp)
    monkeypatch.setattr(test_app.state.container.settings, "smtp_host", "smtp.test.example")
    return sent


async def test_reset_email_is_sent_only_once_its_link_is_saved(
    test_app: FastAPI, client: httpx.AsyncClient, mailbox: list[EmailMessage]
) -> None:
    await register_contributor(client, email="reset@test.example", username="reset_u")
    with failing_commits(test_app):
        res = await client.post("/api/v1/auth/forgot-password", json={"email": "reset@test.example"})
    # The answer says nothing about this address, so it goes out before anything is saved (DATA-4).
    assert res.status_code == 200
    assert mailbox == []

    res = await client.post("/api/v1/auth/forgot-password", json={"email": "reset@test.example"})
    assert res.status_code == 200
    assert len(mailbox) == 1
    token = mailbox[0].get_content().strip().rsplit("token=", 1)[1]
    res = await client.post(
        "/api/v1/auth/reset-password", json={"token": token, "password": "EvenStronger456!"}
    )
    assert res.status_code == 200, res.text


async def test_readiness_reports_degraded_when_the_database_connection_drops(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    def _drop(*_args: object) -> None:
        # aiosqlite's wording for a lost connection, which SQLAlchemy treats as a disconnect.
        raise sqlite3.OperationalError("no active connection")

    engine = test_app.state.container.engine.sync_engine
    event.listen(engine, "do_execute", _drop)
    try:
        res = await client.get("/readyz")
    finally:
        event.remove(engine, "do_execute", _drop)
    assert res.status_code == 503
    assert res.json() == {"status": "degraded", "db": False, "storage": True, "redis": True, "worker": True}
