"""Turnstile on sign-up and sign-in: blocked attempts, closed registration and the audit log."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.core.rate_limit import SlidingWindowLimiter
from app.main import create_app
from app.services.turnstile_service import TurnstileService
from app.services.url_guard import SafeMockTransport
from tests.conftest import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    bearer_headers,
    build_local_file_settings,
    database_url_for,
    register_contributor,
    reset_schema,
)

CLOSED = "Registration is not open yet. Please try again later."
KEYS = {"turnstile_site_key": "site-key", "turnstile_secret": "secret-key"}

LOGIN = ("/api/v1/auth/login", {"identifier": "someone@test.example", "password": "StrongPassword123!"})
REGISTER = (
    "/api/v1/auth/register",
    {"email": "new@test.example", "username": "new_u", "password": "StrongPassword123!"},
)


@pytest.fixture
async def client(test_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://testserver"
    ) as http:
        yield http


async def _enable_turnstile(client: httpx.AsyncClient, **keys: str) -> dict[str, str]:
    """Turn the check on as the administrator, returning headers that keep working while it is on."""
    res = await client.post("/api/v1/auth/login", json={"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
    assert res.status_code == 200, res.text
    admin = bearer_headers(res.json()["access_token"])
    client.cookies.clear()
    res = await client.put("/api/v1/admin/settings", headers=admin, json={"turnstile_enabled": True, **keys})
    assert res.status_code == 200, res.text
    return admin


async def _audit_log(client: httpx.AsyncClient, admin: dict[str, str]) -> list[tuple[int, str]]:
    res = await client.get("/api/v1/admin/logs", headers=admin, params={"category": "turnstile"})
    assert res.status_code == 200, res.text
    return [(row["http_status"], row["message"]) for row in res.json()["items"]]


@pytest.mark.parametrize(("path", "body"), [LOGIN, REGISTER], ids=["login", "register"])
async def test_missing_turnstile_keys_block_the_attempt_and_leave_an_audit_log(
    client: httpx.AsyncClient, path: str, body: dict[str, Any]
) -> None:
    admin = await _enable_turnstile(client)
    res = await client.post(path, json=body)
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "turnstile_failed"
    assert await _audit_log(client, admin) == [(403, "Turnstile enabled but keys are missing (fail-closed).")]


async def test_a_turnstile_secret_that_no_longer_decrypts_is_audited_as_misconfigured(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    admin = await _enable_turnstile(client, turnstile_site_key="site-key", turnstile_secret="secret-key")
    container = test_app.state.container
    changed = container.settings.model_copy(update={"encryption_key": "another-encrypt-key-at-least-32-chars!!"})
    container.turnstile = TurnstileService(container.session_factory, container.http, changed)
    res = await client.post(LOGIN[0], json={**LOGIN[1], "cf_turnstile_response": "token"})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "turnstile_failed"
    assert await _audit_log(client, admin) == [
        (403, "Turnstile secret cannot be decrypted, ENCRYPTION_KEY may have changed (fail-closed).")
    ]


def _unreachable(_request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused")


def _rejected(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"success": False, "error-codes": ["invalid-input-response"]})


@pytest.mark.parametrize(
    ("cloudflare", "expected_log"),
    [
        (_unreachable, [(502, "Turnstile verification failed: ConnectError")]),
        # An ordinary rejection stays out of the log so that bots cannot flood it.
        (_rejected, []),
    ],
    ids=["unreachable", "rejected"],
)
async def test_only_a_check_that_could_not_run_is_logged(
    test_app: FastAPI,
    client: httpx.AsyncClient,
    cloudflare: Callable[[httpx.Request], httpx.Response],
    expected_log: list[tuple[int, str]],
) -> None:
    admin = await _enable_turnstile(client, turnstile_site_key="site-key", turnstile_secret="secret-key")
    container = test_app.state.container
    async with httpx.AsyncClient(transport=SafeMockTransport(httpx.MockTransport(cloudflare))) as cloudflare_http:
        container.turnstile = TurnstileService(container.session_factory, cloudflare_http, container.settings)
        res = await client.post(LOGIN[0], json={**LOGIN[1], "cf_turnstile_response": "token"})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "turnstile_failed"
    assert await _audit_log(client, admin) == expected_log


@asynccontextmanager
async def _production(tmp_path: Path, **overrides: Any) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    """A Production Mode app. HTTPS, because its session cookies are Secure."""
    settings = build_local_file_settings(tmp_path / "prod.db", tmp_path / "transit").model_copy(
        update={
            "app_env": "production",
            "cookie_secure": True,
            "database_url": database_url_for(tmp_path / "prod.db"),
            **overrides,
        }
    )
    await reset_schema(settings)
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as http,
    ):
        yield app, http


@pytest.fixture
async def production(tmp_path: Path) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    async with _production(tmp_path) as running:
        yield running


@asynccontextmanager
async def _cloudflare_accepts(app: FastAPI) -> AsyncIterator[None]:
    container = app.state.container

    def accept(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=SafeMockTransport(httpx.MockTransport(accept))) as cloudflare_http:
        container.turnstile = TurnstileService(container.session_factory, cloudflare_http, container.settings)
        yield


def _account(name: str, **extra: str) -> dict[str, str]:
    return {"email": f"{name}@test.example", "username": name, "password": "StrongPassword123!", **extra}


async def _admin_status(client: httpx.AsyncClient, **login: str) -> int:
    body = {"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD, **login}
    res = await client.post("/api/v1/auth/login", json=body)
    client.cookies.clear()
    return res.status_code


@pytest.mark.parametrize(
    "setup",
    [None, {}, {"turnstile_site_key": "site-key"}, {"turnstile_secret": "secret-key"}],
    ids=["off", "no-keys", "no-secret", "no-site-key"],
)
async def test_production_registration_is_closed_until_turnstile_works(
    production: tuple[FastAPI, httpx.AsyncClient], setup: dict[str, str] | None
) -> None:
    _, client = production
    if setup is not None:
        await _enable_turnstile(client, **setup)
    res = await client.post(REGISTER[0], json=_account("closed", cf_turnstile_response="token"))
    assert res.status_code == 403
    assert res.json()["error"]["message"] == CLOSED
    # No account was created, and an existing address gets the very same answer.
    res = await client.post("/api/v1/auth/login", json={"identifier": "closed", "password": "StrongPassword123!"})
    assert res.status_code != 200
    res = await client.post(REGISTER[0], json={**_account("other"), "email": ADMIN_EMAIL})
    assert (res.status_code, res.json()["error"]["message"]) == (403, CLOSED)
    page = await client.get("/register")
    assert CLOSED in page.text
    assert '@submit.prevent="submit"' not in page.text


async def test_the_admin_can_sign_in_while_registration_is_closed(
    production: tuple[FastAPI, httpx.AsyncClient],
) -> None:
    _, client = production
    assert await _admin_status(client) == 200


async def test_each_production_registration_needs_its_own_solved_check(
    production: tuple[FastAPI, httpx.AsyncClient],
) -> None:
    app, client = production
    await _enable_turnstile(client, **KEYS)
    async with _cloudflare_accepts(app):
        page = await client.get("/register")
        assert '@submit.prevent="submit"' in page.text
        assert CLOSED not in page.text
        res = await client.post(REGISTER[0], json=_account("first", cf_turnstile_response="token-1"))
        assert res.status_code == 201, res.text
        client.cookies.clear()
        res = await client.post(REGISTER[0], json=_account("second"))
        assert res.status_code == 403
        assert res.json()["error"]["code"] == "turnstile_failed"
        res = await client.post(REGISTER[0], json=_account("second", cf_turnstile_response="token-2"))
        assert res.status_code == 201, res.text


async def test_sign_in_keeps_its_clearance_and_does_not_lend_it_to_registration(
    production: tuple[FastAPI, httpx.AsyncClient],
) -> None:
    app, client = production
    await _enable_turnstile(client, **KEYS)
    async with _cloudflare_accepts(app):
        assert await _admin_status(client, cf_turnstile_response="token") == 200
        assert await _admin_status(client) == 200
        res = await client.post(REGISTER[0], json=_account("borrower"))
        assert res.status_code == 403


async def test_the_override_opens_production_registration_without_keys(tmp_path: Path) -> None:
    async with _production(tmp_path, allow_registration_without_turnstile=True) as (_, client):
        await register_contributor(client, email="ci@test.example", username="ci_user")


async def test_local_mode_registers_without_turnstile(client: httpx.AsyncClient) -> None:
    await register_contributor(client, email="local@test.example", username="local_user")


async def test_one_address_can_register_ten_times_an_hour(client: httpx.AsyncClient) -> None:
    for n in range(10):
        await register_contributor(client, email=f"bulk{n}@test.example", username=f"bulk{n}")
        client.cookies.clear()
    res = await client.post(REGISTER[0], json=_account("eleventh"))
    assert res.status_code == 429
    # An hour, not a minute: the wait left is far longer than sixty seconds.
    assert res.json()["error"]["details"]["retry_after"] > 3000


@pytest.mark.parametrize(("override", "warned"), [(True, True), (False, False)])
async def test_startup_warns_when_production_registration_skips_turnstile(
    tmp_path: Path, override: bool, warned: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    async with _production(tmp_path, allow_registration_without_turnstile=override):
        assert ("registration_without_turnstile_allowed" in capsys.readouterr().out) is warned


async def test_a_busy_sign_in_limit_does_not_forget_the_hourly_registration_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1000.0
    monkeypatch.setattr("app.core.rate_limit.time.monotonic", lambda: now)
    limiter = SlidingWindowLimiter(max_keys=2)
    assert await limiter.check("auth_register:a", 1, 3600) == (True, 0)
    assert (await limiter.check("auth_login:b", 1, 60))[0]
    now += 120
    # The map is full: only the sign-in entry is older than its own window.
    assert (await limiter.check("auth_login:c", 1, 60))[0]
    assert not (await limiter.check("auth_register:a", 1, 3600))[0]
