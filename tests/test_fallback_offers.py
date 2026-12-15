"""Behavioral and domain tests for cross-Tier Fallback Offers (#3)."""

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.core.config import Settings
from app.domain.ai_gateway import (
    DiscoveryResult,
    InferenceSpec,
    ModelPair,
    PingSpec,
    VerifiedEndpoint,
    manual_fallback_pool,
    select_auto_fallbacks,
)
from app.domain.catalog_scope import PLATFORM_SCOPE
from app.main import create_app
from app.models import AIModel, AIProvider
from app.models.enums import ModelTier, PlanSlug, ProviderProtocol
from app.repositories import credit_repo, user_repo
from app.schemas.provider import ApiKeyIn, ModelIn, ProviderUpdate
from app.services import billing_service
from app.services.ai_adapters.base import AdapterError, ProviderAdapter
from app.services.ai_gateway import AIGateway
from app.services.catalog_service import ScopedCatalog
from app.worker.processor import BatchProcessor
from app.worker.queue import InProcessTaskQueue

ADMIN_EMAIL = "admin@test.example"
ADMIN_PASSWORD = "AdminPassword123!"
PUBLIC_BYOK_BASE_URL = "https://93.184.216.34/v1"
SAMPLE_TEXT_CONCEPT = "Minimalist ceramic coffee mug on a wooden desk in morning sunlight"
VALID_METADATA_JSON = json.dumps(
    {
        "pre_generation_audit": {
            "detected_modules": ["food"],
            "literal_visual_evidence": "Ceramic mug on oak desk",
            "ip_neutralization_check": "No logos",
            "commercial_concept": "Morning workspace routine",
            "category_and_title_strategy": "Drinks category",
            "keyword_strategy": "Literal nouns first",
        },
        "media_type": "Photos",
        "category": "Drinks",
        "title": "Minimalist ceramic coffee mug resting on oak wooden desk in warm morning sunlight",
        "keywords": "coffee, mug, ceramic, wooden, desk, morning, sunlight, drink, beverage, workspace",
    }
)


class FakeProviderAdapter:
    """Boundary double for ProviderAdapter returning deterministic metadata or transient failures."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail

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
        if self.fail:
            raise AdapterError("Upstream unavailable", kind="transient", http_status=503)
        return VALID_METADATA_JSON


def _install_fake_adapter(app: FastAPI, adapter: ProviderAdapter) -> None:
    container = app.state.container
    container.ai_gateway = AIGateway(
        container.session_factory,
        container.http,
        container.pacer,
        container.settings,
        adapters={
            ProviderProtocol.GEMINI_NATIVE: adapter,
            ProviderProtocol.OPENAI_COMPATIBLE: adapter,
            ProviderProtocol.ANTHROPIC_NATIVE: adapter,
        },
    )
    container.processor = BatchProcessor(
        container.session_factory,
        container.storage,
        container.ai_gateway,
        container.events,
    )
    assert isinstance(container.queue, InProcessTaskQueue)
    container.queue.processor = container.processor


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _test_settings() -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        storage_backend="memory",
        task_queue_backend="inprocess",
        cookie_secure=False,
        secret_key="test-secret-key-at-least-32-chars-long!!",
        encryption_key="test-encrypt-key-at-least-32-chars-long!",
        bootstrap_admin_email=ADMIN_EMAIL,
        bootstrap_admin_username="admin",
        bootstrap_admin_password=ADMIN_PASSWORD,
    )


async def _register_contributor(
    client: httpx.AsyncClient, *, email: str, username: str, password: str = "StrongPassword123!"
) -> dict[str, str]:
    res = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "username": username, "password": password},
    )
    assert res.status_code == 201, res.text
    return _bearer(res.json()["access_token"])


async def _activate_plan_by_email(app: FastAPI, email: str, plan_slug: PlanSlug) -> None:
    async with app.state.container.session_factory() as session:
        user = await user_repo.get_user_by_email(session, email)
        assert user is not None
        await billing_service.activate_plan(session, user, plan_slug)
        await session.commit()


async def _grant_credits_by_email(app: FastAPI, email: str, amount: int) -> None:
    async with app.state.container.session_factory() as session:
        user = await user_repo.get_user_by_email(session, email)
        assert user is not None
        await credit_repo.adjust(session, user.id, amount, "Test grant")
        await session.commit()


async def _credit_balance(client: httpx.AsyncClient, headers: dict[str, str]) -> int:
    res = await client.get("/api/v1/auth/me", headers=headers)
    assert res.status_code == 200, res.text
    return int(res.json()["credit_balance"])


async def _submit_and_drain_text_batch(
    client: httpx.AsyncClient,
    queue: InProcessTaskQueue,
    headers: dict[str, str],
    model_row_id: str,
) -> dict[str, Any]:
    res = await client.post(
        "/api/v1/batches",
        headers=headers,
        json={
            "input_mode": "text",
            "model_row_id": model_row_id,
            "text_input": SAMPLE_TEXT_CONCEPT,
        },
    )
    assert res.status_code == 201, res.text
    batch_id = res.json()["id"]
    await queue.drain()
    detail = await client.get(f"/api/v1/batches/{batch_id}", headers=headers)
    assert detail.status_code == 200, detail.text
    return dict(detail.json())


async def _platform_models_by_id(client: httpx.AsyncClient, headers: dict[str, str]) -> dict[str, dict[str, Any]]:
    res = await client.get("/api/v1/config/public", headers=headers)
    assert res.status_code == 200, res.text
    return {m["model_id"]: m for m in res.json()["models"] if m["platform"] is True}


@pytest.fixture
async def test_app() -> AsyncIterator[FastAPI]:
    app = create_app(_test_settings())
    async with app.router.lifespan_context(app):
        container = app.state.container
        async with container.session_factory() as session:
            platform_catalog = ScopedCatalog(session, PLATFORM_SCOPE, container.settings)
            providers = await platform_catalog.list_providers()
            gemini = next(p for p in providers if p.slug == "gemini")
            await platform_catalog.update_provider(gemini.id, ProviderUpdate(peak_rpm=600))
            await platform_catalog.add_key(
                gemini.id,
                ApiKeyIn(label="Primary Gemini Key", raw_key="platform-gemini-test-key-123456"),
            )
            await session.commit()
        yield app


async def test_fallback_offers_include_accessible_pro_tier_and_reprice_on_retry(
    test_app: FastAPI,
) -> None:
    fake_adapter = FakeProviderAdapter(fail=True)
    _install_fake_adapter(test_app, fake_adapter)
    queue = test_app.state.container.queue
    assert isinstance(queue, InProcessTaskQueue)

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Active Trial Contributor: Lite & Flash Batches exclude Pro Tier (Gemini 4 Argon).
        trial_headers = await _register_contributor(
            client, email="trial_fallback@test.example", username="trial_fallback"
        )
        platform = await _platform_models_by_id(client, trial_headers)

        trial_lite = await _submit_and_drain_text_batch(
            client, queue, trial_headers, platform["gemini-3.5-flash-lite"]["id"]
        )
        assert trial_lite["items"][0]["status"] == "failed"
        assert {o["label"] for o in trial_lite["items"][0]["available_fallbacks"]} == {
            "Gemini 4 Hydrogen",
            "Gemini 3.8 Flash",
        }

        trial_flash = await _submit_and_drain_text_batch(
            client, queue, trial_headers, platform["gemini-4-hydrogen"]["id"]
        )
        assert trial_flash["items"][0]["status"] == "failed"
        assert {o["label"] for o in trial_flash["items"][0]["available_fallbacks"]} == {
            "Gemini Lite",
            "Gemini 3.1 Lite",
        }

        # 2. Pro Plan Contributor: Lite & Flash Batches include Pro Tier (Gemini 4 Argon) and Retry reprices to 10.
        pro_email = "pro_fallback@test.example"
        pro_headers = await _register_contributor(client, email=pro_email, username="pro_fallback")
        await _activate_plan_by_email(test_app, pro_email, PlanSlug.PRO)
        pre_balance = await _credit_balance(client, pro_headers)

        pro_lite = await _submit_and_drain_text_batch(
            client, queue, pro_headers, platform["gemini-3.5-flash-lite"]["id"]
        )
        assert pro_lite["items"][0]["status"] == "failed"
        pro_lite_offers = {o["label"]: o for o in pro_lite["items"][0]["available_fallbacks"]}
        assert set(pro_lite_offers) == {"Gemini 4 Argon", "Gemini 4 Hydrogen", "Gemini 3.8 Flash"}
        assert pro_lite_offers["Gemini 4 Argon"]["tier"] == "pro"
        assert await _credit_balance(client, pro_headers) == pre_balance

        pro_flash = await _submit_and_drain_text_batch(
            client, queue, pro_headers, platform["gemini-4-hydrogen"]["id"]
        )
        assert pro_flash["items"][0]["status"] == "failed"
        assert {o["label"] for o in pro_flash["items"][0]["available_fallbacks"]} == {
            "Gemini 4 Argon",
            "Gemini Lite",
            "Gemini 3.1 Lite",
        }

        # Retry the failed Lite Tier Batch on the Pro Tier Fallback Offer: reprices to 10 Credits.
        fake_adapter.fail = False
        retry_res = await client.post(
            f"/api/v1/batches/{pro_lite['id']}/retry-failed",
            headers=pro_headers,
            json={"model_row_id": pro_lite_offers["Gemini 4 Argon"]["id"]},
        )
        assert retry_res.status_code == 200, retry_res.text
        await queue.drain()

        retried_detail = await client.get(f"/api/v1/batches/{pro_lite['id']}", headers=pro_headers)
        assert retried_detail.status_code == 200, retried_detail.text
        retried_item = retried_detail.json()["items"][0]
        assert retried_item["status"] == "completed"
        assert retried_item["model_label_used"] == "Gemini 4 Argon"
        assert retried_item["credits_reserved"] == 10
        assert await _credit_balance(client, pro_headers) == pre_balance - 10

        # 3. Agency Plan Contributor & Admin (on Trial Plan) include Pro Tier in Fallback Offers.
        fake_adapter.fail = True
        agency_email = "agency_fallback@test.example"
        agency_headers = await _register_contributor(client, email=agency_email, username="agency_fallback")
        await _activate_plan_by_email(test_app, agency_email, PlanSlug.AGENCY)
        agency_flash = await _submit_and_drain_text_batch(
            client, queue, agency_headers, platform["gemini-4-hydrogen"]["id"]
        )
        assert "Gemini 4 Argon" in {o["label"] for o in agency_flash["items"][0]["available_fallbacks"]}

        await _activate_plan_by_email(test_app, ADMIN_EMAIL, PlanSlug.TRIAL)
        await _grant_credits_by_email(test_app, ADMIN_EMAIL, 50)
        admin_login = await client.post(
            "/api/v1/auth/login",
            json={"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        )
        assert admin_login.status_code == 200, admin_login.text
        admin_headers = _bearer(admin_login.json()["access_token"])
        admin_flash = await _submit_and_drain_text_batch(
            client, queue, admin_headers, platform["gemini-4-hydrogen"]["id"]
        )
        assert "Gemini 4 Argon" in {o["label"] for o in admin_flash["items"][0]["available_fallbacks"]}

        # 4. BYOK Connection: active Trial Contributor's Lite BYOK Batch offers Pro BYOK Model, never Platform Models.
        prov_res = await client.post(
            "/api/v1/byok/providers",
            headers=trial_headers,
            json={
                "slug": "openai",
                "name": "Contributor Gateway",
                "protocol": "openai_compatible",
                "base_url": PUBLIC_BYOK_BASE_URL,
            },
        )
        assert prov_res.status_code == 201, prov_res.text
        provider_id = prov_res.json()["id"]

        key_res = await client.post(
            f"/api/v1/byok/providers/{provider_id}/keys",
            headers=trial_headers,
            json={"label": "Primary BYOK Key", "raw_key": "byok-secret-test-key-123456"},
        )
        assert key_res.status_code == 201, key_res.text

        byok_lite = await client.post(
            "/api/v1/byok/models",
            headers=trial_headers,
            json={
                "provider_id": provider_id,
                "model_id": "gpt-4o-mini",
                "label": "BYOK Lite",
                "tier": "lite",
            },
        )
        assert byok_lite.status_code == 201, byok_lite.text

        byok_pro = await client.post(
            "/api/v1/byok/models",
            headers=trial_headers,
            json={
                "provider_id": provider_id,
                "model_id": "gpt-5-pro",
                "label": "BYOK Pro",
                "tier": "pro",
            },
        )
        assert byok_pro.status_code == 201, byok_pro.text

        byok_batch = await _submit_and_drain_text_batch(client, queue, trial_headers, byok_lite.json()["id"])
        assert byok_batch["items"][0]["status"] == "failed"
        assert byok_batch["items"][0]["available_fallbacks"] == [
            {
                "id": byok_pro.json()["id"],
                "label": "BYOK Pro",
                "tier": "pro",
                "provider": "Contributor Gateway",
            }
        ]


def _make_provider(
    *,
    name: str,
    owner_user_id: uuid.UUID | None = None,
    is_active: bool = True,
) -> AIProvider:
    return AIProvider(
        id=uuid.uuid4(),
        owner_user_id=owner_user_id,
        slug="custom",
        name=name,
        protocol=ProviderProtocol.OPENAI_COMPATIBLE,
        base_url=PUBLIC_BYOK_BASE_URL,
        peak_rpm=60,
        use_proxy=False,
        custom_proxy_url="",
        is_active=is_active,
        sort_order=0,
    )


def _make_pair(
    provider: AIProvider,
    *,
    model_id: str,
    label: str,
    tier: ModelTier,
    fallback_priority: int = 10,
    allow_auto_fallback: bool = True,
    supports_vision: bool = True,
    is_active: bool = True,
) -> ModelPair:
    model = AIModel(
        id=uuid.uuid4(),
        provider_id=provider.id,
        model_id=model_id,
        label=label,
        tier=tier,
        thinking_level="high",
        fallback_priority=fallback_priority,
        allow_auto_fallback=allow_auto_fallback,
        supports_vision=supports_vision,
        supports_video=False,
        is_active=is_active,
        is_default=False,
    )
    return (model, provider)


def test_manual_fallback_pool_orders_same_tier_first_and_filters_candidates() -> None:
    platform_provider = _make_provider(name="Platform Gemini", owner_user_id=None, is_active=True)
    inactive_provider = _make_provider(name="Inactive Provider", owner_user_id=None, is_active=False)
    byok_owner_a = uuid.uuid4()
    byok_owner_b = uuid.uuid4()
    byok_provider_a = _make_provider(name="BYOK A", owner_user_id=byok_owner_a, is_active=True)
    byok_provider_b = _make_provider(name="BYOK B", owner_user_id=byok_owner_b, is_active=True)

    primary_flash = _make_pair(
        platform_provider, model_id="flash-primary", label="Flash Primary", tier=ModelTier.FLASH, fallback_priority=1
    )
    attempted_flash = _make_pair(
        platform_provider,
        model_id="flash-attempted",
        label="Flash Attempted",
        tier=ModelTier.FLASH,
        fallback_priority=1,
    )
    flash_zeta = _make_pair(
        platform_provider,
        model_id="flash-zeta",
        label="Flash Zeta",
        tier=ModelTier.FLASH,
        fallback_priority=2,
        allow_auto_fallback=False,
    )
    flash_alpha = _make_pair(
        platform_provider,
        model_id="flash-alpha",
        label="Flash Alpha",
        tier=ModelTier.FLASH,
        fallback_priority=2,
        allow_auto_fallback=False,
    )
    flash_prime = _make_pair(
        platform_provider,
        model_id="flash-prime",
        label="Flash Prime",
        tier=ModelTier.FLASH,
        fallback_priority=1,
        allow_auto_fallback=False,
    )
    pro_beta = _make_pair(
        platform_provider, model_id="pro-beta", label="Pro Beta", tier=ModelTier.PRO, fallback_priority=1
    )
    pro_alpha = _make_pair(
        platform_provider, model_id="pro-alpha", label="Pro Alpha", tier=ModelTier.PRO, fallback_priority=1
    )
    pro_gamma = _make_pair(
        platform_provider, model_id="pro-gamma", label="Pro Gamma", tier=ModelTier.PRO, fallback_priority=3
    )
    lite_one = _make_pair(
        platform_provider, model_id="lite-one", label="Lite One", tier=ModelTier.LITE, fallback_priority=1
    )
    text_only_pro = _make_pair(
        platform_provider,
        model_id="pro-text",
        label="Pro Text Only",
        tier=ModelTier.PRO,
        fallback_priority=2,
        supports_vision=False,
    )
    inactive_model = _make_pair(
        platform_provider,
        model_id="pro-inactive",
        label="Pro Inactive",
        tier=ModelTier.PRO,
        fallback_priority=1,
        is_active=False,
    )
    inactive_provider_model = _make_pair(
        inactive_provider,
        model_id="pro-dead-provider",
        label="Pro Dead Provider",
        tier=ModelTier.PRO,
        fallback_priority=1,
    )
    byok_a_lite = _make_pair(
        byok_provider_a, model_id="byok-a-lite", label="BYOK A Lite", tier=ModelTier.LITE, fallback_priority=1
    )
    byok_a_pro = _make_pair(
        byok_provider_a, model_id="byok-a-pro", label="BYOK A Pro", tier=ModelTier.PRO, fallback_priority=1
    )
    byok_b_pro = _make_pair(
        byok_provider_b, model_id="byok-b-pro", label="BYOK B Pro", tier=ModelTier.PRO, fallback_priority=1
    )

    pool = [
        primary_flash,
        attempted_flash,
        pro_gamma,
        lite_one,
        flash_zeta,
        pro_beta,
        flash_alpha,
        pro_alpha,
        flash_prime,
        text_only_pro,
        inactive_model,
        inactive_provider_model,
        byok_a_lite,
        byok_a_pro,
        byok_b_pro,
    ]
    exclude_ids = {primary_flash[0].id, attempted_flash[0].id}

    vision_offers = manual_fallback_pool(pool, primary_flash, exclude_ids, needs_vision=True)
    assert [m.label for m, _ in vision_offers] == [
        "Flash Prime",
        "Flash Alpha",
        "Flash Zeta",
        "Pro Alpha",
        "Pro Beta",
        "Pro Gamma",
        "Lite One",
    ]

    text_offers = manual_fallback_pool(pool, primary_flash, exclude_ids, needs_vision=False)
    assert [m.label for m, _ in text_offers] == [
        "Flash Prime",
        "Flash Alpha",
        "Flash Zeta",
        "Pro Alpha",
        "Pro Beta",
        "Pro Text Only",
        "Pro Gamma",
        "Lite One",
    ]

    # Lite Tier primary: same-Tier Lite first, then Pro, then Flash.
    lite_primary = _make_pair(
        platform_provider, model_id="lite-primary", label="Lite Primary", tier=ModelTier.LITE, fallback_priority=1
    )
    lite_pool = [lite_primary, lite_one, flash_prime, pro_alpha]
    lite_offers = manual_fallback_pool(lite_pool, lite_primary, {lite_primary[0].id}, needs_vision=True)
    assert [m.label for m, _ in lite_offers] == ["Lite One", "Pro Alpha", "Flash Prime"]

    # BYOK Connection A is isolated from both Platform Catalog and BYOK Connection B.
    byok_offers = manual_fallback_pool(pool, byok_a_lite, {byok_a_lite[0].id}, needs_vision=True)
    assert [m.label for m, _ in byok_offers] == ["BYOK A Pro"]

    # Auto-Fallback remains strictly same-Tier, same-catalog, and allow_auto_fallback=True.
    auto_fallbacks = select_auto_fallbacks(pool, primary_flash, needs_vision=True)
    assert [m.label for m, _ in auto_fallbacks] == ["Flash Attempted"]


async def test_fallback_offers_order_same_tier_before_higher_and_lower_tiers(
    test_app: FastAPI,
) -> None:
    fake_adapter = FakeProviderAdapter(fail=True)
    _install_fake_adapter(test_app, fake_adapter)
    queue = test_app.state.container.queue
    assert isinstance(queue, InProcessTaskQueue)

    # Register an unattempted same-Tier Flash Model (allow_auto_fallback=False) on Platform Gemini.
    async with test_app.state.container.session_factory() as session:
        platform_catalog = ScopedCatalog(session, PLATFORM_SCOPE, test_app.state.container.settings)
        gemini = next(p for p in await platform_catalog.list_providers() if p.slug == "gemini")
        await platform_catalog.create_model(
            ModelIn(
                provider_id=gemini.id,
                model_id="gemini-flash-manual",
                label="Gemini Flash Manual",
                tier=ModelTier.FLASH,
                fallback_priority=5,
                allow_auto_fallback=False,
            )
        )
        await session.commit()

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        pro_email = "ordering_pro@test.example"
        pro_headers = await _register_contributor(client, email=pro_email, username="ordering_pro")
        await _activate_plan_by_email(test_app, pro_email, PlanSlug.PRO)
        platform = await _platform_models_by_id(client, pro_headers)

        flash_batch = await _submit_and_drain_text_batch(
            client, queue, pro_headers, platform["gemini-4-hydrogen"]["id"]
        )
        assert flash_batch["items"][0]["status"] == "failed"
        assert [o["label"] for o in flash_batch["items"][0]["available_fallbacks"]] == [
            "Gemini Flash Manual",
            "Gemini 4 Argon",
            "Gemini Lite",
            "Gemini 3.1 Lite",
        ]


async def test_workspace_retry_dialog_copy_allows_any_available_fallback_model(
    test_app: FastAPI,
) -> None:
    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        headers = await _register_contributor(
            client, email="workspace_copy@test.example", username="workspace_copy"
        )
        res = await client.get("/", headers=headers)
        assert res.status_code == 200
        assert "Select an available fallback model to retry failed items." in res.text
        assert "same-tier or lower-tier" not in res.text
