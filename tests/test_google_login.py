"""Sign up and sign in with Google, with Google itself replaced by a mock transport."""

import asyncio
import json
import re
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import GOOGLE_LOGIN_ERRORS
from app.core.security import hash_password
from app.models import CreditTransaction, User
from app.models.enums import UserRole
from app.repositories import provider_repo, user_repo
from app.services.google_login import GoogleLoginService
from app.services.url_guard import SafeMockTransport
from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD, bearer_headers, register_contributor

CLIENT_ID = "client-id.apps.googleusercontent.com"
CLIENT_SECRET = "google-client-secret-for-tests"
KEYS = {"google_login_enabled": True, "google_client_id": CLIENT_ID, "google_client_secret": CLIENT_SECRET}
PASSWORD = "StrongPassword123!"
# Google signs ID tokens with its own key; the app does not check a signature that came straight from Google.
SIGNING_KEY = "a-key-the-app-never-sees-and-never-checks"


class FakeGoogle:
    """The token endpoint. It answers each code with the identity set for it."""

    def __init__(self) -> None:
        self.people: dict[str, dict[str, Any]] = {}
        self.requests: list[dict[str, str]] = []
        self.failure: str = ""
        self.gate: asyncio.Barrier | None = None

    async def handle(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://oauth2.googleapis.com/token"
        form = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        self.requests.append(form)
        if self.gate is not None:
            await self.gate.wait()
        if self.failure == "unreachable":
            raise httpx.ConnectError("connection refused")
        if self.failure == "refused":
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "secret details"})
        if self.failure == "garbage":
            return httpx.Response(200, text="<html>not json</html>")
        claims = self.people[form["code"]]
        return httpx.Response(200, json={"id_token": jwt.encode(claims, SIGNING_KEY), "access_token": "unused"})


@pytest.fixture
def google() -> FakeGoogle:
    return FakeGoogle()


def _browser(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


@pytest.fixture
async def client(test_app: FastAPI, google: FakeGoogle) -> AsyncIterator[httpx.AsyncClient]:
    container = test_app.state.container
    transport = SafeMockTransport(httpx.MockTransport(google.handle))
    async with httpx.AsyncClient(transport=transport) as google_http:
        container.google_login = GoogleLoginService(container.session_factory, google_http, container.settings)
        async with _browser(test_app) as browser:
            yield browser


async def _admin(client: httpx.AsyncClient) -> dict[str, str]:
    res = await client.post("/api/v1/auth/login", json={"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
    assert res.status_code == 200, res.text
    client.cookies.clear()
    return bearer_headers(res.json()["access_token"])


async def _settings(client: httpx.AsyncClient, **changes: Any) -> dict[str, Any]:
    res = await client.put("/api/v1/admin/settings", headers=await _admin(client), json=changes)
    assert res.status_code == 200, res.text
    out: dict[str, Any] = res.json()
    return out


async def _turn_on(client: httpx.AsyncClient, **changes: Any) -> None:
    await _settings(client, **{**KEYS, "trial_credits_google_only": True, **changes})


async def _start(browser: httpx.AsyncClient) -> dict[str, str]:
    res = await browser.get("/auth/google")
    assert res.status_code == 302, res.text
    address = urlsplit(res.headers["location"])
    assert f"{address.scheme}://{address.netloc}{address.path}" == "https://accounts.google.com/o/oauth2/v2/auth"
    return {key: values[0] for key, values in parse_qs(address.query).items()}


def _claims(asked_nonce: str, **changes: Any) -> dict[str, Any]:
    claims: dict[str, Any] = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "exp": 4_000_000_000,
        "sub": "1001",
        "email": "rina.putri@gmail.com",
        "email_verified": True,
        "nonce": asked_nonce,
    }
    claims.update(changes)
    return {key: value for key, value in claims.items() if value is not None}


async def _sign_in(
    browser: httpx.AsyncClient, google: FakeGoogle, code: str = "code-1", **changes: Any
) -> httpx.Response:
    """Press the button, come back from Google as the person `changes` describes."""
    asked = await _start(browser)
    google.people[code] = _claims(asked["nonce"], **changes)
    return await browser.get("/auth/google/callback", params={"code": code, "state": asked["state"]})


async def _me(browser: httpx.AsyncClient) -> dict[str, Any]:
    res = await browser.get("/api/v1/auth/me")
    assert res.status_code == 200, res.text
    out: dict[str, Any] = res.json()
    return out


def _refused(res: httpx.Response, code: str) -> None:
    assert res.status_code == 302, res.text
    assert res.headers["location"] == f"/login?error={code}"
    assert "metadata_session" not in res.cookies


async def _count_users(app: FastAPI) -> int:
    async with app.state.container.session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(User)) or 0)


async def _user(app: FastAPI, email: str) -> User:
    async with app.state.container.session_factory() as session:
        user: User | None = await session.scalar(select(User).where(User.email == email))
        assert user is not None
        return user


async def _register(app: FastAPI, email: str, username: str) -> tuple[httpx.AsyncClient, dict[str, str]]:
    """An account made with email and password, and the browser that is signed in to it."""
    browser = _browser(app)
    await register_contributor(browser, email=email, username=username, password=PASSWORD)
    res = await browser.post("/api/v1/auth/login", json={"identifier": email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    return browser, bearer_headers(res.json()["access_token"])


async def _password_works(app: FastAPI, email: str) -> bool:
    async with _browser(app) as browser:
        res = await browser.post("/api/v1/auth/login", json={"identifier": email, "password": PASSWORD})
    return res.status_code == 200


async def test_the_button_sends_the_browser_to_google_with_a_guarded_request(
    client: httpx.AsyncClient,
) -> None:
    await _turn_on(client)
    res = await client.get("/auth/google")
    asked = {k: v[0] for k, v in parse_qs(urlsplit(res.headers["location"]).query).items()}
    assert asked["client_id"] == CLIENT_ID
    assert asked["redirect_uri"] == "http://localhost:8000/auth/google/callback"
    assert asked["response_type"] == "code"
    assert asked["scope"] == "openid email"
    assert asked["prompt"] == "select_account"
    assert asked["code_challenge_method"] == "S256"
    assert len(asked["state"]) >= 32 and len(asked["nonce"]) >= 32 and len(asked["code_challenge"]) == 43
    cookie = res.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "Path=/auth/google" in cookie and "Max-Age=600" in cookie


async def test_a_new_person_gets_an_account_the_trial_credits_and_a_session(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    before = await _count_users(test_app)

    res = await _sign_in(client, google)

    assert (res.status_code, res.headers["location"]) == (302, "/")
    me = await _me(client)
    assert (me["email"], me["username"], me["credit_balance"]) == ("rina.putri@gmail.com", "rina.putri", 20)
    assert me["plan_slug"] == "trial" and me["trial_active"]
    assert await _count_users(test_app) == before + 1
    sent = google.requests[0]
    assert (sent["client_secret"], sent["grant_type"]) == (CLIENT_SECRET, "authorization_code")
    assert sent["redirect_uri"] == "http://localhost:8000/auth/google/callback"
    assert 43 <= len(sent["code_verifier"]) <= 128
    # The one-time cookie of this attempt is gone.
    assert "metadata_google" not in client.cookies


async def test_the_second_visit_signs_in_to_the_same_account_without_a_second_grant(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    await _sign_in(client, google)
    first = await _me(client)
    client.cookies.clear()

    # A later change of the Google email changes nothing here.
    await _sign_in(client, google, "code-2", email="renamed@gmail.com")

    again = await _me(client)
    assert (again["id"], again["email"], again["credit_balance"]) == (first["id"], first["email"], 20)
    async with test_app.state.container.session_factory() as session:
        grants = await session.scalar(
            select(func.count()).select_from(CreditTransaction).where(CreditTransaction.reason == "trial_grant")
        )
    assert grants == 1


@pytest.mark.parametrize(
    ("email", "extra"),
    [("owner@gmail.com", {}), ("owner@studio.example", {"hd": "studio.example"})],
    ids=["gmail", "workspace"],
)
async def test_an_address_google_answers_for_takes_over_the_account_and_ends_the_password(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle, email: str, extra: dict[str, str]
) -> None:
    await _turn_on(client, trial_credits_google_only=False)
    old_browser, old_token = await _register(test_app, email, "owner")

    res = await _sign_in(client, google, email=email.upper(), **extra)

    assert res.headers["location"] == "/"
    me = await _me(client)
    # The same account: its name and Credits stay, and linking grants nothing.
    assert (me["username"], me["credit_balance"]) == ("owner", 20)
    assert not await _password_works(test_app, email)
    assert (await old_browser.get("/api/v1/auth/me")).status_code == 401
    assert (await old_browser.get("/api/v1/auth/me", headers=old_token)).status_code == 401
    await old_browser.aclose()

    first = await client.get("/")
    assert "Your account now uses Google." in first.text
    assert "Your account now uses Google." not in (await client.get("/")).text


async def test_another_address_is_refused_and_nothing_changes(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    old_browser, _ = await _register(test_app, "owner@company.example", "owner")

    _refused(await _sign_in(client, google, email="owner@company.example"), "password_needed")

    assert await _password_works(test_app, "owner@company.example")
    assert (await old_browser.get("/api/v1/auth/me")).status_code == 200
    assert (await _user(test_app, "owner@company.example")).oauth_sub is None
    await old_browser.aclose()


async def test_an_account_linked_to_another_google_identity_is_refused(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    await _sign_in(client, google)
    client.cookies.clear()

    _refused(await _sign_in(client, google, "code-2", sub="2002"), "password_needed")

    assert (await _user(test_app, "rina.putri@gmail.com")).oauth_sub == "1001"


async def _make_admin(app: FastAPI, email: str) -> None:
    async with app.state.container.session_factory() as session:
        user = await session.scalar(select(User).where(User.email == email))
        assert user is not None
        user.role = UserRole.ADMIN
        await session.commit()


async def _disable(app: FastAPI, email: str) -> None:
    async with app.state.container.session_factory() as session:
        user = await session.scalar(select(User).where(User.email == email))
        assert user is not None
        user.is_active = False
        await session.commit()


@pytest.mark.parametrize(
    ("change", "code"), [(_make_admin, "admin"), (_disable, "disabled")], ids=["admin", "disabled"]
)
@pytest.mark.parametrize("linked", [False, True], ids=["by-email", "already-linked"])
async def test_an_admin_and_a_disabled_account_cannot_come_in_through_google(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle, change: Any, code: str, linked: bool
) -> None:
    await _turn_on(client)
    email = "rina.putri@gmail.com"
    if linked:
        await _sign_in(client, google)
        client.cookies.clear()
    else:
        browser, _ = await _register(test_app, email, "rina")
        await browser.aclose()
    await change(test_app, email)

    _refused(await _sign_in(client, google, "code-2"), code)

    assert (await _user(test_app, email)).oauth_sub == ("1001" if linked else None)


@pytest.mark.parametrize("verified", [False, None, "false"], ids=["false", "missing", "text"])
async def test_an_unverified_email_gets_no_account(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle, verified: object
) -> None:
    await _turn_on(client)
    before = await _count_users(test_app)

    _refused(await _sign_in(client, google, email_verified=verified), "unverified")

    assert await _count_users(test_app) == before


@pytest.mark.parametrize(
    "claims",
    [
        {"nonce": "another-nonce"},
        {"nonce": None},
        {"aud": "another-client"},
        {"iss": "https://accounts.evil.example"},
        {"exp": 1},
        {"exp": None},
        {"sub": None},
        {"sub": ""},
        {"email": None},
        {"email": "not-an-address"},
    ],
    ids=["nonce", "no-nonce", "aud", "iss", "expired", "no-exp", "no-sub", "empty-sub", "no-email", "bad-email"],
)
async def test_an_id_token_that_does_not_fit_this_attempt_is_refused(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle, claims: dict[str, Any]
) -> None:
    await _turn_on(client)
    before = await _count_users(test_app)

    _refused(await _sign_in(client, google, **claims), "google")

    assert await _count_users(test_app) == before


async def test_the_short_issuer_name_is_accepted(client: httpx.AsyncClient, google: FakeGoogle) -> None:
    await _turn_on(client)
    res = await _sign_in(client, google, iss="accounts.google.com")
    assert res.headers["location"] == "/"


@pytest.mark.parametrize("failure", ["unreachable", "refused", "garbage"])
async def test_a_failure_at_google_is_logged_with_its_class_only(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle, failure: str
) -> None:
    await _turn_on(client)
    google.failure = failure
    before = await _count_users(test_app)

    _refused(await _sign_in(client, google), "google")

    assert await _count_users(test_app) == before
    res = await client.get("/api/v1/admin/logs", headers=await _admin(client), params={"category": "auth"})
    [row] = res.json()["items"]
    assert row["message"] == "Sign-in with Google failed."
    assert list(row["details"]) == ["error"]
    for hidden in (CLIENT_SECRET, "secret details", "rina.putri", "code-1"):
        assert hidden not in res.text


async def test_canceling_at_google_creates_nothing(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    asked = await _start(client)
    res = await client.get("/auth/google/callback", params={"error": "access_denied", "state": asked["state"]})
    _refused(res, "canceled")
    assert google.requests == []


@pytest.mark.parametrize("state", [None, "another-state", "ключ"], ids=["missing", "wrong", "not-ascii"])
async def test_a_state_that_does_not_match_this_browser_is_refused(
    client: httpx.AsyncClient, google: FakeGoogle, state: str | None
) -> None:
    await _turn_on(client)
    await _start(client)
    params = {"code": "code-1"} if state is None else {"code": "code-1", "state": state}

    _refused(await client.get("/auth/google/callback", params=params), "expired")

    assert google.requests == []


async def test_a_callback_without_its_cookie_is_refused(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    asked = await _start(client)
    async with _browser(test_app) as other:
        res = await other.get("/auth/google/callback", params={"code": "code-1", "state": asked["state"]})
    _refused(res, "expired")
    assert google.requests == []


async def test_the_button_does_nothing_until_google_sign_in_is_on_with_both_keys(
    client: httpx.AsyncClient,
) -> None:
    for changes in (
        {},
        {"google_login_enabled": True},
        {"google_client_id": CLIENT_ID},
        {"google_client_secret": CLIENT_SECRET, "google_login_enabled": False},
    ):
        await _settings(client, **changes)
        _refused(await client.get("/auth/google"), "off")
        _refused(await client.get("/auth/google/callback", params={"code": "c", "state": "s"}), "off")
        assert "Continue with Google" not in (await client.get("/login")).text
    await _turn_on(client)
    for page in ("/login", "/register"):
        assert 'href="/auth/google"' in (await client.get(page)).text


async def test_too_many_attempts_are_redirected_not_answered_in_json(client: httpx.AsyncClient) -> None:
    await _turn_on(client)
    for _ in range(20):
        await client.get("/auth/google")
    _refused(await client.get("/auth/google"), "too_many")
    for _ in range(20):
        await client.get("/auth/google/callback")
    _refused(await client.get("/auth/google/callback"), "too_many")


async def test_the_sign_in_page_shows_only_the_sentences_it_knows(client: httpx.AsyncClient) -> None:
    for code, sentence in GOOGLE_LOGIN_ERRORS.items():
        html = (await client.get("/login", params={"error": code})).text
        assert _boot(html) == {"error": sentence}
    html = (await client.get("/login", params={"error": "<script>alert('planted')</script>"})).text
    assert "planted" not in html and 'id="auth-boot"' not in html


def _boot(html: str) -> dict[str, str]:
    match = re.search(r'<script id="auth-boot" type="application/json">(.*?)</script>', html, re.DOTALL)
    assert match
    out: dict[str, str] = json.loads(match.group(1))
    return out


@pytest.mark.parametrize(
    ("email", "username"),
    [
        ("rina.putri@gmail.com", "rina.putri"),
        ("ab@gmail.com", "contributor"),
        ("rina+stock!#@gmail.com", "rinastock"),
        ("a.very.long.name.of.a.photographer.indeed@gmail.com", "a.very.long.name.of.a.ph"),
    ],
    ids=["plain", "short", "odd", "long"],
)
async def test_the_username_comes_from_the_address(
    client: httpx.AsyncClient, google: FakeGoogle, email: str, username: str
) -> None:
    await _turn_on(client)
    await _sign_in(client, google, email=email)
    assert (await _me(client))["username"] == username


async def test_a_taken_username_gets_a_number(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    for taken in ("Rina", "rina2"):
        browser, _ = await _register(test_app, f"{taken.lower()}@other.example", taken)
        await browser.aclose()

    await _sign_in(client, google, email="rina@gmail.com")

    assert (await _me(client))["username"] == "rina3"


@pytest.mark.parametrize("google_only", [True, False], ids=["google-only", "everyone"])
async def test_email_sign_up_gets_trial_credits_only_when_the_admin_allows_it(
    test_app: FastAPI, client: httpx.AsyncClient, google_only: bool
) -> None:
    await _settings(client, trial_credits_google_only=google_only)
    browser, _ = await _register(test_app, "mail@other.example", "mailer")
    me = await _me(browser)
    assert me["credit_balance"] == (0 if google_only else 20)
    assert me["trial_active"]
    await browser.aclose()


async def test_google_credits_start_on_for_google_only(test_app: FastAPI) -> None:
    async with test_app.state.container.session_factory() as session:
        # The shared fixture turns the switch off; a new settings row shows how an installation starts.
        await session.delete(await provider_repo.get_settings_row(session))
        await session.commit()
    async with _browser(test_app) as browser:
        res = await browser.get("/api/v1/admin/settings", headers=await _admin(browser))
    body = res.json()
    assert (body["google_login_enabled"], body["trial_credits_google_only"]) == (False, True)


async def test_two_callbacks_at_once_end_in_one_account(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    before = await _count_users(test_app)
    async with _browser(test_app) as other:
        first, second = await _start(client), await _start(other)
        google.people = {"a": _claims(first["nonce"]), "b": _claims(second["nonce"])}
        google.gate = asyncio.Barrier(2)

        answers = await asyncio.gather(
            client.get("/auth/google/callback", params={"code": "a", "state": first["state"]}),
            other.get("/auth/google/callback", params={"code": "b", "state": second["state"]}),
        )

        assert [res.headers["location"] for res in answers] == ["/", "/"]
        assert (await _me(client))["id"] == (await _me(other))["id"]
    assert await _count_users(test_app) == before + 1
    assert (await _user(test_app, "rina.putri@gmail.com")).credit_balance == 20


async def test_two_callbacks_at_once_link_one_account_once(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    owner, _ = await _register(test_app, "rina.putri@gmail.com", "rina")
    await owner.aclose()
    async with _browser(test_app) as other:
        first, second = await _start(client), await _start(other)
        google.people = {"a": _claims(first["nonce"]), "b": _claims(second["nonce"])}
        google.gate = asyncio.Barrier(2)

        answers = await asyncio.gather(
            client.get("/auth/google/callback", params={"code": "a", "state": first["state"]}),
            other.get("/auth/google/callback", params={"code": "b", "state": second["state"]}),
        )

        assert [res.headers["location"] for res in answers] == ["/", "/"]
        # Neither browser was signed out by the other one.
        assert (await _me(client))["id"] == (await _me(other))["id"]


@pytest.mark.parametrize(
    ("google_on", "google_only", "credits", "email_open", "button", "form", "closed", "line"),
    [
        (True, True, 20, True, True, True, False, "20 credits for our AI models when you continue with Google"),
        (True, True, 20, False, True, False, False, "20 credits for our AI models when you continue with Google"),
        (False, True, 20, True, False, True, False, None),
        (False, True, 20, False, False, False, True, None),
        (True, False, 20, True, True, True, False, "20 credits for our AI models"),
        (True, True, 0, True, True, True, False, None),
    ],
    ids=["both", "only-google", "only-email", "closed", "credits-for-everyone", "no-credits"],
)
async def test_the_register_page_offers_what_is_open_and_says_who_gets_credits(
    test_app: FastAPI,
    client: httpx.AsyncClient,
    google_on: bool,
    google_only: bool,
    credits: int,
    email_open: bool,
    button: bool,
    form: bool,
    closed: bool,
    line: str | None,
) -> None:
    await _settings(
        client, **{**KEYS, "google_login_enabled": google_on}, trial_credits_google_only=google_only,
        trial_credits=credits,
    )
    container = test_app.state.container
    if not email_open:
        # Production Mode without Turnstile: email sign-up is closed.
        container.settings = container.settings.model_copy(update={"app_env": "production"})

    html = (await client.get("/register")).text

    assert ('href="/auth/google"' in html) is button
    assert ('x-data="registerForm()"' in html) is form
    assert ("or use your email" in html) is (button and form)
    assert ("Registration is not open yet." in html) is closed
    if line is None:
        assert "for our AI models" not in html
    else:
        assert f"</span>{line}</li>" in html
    # The agreement covers the Google button too.
    assert ("By creating an account you agree to the" in html) is not closed


async def test_production_mode_opens_google_sign_up_without_turnstile(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    container = test_app.state.container
    container.settings = container.settings.model_copy(update={"app_env": "production"})
    res = await client.post(
        "/api/v1/auth/register", json={"email": "mail@other.example", "username": "mailer", "password": PASSWORD}
    )
    assert res.status_code == 403

    assert (await _sign_in(client, google)).headers["location"] == "/"
    assert (await _me(client))["credit_balance"] == 20


async def test_the_client_secret_is_kept_encrypted_and_never_sent_back(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    saved = await _settings(client, **KEYS)
    assert saved["google_client_secret_set"] is True
    assert "google_client_secret" not in saved and "google_client_secret_encrypted" not in saved
    admin = await _admin(client)
    for res in (
        await client.get("/api/v1/admin/settings", headers=admin),
        await client.get("/admin/settings", headers=admin),
        await client.get("/login"),
        await _sign_in(client, google),
    ):
        assert CLIENT_SECRET not in res.text + str(res.headers)
    async with test_app.state.container.session_factory() as session:
        row = await provider_repo.get_settings_row(session)
    assert row.google_client_secret_encrypted
    assert CLIENT_SECRET not in row.google_client_secret_encrypted


async def test_a_secret_that_no_longer_decrypts_turns_google_sign_in_away(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    container = test_app.state.container
    changed = container.settings.model_copy(update={"encryption_key": "another-encrypt-key-at-least-32-chars!!"})
    async with httpx.AsyncClient(transport=SafeMockTransport(httpx.MockTransport(google.handle))) as google_http:
        container.google_login = GoogleLoginService(container.session_factory, google_http, changed)
        _refused(await _sign_in(client, google), "google")
    assert google.requests == []


async def test_a_google_account_can_set_a_password_again(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    await _sign_in(client, google)
    async with test_app.state.container.session_factory() as session:
        user = await session.scalar(select(User).where(User.email == "rina.putri@gmail.com"))
        assert user is not None
        user.password_hash = hash_password(PASSWORD)
        await session.commit()
    assert await _password_works(test_app, "rina.putri@gmail.com")
    client.cookies.clear()
    assert (await _sign_in(client, google, "code-2")).headers["location"] == "/"


async def test_one_address_cannot_make_google_accounts_without_end(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    before = await _count_users(test_app)
    # The limit of email registration: ten an hour from one IP address, shared by both ways in.
    for number in range(10):
        res = await _sign_in(client, google, f"code-{number}", sub=str(number), email=f"p{number}@gmail.com")
        assert res.headers["location"] == "/"
        client.cookies.clear()

    _refused(await _sign_in(client, google, "code-x", sub="x", email="px@gmail.com"), "too_many")

    assert await _count_users(test_app) == before + 10
    # Whoever already has an account still gets in.
    assert (await _sign_in(client, google, "code-y", sub="0")).headers["location"] == "/"


async def test_a_password_login_overtaken_by_the_takeover_gets_no_session(
    test_app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _turn_on(client)
    owner, _ = await _register(test_app, "rina.putri@gmail.com", "rina")
    await owner.aclose()
    read = user_repo.get_user_by_identifier

    async def read_then_lose_the_password(session: AsyncSession, identifier: str) -> User | None:
        user = await read(session, identifier)
        assert user is not None
        # What linking does, committed between reading the password hash and opening the session.
        async with test_app.state.container.session_factory() as other:
            await user_repo.link_oauth(other, user.id, "google", "1001", password_hash=hash_password("another-one"))
            await other.commit()
        return user

    monkeypatch.setattr(user_repo, "get_user_by_identifier", read_then_lose_the_password)

    res = await client.post("/api/v1/auth/login", json={"identifier": "rina", "password": PASSWORD})

    assert res.status_code == 401
    assert "metadata_session" not in res.cookies


async def _own_model(browser: httpx.AsyncClient, headers: dict[str, str]) -> str:
    """A Contributor's own AI connection with a key and one model, as they would add it."""
    provider = await browser.post(
        "/api/v1/byok/providers",
        headers=headers,
        json={"slug": "openai", "name": "Mine", "protocol": "openai_compatible", "base_url": "https://93.184.216.34/v1"},
    )
    assert provider.is_success, provider.text
    key = await browser.post(
        f"/api/v1/byok/providers/{provider.json()['id']}/keys",
        headers=headers,
        json={"label": "Mine", "raw_key": "byok-secret-test-key-123456"},
    )
    assert key.is_success, key.text
    model = await browser.post(
        "/api/v1/byok/models",
        headers=headers,
        json={"provider_id": provider.json()["id"], "model_id": "my-model", "label": "Mine", "tier": "flash"},
    )
    assert model.is_success, model.text
    return str(model.json()["id"])


async def _models(browser: httpx.AsyncClient, headers: dict[str, str]) -> dict[str, bool]:
    """Which of the models offered in Studio are this Contributor's own, and the Platform ones."""
    res = await browser.get("/api/v1/config/public", headers=headers)
    assert res.status_code == 200, res.text
    return {m["id"]: m["platform"] for m in res.json()["models"]}


async def test_a_takeover_turns_off_the_models_of_the_connections_left_behind(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    owner, owner_headers = await _register(test_app, "rina.putri@gmail.com", "rina")
    planted = await _own_model(owner, owner_headers)
    other, other_headers = await _register(test_app, "budi@other.example", "budi")
    untouched = await _own_model(other, other_headers)

    await _sign_in(client, google)

    # The new session is in the cookie, and reading needs no header.
    offered = await _models(client, {})
    assert planted not in offered
    assert True in offered.values(), "the Platform Catalog stays"
    assert untouched in await _models(other, other_headers)
    assert "turn on only the ones you added yourself" in (await client.get("/")).text

    # The owner switches their own model back on, and it is offered again.
    res = await client.patch(
        f"/api/v1/byok/models/{planted}",
        headers={"x-csrf-token": client.cookies["metadata_csrf"]},
        json={"is_active": True},
    )
    assert res.is_success, res.text
    assert planted in await _models(client, {})
    await owner.aclose()
    await other.aclose()


async def test_a_takeover_of_an_account_without_connections_says_nothing_about_models(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    owner, _ = await _register(test_app, "rina.putri@gmail.com", "rina")
    await owner.aclose()

    await _sign_in(client, google)

    page = (await client.get("/")).text
    assert "Your account now uses Google." in page
    assert "turn on only the ones you added yourself" not in page


async def test_signing_in_again_with_google_leaves_the_models_on(
    test_app: FastAPI, client: httpx.AsyncClient, google: FakeGoogle
) -> None:
    await _turn_on(client)
    await _sign_in(client, google)
    headers = {"x-csrf-token": client.cookies["metadata_csrf"]}
    model = await _own_model(client, headers)
    client.cookies.clear()

    await _sign_in(client, google, "code-2")

    assert model in await _models(client, {})
