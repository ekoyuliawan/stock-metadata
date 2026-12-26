"""Domain and behavioral tests for ModelDispatcher and AI Gateway topology (#5)."""

import dataclasses
import uuid

import httpx
import pytest
from fastapi import FastAPI

from app.core.constants import PROVIDER_PRESETS
from app.domain.catalog_scope import ByokUserScope
from app.domain.model_dispatcher import (
    AssetInput,
    DiscoveryResult,
    FaultDecision,
    GenerationFailure,
    GenerationSuccess,
    InferenceSpec,
    PingSpec,
    ProviderTopology,
    VerifiedEndpoint,
    decide_key_fault,
    topology_for_slug,
)
from app.models.enums import ModelTier, ProviderProtocol
from app.repositories import user_repo
from app.schemas.provider import ApiKeyIn, ModelIn, ProviderIn
from app.services.ai_adapters.base import AdapterError
from app.services.catalog_service import ScopedCatalog
from app.services.model_dispatcher import ModelDispatcher
from tests.conftest import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    PUBLIC_BYOK_BASE_URL,
    SAMPLE_TEXT_CONCEPT,
    VALID_METADATA_JSON,
    FakeProviderAdapter,
    bearer_headers,
    install_fake_adapter,
    register_contributor,
)


class _RecordingAttemptAdapter:
    """ProviderAdapter double that records attempt timeouts and fails a fixed number of times."""

    def __init__(self, *, fail_times: int, error_kind: str = "transient") -> None:
        self._fail_times = fail_times
        self._error_kind = error_kind
        self.timeouts: list[float] = []

    async def discover(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, *, timeout_s: float | None = None
    ) -> DiscoveryResult:
        return DiscoveryResult(model_ids=(), vision_map={})

    async def ping(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: PingSpec, *, timeout_s: float | None = None
    ) -> str:
        return "ok"

    async def complete(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: InferenceSpec
    ) -> str:
        self.timeouts.append(endpoint.timeout)
        if len(self.timeouts) <= self._fail_times:
            raise AdapterError("Upstream transient error", kind=self._error_kind, http_status=503)
        return VALID_METADATA_JSON


def test_provider_topology_and_presets_use_ai_gateway_terminology() -> None:
    assert {m.name: m.value for m in ProviderTopology} == {
        "DIRECT": "direct",
        "AI_GATEWAY": "ai_gateway",
    }
    preset_fields = {f.name for f in dataclasses.fields(PROVIDER_PRESETS["openrouter"])}
    assert "is_ai_gateway" in preset_fields

    gateway_slugs = {"9router", "openrouter", "litellm"}
    for slug in gateway_slugs:
        assert PROVIDER_PRESETS[slug].is_ai_gateway is True

    for slug, preset in PROVIDER_PRESETS.items():
        if slug not in gateway_slugs:
            assert preset.is_ai_gateway is False


def test_topology_for_slug_classifies_ai_gateways_and_direct_providers() -> None:
    assert topology_for_slug("9router") is ProviderTopology.AI_GATEWAY
    assert topology_for_slug("OpenRouter") is ProviderTopology.AI_GATEWAY
    assert topology_for_slug("litellm") is ProviderTopology.AI_GATEWAY
    assert topology_for_slug("gemini") is ProviderTopology.DIRECT
    assert topology_for_slug("openai") is ProviderTopology.DIRECT
    assert topology_for_slug("unknown-provider") is ProviderTopology.DIRECT


def test_decide_key_fault_preserves_ai_gateway_and_direct_policies() -> None:
    single_gateway_rate_limit = decide_key_fault(
        kind="rate_limit",
        base_cooldown_seconds=60,
        retry_after_seconds=None,
        topology=ProviderTopology.AI_GATEWAY,
        key_count=1,
        attempt=0,
        max_attempts=3,
    )
    assert single_gateway_rate_limit == FaultDecision(
        apply_cooldown=False,
        cooldown_seconds=0,
        should_retry=False,
        sleep_seconds=0.0,
    )

    single_direct_rate_limit = decide_key_fault(
        kind="rate_limit",
        base_cooldown_seconds=60,
        retry_after_seconds=None,
        topology=ProviderTopology.DIRECT,
        key_count=1,
        attempt=0,
        max_attempts=2,
    )
    assert single_direct_rate_limit == FaultDecision(
        apply_cooldown=True,
        cooldown_seconds=60,
        should_retry=False,
        sleep_seconds=0.0,
    )

    gateway_transient_default_wait = decide_key_fault(
        kind="transient",
        base_cooldown_seconds=30,
        retry_after_seconds=None,
        topology=ProviderTopology.AI_GATEWAY,
        key_count=1,
        attempt=0,
        max_attempts=3,
    )
    assert gateway_transient_default_wait == FaultDecision(
        apply_cooldown=False,
        cooldown_seconds=0,
        should_retry=True,
        sleep_seconds=1.0,
    )

    gateway_transient_capped_wait = decide_key_fault(
        kind="transient",
        base_cooldown_seconds=30,
        retry_after_seconds=10.0,
        topology=ProviderTopology.AI_GATEWAY,
        key_count=1,
        attempt=1,
        max_attempts=3,
    )
    assert gateway_transient_capped_wait == FaultDecision(
        apply_cooldown=False,
        cooldown_seconds=0,
        should_retry=True,
        sleep_seconds=6.0,
    )

    direct_transient_no_retry_after = decide_key_fault(
        kind="transient",
        base_cooldown_seconds=30,
        retry_after_seconds=None,
        topology=ProviderTopology.DIRECT,
        key_count=1,
        attempt=0,
        max_attempts=2,
    )
    assert direct_transient_no_retry_after == FaultDecision(
        apply_cooldown=False,
        cooldown_seconds=0,
        should_retry=True,
        sleep_seconds=5.0,
    )

    single_gateway_auth = decide_key_fault(
        kind="auth",
        base_cooldown_seconds=300,
        retry_after_seconds=None,
        topology=ProviderTopology.AI_GATEWAY,
        key_count=1,
        attempt=0,
        max_attempts=3,
    )
    assert single_gateway_auth == FaultDecision(
        apply_cooldown=True,
        cooldown_seconds=300,
        should_retry=False,
        sleep_seconds=0.0,
    )


@pytest.mark.parametrize(
    ("attempt", "is_last_key", "timed_out"),
    [(1, True, False), (0, False, False), (0, True, True)],
    ids=["second_attempt", "other_keys_left", "timeout"],
)
def test_decide_key_fault_gives_a_busy_direct_provider_no_further_attempt(
    attempt: int, is_last_key: bool, timed_out: bool
) -> None:
    decision = decide_key_fault(
        kind="transient",
        base_cooldown_seconds=30,
        retry_after_seconds=None,
        topology=ProviderTopology.DIRECT,
        key_count=1,
        attempt=attempt,
        max_attempts=2,
        is_last_key=is_last_key,
        timed_out=timed_out,
    )
    assert not decision.should_retry


async def _create_byok_provider_and_model(
    app: FastAPI, *, email: str, slug: str, name: str, model_id: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    container = app.state.container
    async with container.session_factory() as session:
        user = await user_repo.get_user_by_email(session, email)
        assert user is not None
        catalog = ScopedCatalog(session, ByokUserScope(user.id), container.settings)
        provider = await catalog.create_provider(
            ProviderIn(
                slug=slug,
                name=name,
                protocol=ProviderProtocol.OPENAI_COMPATIBLE,
                base_url=PUBLIC_BYOK_BASE_URL,
                peak_rpm=600,
            )
        )
        await catalog.add_key(provider.id, ApiKeyIn(label="Primary Key", raw_key="byok-test-key-123456"))
        model = await catalog.create_model(
            ModelIn(
                provider_id=provider.id,
                model_id=model_id,
                label=f"{name} Flash",
                tier=ModelTier.FLASH,
                allow_auto_fallback=False,
            )
        )
        await session.commit()
        return user.id, provider.id, model.id


async def test_container_exposes_model_dispatcher(test_app: FastAPI) -> None:
    container = test_app.state.container
    assert isinstance(container.model_dispatcher, ModelDispatcher)
    assert "model_dispatcher" in {f.name for f in dataclasses.fields(container)}


async def test_model_dispatcher_preserves_ai_gateway_and_direct_attempt_limits(
    test_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _noop_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("app.services.provider_calls.asyncio.sleep", _noop_sleep)

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await register_contributor(client, email="dispatcher-test@test.example", username="dispatchertest")

    user_id, _gw_provider_id, gw_model_id = await _create_byok_provider_and_model(
        test_app,
        email="dispatcher-test@test.example",
        slug="openrouter",
        name="OpenRouter BYOK",
        model_id="openai/gpt-4o-mini",
    )
    _user_id, _direct_provider_id, direct_model_id = await _create_byok_provider_and_model(
        test_app,
        email="dispatcher-test@test.example",
        slug="openai",
        name="OpenAI Direct BYOK",
        model_id="gpt-4o-mini",
    )

    gateway_adapter = _RecordingAttemptAdapter(fail_times=2, error_kind="transient")
    install_fake_adapter(test_app, gateway_adapter)
    gw_result = await test_app.state.container.model_dispatcher.generate(
        user_id=user_id,
        primary_model_id=gw_model_id,
        asset=AssetInput(text_input=SAMPLE_TEXT_CONCEPT),
    )
    assert isinstance(gw_result, GenerationSuccess)
    assert len(gateway_adapter.timeouts) == 3
    assert gateway_adapter.timeouts[0] == 35.0
    assert gateway_adapter.timeouts[1] == 45.0
    assert gateway_adapter.timeouts[2] == 85.0

    direct_adapter = _RecordingAttemptAdapter(fail_times=2, error_kind="bad_output")
    install_fake_adapter(test_app, direct_adapter)
    direct_result = await test_app.state.container.model_dispatcher.generate(
        user_id=user_id,
        primary_model_id=direct_model_id,
        asset=AssetInput(text_input=SAMPLE_TEXT_CONCEPT),
    )
    assert isinstance(direct_result, GenerationFailure)
    assert len(direct_adapter.timeouts) == 2
    assert direct_adapter.timeouts == [85.0, 85.0]


async def test_connection_test_routes_dispatch_via_model_dispatcher(test_app: FastAPI) -> None:
    install_fake_adapter(test_app, FakeProviderAdapter())
    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        admin_login = await client.post(
            "/api/v1/auth/login",
            json={"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        )
        assert admin_login.status_code == 200, admin_login.text
        admin_headers = bearer_headers(admin_login.json()["access_token"])

        admin_connection_test = await client.post(
            "/api/v1/admin/test-connection",
            headers=admin_headers,
            json={"prompt": "hello"},
        )
        assert admin_connection_test.status_code == 200, admin_connection_test.text
        assert admin_connection_test.json()["status"] == "healthy"
        assert admin_connection_test.json()["success"] is True

        contrib_headers = await register_contributor(
            client, email="connection-test-contrib@test.example", username="conntestcontrib"
        )
        _user_id, provider_id, _model_id = await _create_byok_provider_and_model(
            test_app,
            email="connection-test-contrib@test.example",
            slug="openrouter",
            name="OpenRouter Connection Test",
            model_id="openai/gpt-4o-mini",
        )
        byok_connection_test = await client.post(
            f"/api/v1/byok/providers/{provider_id}/test",
            headers=contrib_headers,
            json={"prompt": "hello"},
        )
        assert byok_connection_test.status_code == 200, byok_connection_test.text
        assert byok_connection_test.json()["status"] == "healthy"
        assert byok_connection_test.json()["success"] is True
