"""Turnstile on sign-up and sign-in: blocked attempts and the audit log an administrator sees."""

from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.services.turnstile_service import TurnstileService
from app.services.url_guard import SafeMockTransport
from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD, bearer_headers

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
