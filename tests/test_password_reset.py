"""Password reset by email: what the answer reveals, when an email goes out, and how it travels."""

import asyncio
import json
import smtplib
import ssl
from collections.abc import AsyncIterator
from typing import Any, Self
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from app.models import PasswordResetToken, User
from app.services.mail import SmtpMailSender
from tests.conftest import build_test_settings, register_contributor

KNOWN = "known@test.example"
UNKNOWN = "nobody@test.example"
INACTIVE = "gone@test.example"
NEW_PASSWORD = "EvenStronger456!"


class RecordingMail:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.fail = False
        self.release: asyncio.Event | None = None

    async def send(self, to: str, subject: str, body: str) -> None:
        if self.release is not None:
            await self.release.wait()
        if self.fail:
            raise smtplib.SMTPRecipientsRefused({to: (550, body.encode())})
        self.sent.append((to, body))


@pytest.fixture
async def client(test_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=test_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        await register_contributor(http, email=KNOWN, username="known_u")
        await register_contributor(http, email=INACTIVE, username="gone_u")
        async with test_app.state.container.session_factory() as session:
            user = await session.scalar(select(User).where(User.email == INACTIVE))
            assert user is not None
            user.is_active = False
            await session.commit()
        http.cookies.clear()
        yield http


@pytest.fixture
def mail(test_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> RecordingMail:
    container = test_app.state.container
    sender = RecordingMail()
    monkeypatch.setattr(container.settings, "smtp_host", "smtp.test.example")
    monkeypatch.setattr(container, "mail", sender)
    return sender


async def forgot(client: httpx.AsyncClient, email: str) -> httpx.Response:
    return await client.post("/api/v1/auth/forgot-password", json={"email": email})


async def token_count(app: FastAPI) -> int:
    async with app.state.container.session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(PasswordResetToken)) or 0)


async def test_known_address_gets_one_link_that_resets_the_password_once(
    client: httpx.AsyncClient, mail: RecordingMail
) -> None:
    res = await forgot(client, KNOWN)
    assert res.status_code == 200
    assert res.json() == {"message": "If that email exists, a reset link has been sent."}
    assert [to for to, _ in mail.sent] == [KNOWN]
    link = urlsplit(mail.sent[0][1].split()[-1])
    # A browser keeps the fragment to itself, so the token reaches no server's access log.
    assert (link.path, link.query) == ("/reset-password", "")
    [token] = parse_qs(link.fragment)["token"]

    reset = {"token": token, "password": NEW_PASSWORD}
    assert (await client.post("/api/v1/auth/reset-password", json=reset)).status_code == 200
    login = {"identifier": KNOWN, "password": NEW_PASSWORD}
    assert (await client.post("/api/v1/auth/login", json=login)).status_code == 200
    client.cookies.clear()
    assert (await client.post("/api/v1/auth/reset-password", json=reset)).status_code == 422


async def test_unknown_and_inactive_addresses_answer_the_same_and_get_nothing(
    test_app: FastAPI, client: httpx.AsyncClient, mail: RecordingMail
) -> None:
    answers = [await forgot(client, email) for email in (UNKNOWN, INACTIVE)]
    assert mail.sent == []
    assert await token_count(test_app) == 0
    known = await forgot(client, KNOWN)
    assert {(r.status_code, r.text) for r in answers} == {(known.status_code, known.text)}


async def test_failed_send_is_invisible_to_the_requester_and_logged_without_personal_data(
    test_app: FastAPI, client: httpx.AsyncClient, mail: RecordingMail
) -> None:
    mail.fail = True
    known = await forgot(client, KNOWN)
    unknown = await forgot(client, UNKNOWN)
    assert known.status_code == unknown.status_code == 200
    assert known.text == unknown.text

    admin = {"identifier": "admin@test.example", "password": "AdminPassword123!"}
    token = (await client.post("/api/v1/auth/login", json=admin)).json()["access_token"]
    logs = await client.get(
        "/api/v1/admin/logs?category=auth", headers={"Authorization": f"Bearer {token}"}
    )
    assert logs.status_code == 200, logs.text
    assert logs.json()["total"] == 1
    row = logs.json()["items"][0]
    # Exact values: nothing else, such as the address, the link or the server's reply, can be in them.
    assert row["message"] == "Password reset email could not be sent."
    assert row["details"] == {"error": "SMTPRecipientsRefused"}


async def test_without_smtp_no_address_gets_a_token_and_the_page_has_no_form(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    known = await forgot(client, KNOWN)
    unknown = await forgot(client, UNKNOWN)
    assert (known.status_code, known.text) == (unknown.status_code, unknown.text)
    assert "has been sent" not in known.text
    assert await token_count(test_app) == 0

    page = await client.get("/forgot-password")
    assert "contact the administrator" in page.text
    assert "forgot-email" not in page.text


async def test_page_offers_the_form_when_email_is_set_up(client: httpx.AsyncClient, mail: RecordingMail) -> None:
    page = await client.get("/forgot-password")
    assert "forgot-email" in page.text
    assert "contact the administrator" not in page.text


async def test_answer_is_complete_while_the_email_is_still_being_sent(
    test_app: FastAPI, client: httpx.AsyncClient, mail: RecordingMail
) -> None:
    mail.release = asyncio.Event()
    body = json.dumps({"email": KNOWN}).encode()
    requests = [{"type": "http.request", "body": body, "more_body": False}]
    answered = asyncio.Event()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/auth/forgot-password",
        "raw_path": b"/api/v1/auth/forgot-password",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }

    async def receive() -> dict[str, Any]:
        if requests:
            return requests.pop()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(message: Any) -> None:
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            answered.set()

    call = asyncio.create_task(test_app(scope, receive, send))
    try:
        await asyncio.wait_for(answered.wait(), timeout=5)
        assert mail.sent == []
    finally:
        mail.release.set()
    await asyncio.wait_for(call, timeout=5)
    assert [to for to, _ in mail.sent] == [KNOWN]


class FakeSmtp:
    """Stands in for smtplib.SMTP and SMTP_SSL, recording the conversation instead of connecting."""

    calls: list[tuple[str, Any]]

    def __init__(self, _host: str, port: int, *, timeout: float, context: ssl.SSLContext | None = None) -> None:
        self.calls.append(("connect", context))

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def starttls(self, *, context: ssl.SSLContext | None = None) -> None:
        self.calls.append(("starttls", context))

    def login(self, user: str, _password: str) -> None:
        self.calls.append(("login", user))

    def send_message(self, _msg: object) -> None:
        self.calls.append(("send", None))


class FakeSmtpSsl(FakeSmtp):
    pass


def assert_verifies_server(context: ssl.SSLContext) -> None:
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname


async def send_through_adapter(monkeypatch: pytest.MonkeyPatch, port: int) -> list[tuple[str, Any]]:
    calls: list[tuple[str, Any]] = []
    plain = type("Plain", (FakeSmtp,), {"calls": calls})
    implicit = type("Implicit", (FakeSmtpSsl,), {"calls": calls})
    monkeypatch.setattr("smtplib.SMTP", plain)
    monkeypatch.setattr("smtplib.SMTP_SSL", implicit)
    settings = build_test_settings().model_copy(
        update={"smtp_host": "smtp.test.example", "smtp_port": port, "smtp_user": "mailer"}
    )
    await SmtpMailSender(settings).send(KNOWN, "Subject", "Body")
    return calls


async def test_starttls_checks_the_certificate_before_logging_in(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = await send_through_adapter(monkeypatch, 587)
    assert [name for name, _ in calls] == ["connect", "starttls", "login", "send"]
    assert calls[0][1] is None
    assert_verifies_server(calls[1][1])


async def test_port_465_is_encrypted_from_the_first_byte(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = await send_through_adapter(monkeypatch, 465)
    assert [name for name, _ in calls] == ["connect", "login", "send"]
    assert_verifies_server(calls[0][1])


async def test_nothing_is_sent_when_tls_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def _refuse(self: FakeSmtp, *, context: ssl.SSLContext | None = None) -> None:
        raise ssl.SSLCertVerificationError("certificate verify failed")

    monkeypatch.setattr(FakeSmtp, "starttls", _refuse)
    with pytest.raises(ssl.SSLCertVerificationError):
        await send_through_adapter(monkeypatch, 587)
