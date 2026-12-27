"""Behavioral tests for calling a Provider with an API key: egress, Key Rotation and key health (#31)."""

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpcore
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update

from app.db.base import utcnow
from app.domain.catalog_scope import PLATFORM_SCOPE, ByokUserScope
from app.domain.model_dispatcher import (
    AssetInput,
    DiscoveryResult,
    GenerationFailure,
    GenerationSuccess,
    InferenceSpec,
    PingSpec,
    VerifiedEndpoint,
)
from app.models import AIProvider, ProviderApiKey
from app.models.enums import ModelTier, ProviderProtocol
from app.repositories import user_repo
from app.schemas.provider import ApiKeyIn, ModelIn, ProviderIn
from app.services.ai_adapters.base import AdapterError, ProviderAdapter, classify_status
from app.services.catalog_service import ScopedCatalog
from app.services.model_dispatcher import ModelDispatcher
from app.services.url_guard import SafeMockTransport
from tests.conftest import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    PUBLIC_BYOK_BASE_URL,
    SAMPLE_TEXT_CONCEPT,
    VALID_METADATA_JSON,
    bearer_headers,
    register_contributor,
)

UNREADABLE_MESSAGE = "This stored API key cannot be read. Remove it and add it again."
NO_KEY_MESSAGE = (
    "None of your API keys for this Model can be used right now. "
    "Check your BYOK Connections, or try again in a few minutes."
)
FIRST_KEY = "byok-first-key-123456"
SECOND_KEY = "byok-second-key-654321"
TEXT = AssetInput(text_input=SAMPLE_TEXT_CONCEPT)
IMAGE = AssetInput(images=[("image/jpeg", b"\xff\xd8\xff\xe0preview")])


class _ScriptedAdapter:
    """ProviderAdapter double: raises the scripted errors in order, then succeeds, and records each call."""

    def __init__(self, *errors: AdapterError) -> None:
        self.errors = list(errors)
        self.completed_with: list[str] = []
        self.discovered_with: list[str] = []
        self.ping_error: AdapterError | None = None
        self.discover_error: AdapterError | None = None
        self.vision_map: dict[str, bool] = {}
        self.on_network: Callable[[], Awaitable[None]] | None = None

    async def discover(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, *, timeout_s: float | None = None
    ) -> DiscoveryResult:
        self.discovered_with.append(endpoint.api_key)
        if self.on_network is not None:
            await self.on_network()
        if self.discover_error is not None:
            raise self.discover_error
        return DiscoveryResult(model_ids=(), vision_map=self.vision_map)

    async def ping(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: PingSpec, *, timeout_s: float | None = None
    ) -> str:
        if self.on_network is not None:
            await self.on_network()
        if self.ping_error is not None:
            raise self.ping_error
        return "ok"

    async def complete(self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: InferenceSpec) -> str:
        self.completed_with.append(endpoint.api_key)
        if self.on_network is not None:
            hook, self.on_network = self.on_network, None
            await hook()
        if self.errors:
            raise self.errors.pop(0)
        return VALID_METADATA_JSON


class _RecordingPacer:
    def __init__(self) -> None:
        self.acquired: list[str] = []

    async def try_acquire(self, key: str, rpm: int) -> float:
        self.acquired.append(key)
        return 0.0


def _rate_limited(retry_after: float | None = None) -> AdapterError:
    return AdapterError("Too many requests", kind="rate_limit", http_status=429, retry_after_seconds=retry_after)


@pytest.fixture
async def client(test_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as c:
        yield c


def _install(
    app: FastAPI,
    adapter: ProviderAdapter | None = None,
    *,
    http: httpx.AsyncClient | None = None,
    pacer: _RecordingPacer | None = None,
) -> ModelDispatcher:
    """Swap the dispatcher; without an adapter the real protocol adapters run over `http`."""
    container = app.state.container
    adapters = None if adapter is None else {str(protocol): adapter for protocol in ProviderProtocol}
    dispatcher = ModelDispatcher(
        container.session_factory,
        http or container.http,
        pacer or container.pacer,
        container.settings,
        adapters=adapters,
    )
    container.model_dispatcher = dispatcher
    return dispatcher


@dataclass
class _Byok:
    user_id: uuid.UUID
    provider_id: uuid.UUID
    model_id: uuid.UUID | None
    key_ids: list[uuid.UUID]
    headers: dict[str, str]


async def _byok(
    app: FastAPI,
    client: httpx.AsyncClient,
    *,
    keys: Sequence[str] = (FIRST_KEY,),
    with_model: bool = True,
) -> _Byok:
    """A Contributor with one direct OpenAI-compatible BYOK Connection."""
    headers = await register_contributor(client, email="calls@test.example", username="callscontrib")
    container = app.state.container
    async with container.session_factory() as session:
        user = await user_repo.get_user_by_email(session, "calls@test.example")
        assert user is not None
        catalog = ScopedCatalog(session, ByokUserScope(user.id), container.settings)
        provider = await catalog.create_provider(
            ProviderIn(
                slug="openai",
                name="Direct BYOK",
                protocol=ProviderProtocol.OPENAI_COMPATIBLE,
                base_url=PUBLIC_BYOK_BASE_URL,
                peak_rpm=600,
            )
        )
        key_ids = [
            (await catalog.add_key(provider.id, ApiKeyIn(label=f"Key {n}", raw_key=raw))).id
            for n, raw in enumerate(keys, start=1)
        ]
        model_id = None
        if with_model:
            model = await catalog.create_model(
                ModelIn(
                    provider_id=provider.id,
                    model_id="gpt-4o-mini",
                    label="Direct Flash",
                    tier=ModelTier.FLASH,
                    allow_auto_fallback=False,
                )
            )
            model_id = model.id
        await session.commit()
        return _Byok(user.id, provider.id, model_id, key_ids, headers)


async def _generate(app: FastAPI, byok: _Byok, asset: AssetInput = TEXT) -> GenerationSuccess | GenerationFailure:
    assert byok.model_id is not None
    dispatcher: ModelDispatcher = app.state.container.model_dispatcher
    return await dispatcher.generate(user_id=byok.user_id, primary_model_id=byok.model_id, asset=asset)


async def _set_key(app: FastAPI, key_id: uuid.UUID, **values: Any) -> None:
    async with app.state.container.session_factory() as session:
        await session.execute(update(ProviderApiKey).where(ProviderApiKey.id == key_id).values(**values))
        await session.commit()


async def _set_base_url(app: FastAPI, provider_id: uuid.UUID, base_url: str) -> None:
    """Store a URL that saving a Provider would have refused."""
    async with app.state.container.session_factory() as session:
        await session.execute(update(AIProvider).where(AIProvider.id == provider_id).values(base_url=base_url))
        await session.commit()


async def _keys(client: httpx.AsyncClient, byok: _Byok) -> list[dict[str, Any]]:
    res = await client.get("/api/v1/byok/providers", headers=byok.headers)
    assert res.status_code == 200, res.text
    by_id = {k["id"]: k for k in res.json()[0]["keys"]}
    return [by_id[str(key_id)] for key_id in byok.key_ids]


async def _connection_test(client: httpx.AsyncClient, byok: _Byok) -> httpx.Response:
    return await client.post(
        f"/api/v1/byok/providers/{byok.provider_id}/test", headers=byok.headers, json={"prompt": "hello"}
    )


# ---- egress ----------------------------------------------------------------


def _reject_host(host: str, port: int) -> str:
    raise httpcore.ConnectError(f"Blocked non-public resolved IP for host: {host}")


def _recording_http(seen: list[str]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url}")
        if request.method == "GET":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"choices": [{"message": {"content": VALID_METADATA_JSON}}]})

    return httpx.AsyncClient(transport=SafeMockTransport(httpx.MockTransport(handler), resolver=_reject_host))


async def test_byok_calls_never_pass_a_host_that_fails_socket_pinning(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    byok = await _byok(test_app, client)
    seen: list[str] = []
    async with _recording_http(seen) as http:
        _install(test_app, http=http)
        assert isinstance(await _generate(test_app, byok), GenerationFailure)
        assert isinstance(await _generate(test_app, byok, IMAGE), GenerationFailure)
        tested = await _connection_test(client, byok)
    assert tested.status_code == 200, tested.text
    assert tested.json()["status"] == "failed"
    assert seen == []


async def test_private_base_url_already_stored_is_blocked(test_app: FastAPI, client: httpx.AsyncClient) -> None:
    byok = await _byok(test_app, client)
    await _set_base_url(test_app, byok.provider_id, "http://127.0.0.1:9/v1")
    seen: list[str] = []
    async with _recording_http(seen) as http:
        _install(test_app, http=http)
        text = await _generate(test_app, byok)
        image = await _generate(test_app, byok, IMAGE)
        tested = await _connection_test(client, byok)
    for result in (text, image):
        assert isinstance(result, GenerationFailure)
        assert result.fallback_chain == ["Direct BYOK/gpt-4o-mini: invalid_url"]
        assert result.message.startswith("The AI Provider could not complete this request: ")
    assert tested.status_code == 422, tested.text
    assert seen == []


async def _platform(app: FastAPI) -> tuple[uuid.UUID, uuid.UUID]:
    """The Admin and one Platform Catalog Model on a local Provider."""
    container = app.state.container
    async with container.session_factory() as session:
        admin = await user_repo.get_user_by_email(session, ADMIN_EMAIL)
        assert admin is not None
        catalog = ScopedCatalog(session, PLATFORM_SCOPE, container.settings)
        provider = await catalog.create_provider(
            ProviderIn(
                slug="openai",
                name="Local Platform",
                protocol=ProviderProtocol.OPENAI_COMPATIBLE,
                base_url="http://127.0.0.1:20128/v1",
                peak_rpm=600,
            )
        )
        await catalog.add_key(provider.id, ApiKeyIn(label="Local", raw_key="platform-local-key-123456"))
        model = await catalog.create_model(
            ModelIn(
                provider_id=provider.id,
                model_id="local-model",
                label="Local Flash",
                tier=ModelTier.FLASH,
                allow_auto_fallback=False,
            )
        )
        await session.commit()
        return admin.id, model.id


async def test_platform_provider_with_a_private_base_url_still_works(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    admin_id, model_id = await _platform(test_app)
    seen: list[str] = []
    async with _recording_http(seen) as http:
        dispatcher = _install(test_app, http=http)
        result = await dispatcher.generate(user_id=admin_id, primary_model_id=model_id, asset=IMAGE)
    assert isinstance(result, GenerationSuccess)
    assert seen == [
        "GET http://127.0.0.1:20128/v1/models",
        "POST http://127.0.0.1:20128/v1/chat/completions",
    ]


# ---- cooldown --------------------------------------------------------------


async def test_key_that_succeeds_on_retry_does_not_cool_down(test_app: FastAPI, client: httpx.AsyncClient) -> None:
    byok = await _byok(test_app, client)
    _install(test_app, _ScriptedAdapter(_rate_limited(retry_after=0.0)))

    assert isinstance(await _generate(test_app, byok), GenerationSuccess)
    [key] = await _keys(client, byok)
    assert (key["cooldown_until"], key["last_error"]) == (None, None)
    assert (key["total_requests"], key["total_failures"]) == (2, 1)
    assert isinstance(await _generate(test_app, byok), GenerationSuccess)


async def test_key_cools_down_when_the_retry_also_fails(test_app: FastAPI, client: httpx.AsyncClient) -> None:
    byok = await _byok(test_app, client)
    _install(test_app, _ScriptedAdapter(_rate_limited(retry_after=0.0), _rate_limited(retry_after=0.0)))

    assert isinstance(await _generate(test_app, byok), GenerationFailure)
    [key] = await _keys(client, byok)
    assert key["cooldown_until"] is not None
    assert key["last_error"] == "Too many requests"


async def test_cooling_key_is_skipped(test_app: FastAPI, client: httpx.AsyncClient) -> None:
    byok = await _byok(test_app, client, keys=(FIRST_KEY, SECOND_KEY))
    await _set_key(test_app, byok.key_ids[0], cooldown_until=utcnow() + timedelta(minutes=5))
    adapter = _ScriptedAdapter()
    _install(test_app, adapter)

    assert isinstance(await _generate(test_app, byok), GenerationSuccess)
    assert adapter.completed_with == [SECOND_KEY]


# ---- busy Provider ---------------------------------------------------------

BUSY_REASON = "This model is currently experiencing high demand. Please try again later."


def _busy() -> AdapterError:
    return classify_status(503, BUSY_REASON)


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits between attempts, recorded instead of slept."""
    seconds: list[float] = []

    async def _record(delay: float) -> None:
        seconds.append(delay)

    monkeypatch.setattr("app.services.provider_calls.asyncio.sleep", _record)
    return seconds


async def test_busy_direct_provider_gets_one_more_attempt(
    test_app: FastAPI, client: httpx.AsyncClient, waits: list[float]
) -> None:
    byok = await _byok(test_app, client)
    pacer = _RecordingPacer()
    _install(test_app, _ScriptedAdapter(_busy()), pacer=pacer)

    result = await _generate(test_app, byok)

    assert isinstance(result, GenerationSuccess)
    assert result.fallback_chain == ["Direct BYOK/gpt-4o-mini: transient", "Direct BYOK/gpt-4o-mini: ok"]
    assert pacer.acquired == [f"key:{byok.key_ids[0]}"] * 2
    assert waits == [5.0]
    [key] = await _keys(client, byok)
    assert key["cooldown_until"] is None


async def test_provider_that_stays_busy_fails_after_two_attempts(
    test_app: FastAPI, client: httpx.AsyncClient, waits: list[float]
) -> None:
    byok = await _byok(test_app, client)
    adapter = _ScriptedAdapter(_busy(), _busy())
    _install(test_app, adapter)

    result = await _generate(test_app, byok)

    assert isinstance(result, GenerationFailure)
    assert result.message == f"The AI Provider could not complete this request: {BUSY_REASON}"
    assert adapter.completed_with == [FIRST_KEY] * 2


@pytest.mark.parametrize("status", [408, 504])
async def test_timeout_gets_no_further_attempt(
    test_app: FastAPI, client: httpx.AsyncClient, waits: list[float], status: int
) -> None:
    byok = await _byok(test_app, client)
    adapter = _ScriptedAdapter(classify_status(status, "Request timed out"))
    _install(test_app, adapter)

    assert isinstance(await _generate(test_app, byok), GenerationFailure)
    assert adapter.completed_with == [FIRST_KEY]
    assert waits == []


async def test_only_the_last_key_gets_a_further_attempt(
    test_app: FastAPI, client: httpx.AsyncClient, waits: list[float]
) -> None:
    byok = await _byok(test_app, client, keys=(FIRST_KEY, SECOND_KEY))
    adapter = _ScriptedAdapter(_busy(), _busy())
    _install(test_app, adapter, pacer=_RecordingPacer())

    assert isinstance(await _generate(test_app, byok), GenerationSuccess)
    assert adapter.completed_with == [FIRST_KEY, SECOND_KEY, SECOND_KEY]
    assert waits == [5.0]


# ---- success clearing ------------------------------------------------------


async def test_success_clears_an_elapsed_cooldown_and_its_error(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    byok = await _byok(test_app, client)
    await _set_key(test_app, byok.key_ids[0], cooldown_until=utcnow() - timedelta(minutes=1), last_error="old")
    _install(test_app, _ScriptedAdapter())

    assert isinstance(await _generate(test_app, byok), GenerationSuccess)
    [key] = await _keys(client, byok)
    assert (key["cooldown_until"], key["last_error"]) == (None, None)


async def test_success_keeps_a_cooldown_another_item_started(test_app: FastAPI, client: httpx.AsyncClient) -> None:
    byok = await _byok(test_app, client)
    adapter = _ScriptedAdapter()
    _install(test_app, adapter)

    async def _another_item_is_rate_limited() -> None:
        adapter.errors.append(_rate_limited())
        assert isinstance(await _generate(test_app, byok), GenerationFailure)

    adapter.on_network = _another_item_is_rate_limited
    assert isinstance(await _generate(test_app, byok), GenerationSuccess)
    [key] = await _keys(client, byok)
    assert key["cooldown_until"] is not None
    assert key["last_error"] == "Too many requests"


# ---- Connection Test -------------------------------------------------------


async def test_healthy_connection_test_clears_cooldown_and_error(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    byok = await _byok(test_app, client)
    await _set_key(test_app, byok.key_ids[0], cooldown_until=utcnow() + timedelta(minutes=5), last_error="old")
    _install(test_app, _ScriptedAdapter())

    res = await _connection_test(client, byok)
    assert res.json()["status"] == "healthy", res.text
    [key] = await _keys(client, byok)
    assert (key["cooldown_until"], key["last_error"]) == (None, None)


async def test_connection_test_without_a_model_is_healthy_and_clears_key_health(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    byok = await _byok(test_app, client, with_model=False)
    await _set_key(test_app, byok.key_ids[0], cooldown_until=utcnow() + timedelta(minutes=5), last_error="old")
    _install(test_app, _ScriptedAdapter())

    res = await _connection_test(client, byok)
    assert res.json()["status"] == "healthy", res.text
    [key] = await _keys(client, byok)
    assert (key["cooldown_until"], key["last_error"]) == (None, None)


@pytest.mark.parametrize("status", ["degraded", "failed"])
async def test_unhealthy_connection_test_keeps_the_cooldown_and_records_the_error(
    test_app: FastAPI, client: httpx.AsyncClient, status: str
) -> None:
    byok = await _byok(test_app, client)
    await _set_key(test_app, byok.key_ids[0], cooldown_until=utcnow() + timedelta(minutes=5), last_error="old")
    [before] = await _keys(client, byok)
    adapter = _ScriptedAdapter()
    if status == "degraded":
        adapter.ping_error = _rate_limited()
    else:
        adapter.discover_error = AdapterError("Bad key", kind="auth", http_status=401)
    _install(test_app, adapter)

    res = await _connection_test(client, byok)
    assert res.json()["status"] == status, res.text
    [key] = await _keys(client, byok)
    assert key["cooldown_until"] == before["cooldown_until"]
    assert key["last_error"] == res.json()["error"]


async def test_connection_test_auth_failure_starts_no_cooldown(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    byok = await _byok(test_app, client)
    adapter = _ScriptedAdapter()
    adapter.discover_error = AdapterError("Bad key", kind="auth", http_status=401)
    _install(test_app, adapter)

    await _connection_test(client, byok)
    [key] = await _keys(client, byok)
    assert key["cooldown_until"] is None
    assert key["last_error"] == "Authentication rejected (HTTP 401): Bad key"


@pytest.mark.parametrize("route", ["byok", "platform"])
async def test_connection_test_holds_no_database_connection_during_network_calls(
    test_app: FastAPI, client: httpx.AsyncClient, route: str
) -> None:
    byok = await _byok(test_app, client)
    login = await client.post("/api/v1/auth/login", json={"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
    admin_headers = bearer_headers(login.json()["access_token"])
    adapter = _ScriptedAdapter()
    checked_out: list[int] = []

    async def _record_pool() -> None:
        checked_out.append(test_app.state.container.engine.pool.checkedout())

    adapter.on_network = _record_pool
    _install(test_app, adapter)

    if route == "byok":
        res = await _connection_test(client, byok)
    else:
        res = await client.post("/api/v1/admin/test-connection", headers=admin_headers, json={"prompt": "hello"})
    assert res.json()["status"] == "healthy", res.text
    assert checked_out == [0, 0]  # discovery, then the test message


# ---- Peak RPM --------------------------------------------------------------


async def test_only_generation_attempts_wait_for_peak_rpm(test_app: FastAPI, client: httpx.AsyncClient) -> None:
    byok = await _byok(test_app, client)
    pacer = _RecordingPacer()
    adapter = _ScriptedAdapter(_rate_limited(retry_after=0.0))
    _install(test_app, adapter, pacer=pacer)

    assert isinstance(await _generate(test_app, byok, IMAGE), GenerationSuccess)
    await _connection_test(client, byok)
    assert adapter.discovered_with == [FIRST_KEY, FIRST_KEY]  # capability check, Connection Test
    assert pacer.acquired == [f"key:{byok.key_ids[0]}"] * 2


# ---- unreadable key --------------------------------------------------------


@pytest.mark.parametrize("asset", [TEXT, IMAGE], ids=["text", "image"])
async def test_unreadable_key_is_skipped_for_the_next_one(
    test_app: FastAPI, client: httpx.AsyncClient, asset: AssetInput
) -> None:
    byok = await _byok(test_app, client, keys=(FIRST_KEY, SECOND_KEY))
    await _set_key(test_app, byok.key_ids[0], encrypted_key="not-a-token")
    adapter = _ScriptedAdapter()
    _install(test_app, adapter)

    assert isinstance(await _generate(test_app, byok, asset), GenerationSuccess)
    assert adapter.completed_with == [SECOND_KEY]
    assert set(adapter.discovered_with) <= {SECOND_KEY}
    unreadable, _ = await _keys(client, byok)
    assert unreadable["last_error"] == UNREADABLE_MESSAGE
    assert (unreadable["total_requests"], unreadable["cooldown_until"]) == (0, None)


async def test_no_readable_key_fails_without_raising(test_app: FastAPI, client: httpx.AsyncClient) -> None:
    byok = await _byok(test_app, client)
    await _set_key(test_app, byok.key_ids[0], encrypted_key="not-a-token")
    _install(test_app, _ScriptedAdapter())

    result = await _generate(test_app, byok)
    assert isinstance(result, GenerationFailure)
    assert result.message == NO_KEY_MESSAGE
    assert result.log_detail == "No usable API key is configured for the selected model."
    assert result.fallback_chain == ["Direct BYOK/gpt-4o-mini: no usable key"]


async def test_connection_test_reports_an_unreadable_key(test_app: FastAPI, client: httpx.AsyncClient) -> None:
    byok = await _byok(test_app, client)
    await _set_key(test_app, byok.key_ids[0], encrypted_key="not-a-token")
    adapter = _ScriptedAdapter()
    _install(test_app, adapter)

    res = await _connection_test(client, byok)
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["error"]) == ("failed", UNREADABLE_MESSAGE)
    assert adapter.discovered_with == []
    [key] = await _keys(client, byok)
    assert (key["last_error"], key["cooldown_until"]) == (UNREADABLE_MESSAGE, None)


# ---- failure messages ------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "status", "code", "message"),
    [
        (
            "auth",
            401,
            "all_models_exhausted",
            "All available Models in this Tier are busy or unreachable. Try again shortly or choose another Model.",
        ),
        (
            "bad_request",
            400,
            "provider_rejected",
            "The AI Provider rejected this request. Try another Model or adjust your Contributor Context.",
        ),
    ],
)
async def test_platform_catalog_failure_keeps_the_providers_text_for_the_admin(
    test_app: FastAPI, client: httpx.AsyncClient, kind: str, status: int, code: str, message: str
) -> None:
    admin_id, model_id = await _platform(test_app)
    raw = AdapterError("Quota of key sk-platform-secret is exhausted", kind=kind, http_status=status)
    dispatcher = _install(test_app, _ScriptedAdapter(*[raw] * 10))  # seeded Models may fail too

    result = await dispatcher.generate(user_id=admin_id, primary_model_id=model_id, asset=TEXT)

    assert isinstance(result, GenerationFailure)
    assert (result.error_code, result.message) == (code, message)
    assert result.log_detail == "Quota of key sk-platform-secret is exhausted"


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (
            AdapterError("Invalid API key", kind="auth", http_status=401),
            "The AI Provider could not complete this request: Authentication rejected (HTTP 401): Invalid API key",
        ),
        (
            AdapterError("Image is too small", kind="bad_request", http_status=400),
            "The AI Provider rejected this request: Image is too small",
        ),
        (
            AdapterError("x" * 500, kind="bad_request", http_status=400),
            "The AI Provider rejected this request: " + "x" * 300,
        ),
    ],
    ids=["auth", "bad_request", "long_reason"],
)
async def test_byok_failure_tells_the_contributor_the_providers_reason(
    test_app: FastAPI, client: httpx.AsyncClient, error: AdapterError, message: str
) -> None:
    byok = await _byok(test_app, client)
    _install(test_app, _ScriptedAdapter(error))

    result = await _generate(test_app, byok)

    assert isinstance(result, GenerationFailure)
    assert result.message == message


async def test_byok_with_every_key_cooling_down_says_no_key_can_be_used(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    byok = await _byok(test_app, client)
    await _set_key(test_app, byok.key_ids[0], cooldown_until=utcnow() + timedelta(minutes=5))
    _install(test_app, _ScriptedAdapter())

    result = await _generate(test_app, byok)

    assert isinstance(result, GenerationFailure)
    assert (result.error_code, result.message) == ("all_models_exhausted", NO_KEY_MESSAGE)


async def test_text_only_fallback_model_does_not_replace_the_first_models_reason(
    test_app: FastAPI, client: httpx.AsyncClient, waits: list[float]
) -> None:
    byok = await _byok(test_app, client)
    async with test_app.state.container.session_factory() as session:
        catalog = ScopedCatalog(session, ByokUserScope(byok.user_id), test_app.state.container.settings)
        await catalog.create_model(
            ModelIn(
                provider_id=byok.provider_id,
                model_id="gpt-text-only",
                label="Fallback Flash",
                tier=ModelTier.FLASH,
                allow_auto_fallback=True,
            )
        )
        await session.commit()
    overloaded = AdapterError("Upstream is overloaded", kind="transient", http_status=503)
    adapter = _ScriptedAdapter(overloaded, overloaded)
    adapter.vision_map = {"gpt-text-only": False}
    _install(test_app, adapter)

    result = await _generate(test_app, byok, IMAGE)

    assert isinstance(result, GenerationFailure)
    assert result.fallback_chain == [
        "Direct BYOK/gpt-4o-mini: transient",
        "Direct BYOK/gpt-4o-mini: transient",
        "Direct BYOK/gpt-text-only: unsupported_media",
    ]
    assert result.message == "The AI Provider could not complete this request: Upstream is overloaded"
