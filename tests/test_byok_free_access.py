"""Behavioral tests for blocking Platform Catalog access on the BYOK Free Plan (#6)."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.core.config import Settings
from app.db.base import utcnow
from app.domain.ai_gateway import DiscoveryResult, InferenceSpec, PingSpec, VerifiedEndpoint
from app.domain.catalog_scope import PLATFORM_SCOPE, ByokUserScope
from app.main import create_app
from app.models.enums import KeySource, ModelTier, PlanSlug, ProviderProtocol
from app.repositories import provider_repo, user_repo
from app.schemas.provider import ApiKeyIn, ModelIn, ProviderIn, ProviderUpdate
from app.services import auth_service, billing_service
from app.services.ai_adapters.base import AdapterError, ProviderAdapter
from app.services.ai_gateway import AIGateway
from app.services.catalog_service import ScopedCatalog
from app.worker.processor import BatchProcessor
from app.worker.queue import InProcessTaskQueue

BYOK_FREE_DENIAL_REASON = (
    "The BYOK Free plan is limited to BYOK Connections and does not include "
    "Platform Catalog models. Use a BYOK Connection in API Connections or "
    "upgrade to a paid plan."
)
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
    """Boundary double for ProviderAdapter returning deterministic output or transient errors."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.entered: asyncio.Event | None = None
        self.release: asyncio.Event | None = None

    async def discover(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, *, timeout_s: float | None = None
    ) -> DiscoveryResult:
        return DiscoveryResult(models=[], vision_map={})

    async def ping(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: PingSpec, *, timeout_s: float | None = None
    ) -> str:
        return "ok"

    async def complete(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: InferenceSpec
    ) -> str:
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            await self.release.wait()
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


async def _activate_plan_by_email(app: FastAPI, email: str, plan_slug: PlanSlug) -> None:
    async with app.state.container.session_factory() as session:
        user = await user_repo.get_user_by_email(session, email)
        assert user is not None
        await billing_service.activate_plan(session, user, plan_slug)
        await session.commit()


async def _register_contributor(
    client: httpx.AsyncClient, *, email: str, username: str, password: str = "StrongPassword123!"
) -> dict[str, str]:
    res = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "username": username, "password": password},
    )
    assert res.status_code == 201, res.text
    return _bearer(res.json()["access_token"])


async def _add_byok_model_via_api(client: httpx.AsyncClient, headers: dict[str, str]) -> dict[str, Any]:
    prov_res = await client.post(
        "/api/v1/byok/providers",
        headers=headers,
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
        headers=headers,
        json={"label": "Primary BYOK Key", "raw_key": "byok-secret-test-key-123456"},
    )
    assert key_res.status_code == 201, key_res.text

    model_res = await client.post(
        "/api/v1/byok/models",
        headers=headers,
        json={
            "provider_id": provider_id,
            "model_id": "gpt-4o-mini",
            "label": "BYOK Mini",
            "tier": "flash",
        },
    )
    assert model_res.status_code == 201, model_res.text
    return dict(model_res.json())


def _test_settings() -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        storage_backend="memory",
        task_queue_backend="inprocess",
        secret_key="test-secret-key-at-least-32-chars-long!!",
        encryption_key="test-encrypt-key-at-least-32-chars-long!",
        bootstrap_admin_email=ADMIN_EMAIL,
        bootstrap_admin_username="admin",
        bootstrap_admin_password=ADMIN_PASSWORD,
    )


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


async def test_check_model_access_denies_platform_catalog_on_byok_free(test_app: FastAPI) -> None:
    container = test_app.state.container
    async with container.session_factory() as session:
        contributor = await auth_service.register(
            session,
            container.settings,
            "contributor@test.example",
            "contributor_one",
            "StrongPassword123!",
        )
        await billing_service.activate_plan(session, contributor, PlanSlug.BYOK_FREE)

        byok_catalog = ScopedCatalog(session, ByokUserScope(contributor.id), container.settings)
        byok_provider_out = await byok_catalog.create_provider(
            ProviderIn(
                slug="openai",
                name="Contributor Gateway",
                protocol=ProviderProtocol.OPENAI_COMPATIBLE,
                base_url=PUBLIC_BYOK_BASE_URL,
            )
        )
        await byok_catalog.add_key(
            byok_provider_out.id,
            ApiKeyIn(label="Contributor Key", raw_key="byok-test-secret-key-123456"),
        )
        byok_model_out = await byok_catalog.create_model(
            ModelIn(
                provider_id=byok_provider_out.id,
                model_id="gpt-4o-mini",
                label="BYOK Mini",
                tier=ModelTier.FLASH,
            )
        )
        await session.commit()

        cfg = await provider_repo.get_settings_row(session)
        platform_pairs = await provider_repo.list_models(session, PLATFORM_SCOPE, active_only=True)
        tier_pairs = {
            ModelTier.LITE: next(
                (m, p) for m, p in platform_pairs if p.slug == "gemini" and m.tier == ModelTier.LITE
            ),
            ModelTier.FLASH: next(
                (m, p) for m, p in platform_pairs if p.slug == "gemini" and m.tier == ModelTier.FLASH
            ),
            ModelTier.PRO: next(
                (m, p) for m, p in platform_pairs if p.slug == "gemini" and m.tier == ModelTier.PRO
            ),
        }
        expected_costs = {
            ModelTier.LITE: 2,
            ModelTier.FLASH: 5,
            ModelTier.PRO: 10,
        }

        assert contributor.credit_balance == 20
        trial_states = [
            utcnow() + timedelta(days=7),
            utcnow() - timedelta(days=1),
            None,
        ]
        for trial_expires_at in trial_states:
            contributor.trial_expires_at = trial_expires_at
            for tier, (model, provider) in tier_pairs.items():
                access = await billing_service.check_model_access(session, contributor, cfg, model, provider)
                assert access.allowed is False
                assert access.key_source == KeySource.PLATFORM
                assert access.cost == expected_costs[tier]
                assert access.reason == BYOK_FREE_DENIAL_REASON

        byok_pair = await provider_repo.get_model_with_provider(session, byok_model_out.id)
        assert byok_pair is not None
        byok_model, byok_provider = byok_pair
        contributor.trial_expires_at = None

        cfg.allow_free_byok = True
        byok_allowed = await billing_service.check_model_access(
            session, contributor, cfg, byok_model, byok_provider
        )
        assert byok_allowed == billing_service.Access(True, "", 0, KeySource.BYOK)

        cfg.allow_free_byok = False
        byok_denied = await billing_service.check_model_access(
            session, contributor, cfg, byok_model, byok_provider
        )
        assert byok_denied == billing_service.Access(False, "BYOK requires an active plan.", 0, KeySource.BYOK)
        cfg.allow_free_byok = True

        admin = await user_repo.get_user_by_email(session, ADMIN_EMAIL)
        assert admin is not None
        await billing_service.activate_plan(session, admin, PlanSlug.BYOK_FREE)
        for tier, (model, provider) in tier_pairs.items():
            admin_access = await billing_service.check_model_access(session, admin, cfg, model, provider)
            assert admin_access == billing_service.Access(True, "", expected_costs[tier], KeySource.PLATFORM)


async def test_public_config_locks_platform_models_and_keeps_byok_unlocked_for_byok_free(
    test_app: FastAPI,
) -> None:
    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        contributor_email = "catalog_contributor@test.example"
        headers = await _register_contributor(client, email=contributor_email, username="catalog_contrib")
        byok_model = await _add_byok_model_via_api(client, headers)

        await _activate_plan_by_email(test_app, contributor_email, PlanSlug.BYOK_FREE)

        me_res = await client.get("/api/v1/auth/me", headers=headers)
        assert me_res.status_code == 200
        assert me_res.json()["credit_balance"] == 20

        cfg_res = await client.get("/api/v1/config/public", headers=headers)
        assert cfg_res.status_code == 200
        models = cfg_res.json()["models"]

        platform_models = [m for m in models if m["platform"] is True]
        assert {m["tier"] for m in platform_models} == {"lite", "flash", "pro"}
        assert all(m["locked"] is True for m in platform_models)

        byok_entries = [m for m in models if m["platform"] is False]
        assert len(byok_entries) == 1
        assert byok_entries[0]["id"] == byok_model["id"]
        assert byok_entries[0]["locked"] is False
        assert byok_entries[0]["credit_cost"] == 0

        await _activate_plan_by_email(test_app, ADMIN_EMAIL, PlanSlug.BYOK_FREE)
        admin_login = await client.post(
            "/api/v1/auth/login",
            json={"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        )
        assert admin_login.status_code == 200
        admin_cfg = await client.get("/api/v1/config/public", headers=_bearer(admin_login.json()["access_token"]))
        assert admin_cfg.status_code == 200
        admin_platform_models = [m for m in admin_cfg.json()["models"] if m["platform"] is True]
        assert {m["tier"] for m in admin_platform_models} == {"lite", "flash", "pro"}
        assert all(m["locked"] is False for m in admin_platform_models)


async def test_batch_submit_retry_and_regenerate_reject_platform_models_on_byok_free(
    test_app: FastAPI,
) -> None:
    fake_adapter = FakeProviderAdapter(fail=True)
    _install_fake_adapter(test_app, fake_adapter)
    queue = test_app.state.container.queue
    assert isinstance(queue, InProcessTaskQueue)

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        contributor_email = "batch_contributor@test.example"
        headers = await _register_contributor(client, email=contributor_email, username="batch_contrib")
        byok_model = await _add_byok_model_via_api(client, headers)

        cfg_res = await client.get("/api/v1/config/public", headers=headers)
        assert cfg_res.status_code == 200
        platform_by_tier = {
            tier: next(m for m in cfg_res.json()["models"] if m["platform"] is True and m["tier"] == tier)
            for tier in ("lite", "flash", "pro")
        }

        # Batch 1 on Trial fails and refunds its 2-credit Reservation.
        b1_res = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={
                "input_mode": "text",
                "model_row_id": platform_by_tier["lite"]["id"],
                "text_input": SAMPLE_TEXT_CONCEPT,
            },
        )
        assert b1_res.status_code == 201, b1_res.text
        batch1_id = b1_res.json()["id"]
        await queue.drain()

        b1_detail = await client.get(f"/api/v1/batches/{batch1_id}", headers=headers)
        assert b1_detail.status_code == 200
        assert b1_detail.json()["status"] == "failed"
        assert (await client.get("/api/v1/auth/me", headers=headers)).json()["credit_balance"] == 20

        # Batch 2 on Trial completes and consumes 2 Credits (18 remaining).
        fake_adapter.fail = False
        b2_res = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={
                "input_mode": "text",
                "model_row_id": platform_by_tier["lite"]["id"],
                "text_input": SAMPLE_TEXT_CONCEPT,
            },
        )
        assert b2_res.status_code == 201, b2_res.text
        batch2_id = b2_res.json()["id"]
        await queue.drain()

        b2_detail = await client.get(f"/api/v1/batches/{batch2_id}", headers=headers)
        assert b2_detail.status_code == 200
        assert b2_detail.json()["status"] == "completed"
        assert (await client.get("/api/v1/auth/me", headers=headers)).json()["credit_balance"] == 18

        # Move Contributor to BYOK Free with 18 unused Credits still on balance.
        await _activate_plan_by_email(test_app, contributor_email, PlanSlug.BYOK_FREE)

        for tier in ("lite", "flash", "pro"):
            submit_res = await client.post(
                "/api/v1/batches",
                headers=headers,
                json={
                    "input_mode": "text",
                    "model_row_id": platform_by_tier[tier]["id"],
                    "text_input": SAMPLE_TEXT_CONCEPT,
                },
            )
            assert submit_res.status_code == 403
            assert "BYOK Free" in submit_res.text
            assert "BYOK Connection" in submit_res.text
            assert (await client.get("/api/v1/auth/me", headers=headers)).json()["credit_balance"] == 18

        for retry_payload in ({}, {"model_row_id": platform_by_tier["flash"]["id"]}):
            retry_res = await client.post(
                f"/api/v1/batches/{batch1_id}/retry-failed",
                headers=headers,
                json=retry_payload,
            )
            assert retry_res.status_code == 403
            assert (await client.get("/api/v1/auth/me", headers=headers)).json()["credit_balance"] == 18

        regen_res = await client.post(
            f"/api/v1/batches/{batch2_id}/regenerate",
            headers=headers,
            json={},
        )
        assert regen_res.status_code == 403
        assert (await client.get("/api/v1/auth/me", headers=headers)).json()["credit_balance"] == 18

        # Submitting with the Contributor's own BYOK Connection Model still succeeds at 0 Credit cost.
        byok_batch_res = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={
                "input_mode": "text",
                "model_row_id": byok_model["id"],
                "text_input": SAMPLE_TEXT_CONCEPT,
            },
        )
        assert byok_batch_res.status_code == 201, byok_batch_res.text
        byok_batch_id = byok_batch_res.json()["id"]
        await queue.drain()

        byok_detail = await client.get(f"/api/v1/batches/{byok_batch_id}", headers=headers)
        assert byok_detail.status_code == 200
        assert byok_detail.json()["status"] == "completed"
        assert byok_detail.json()["key_source"] == "byok"
        assert byok_detail.json()["items"][0]["credits_reserved"] == 0
        assert (await client.get("/api/v1/auth/me", headers=headers)).json()["credit_balance"] == 18


async def test_batch_processor_excludes_platform_fallback_offers_on_byok_free(
    test_app: FastAPI,
) -> None:
    fake_adapter = FakeProviderAdapter(fail=True)
    _install_fake_adapter(test_app, fake_adapter)
    queue = test_app.state.container.queue
    assert isinstance(queue, InProcessTaskQueue)

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        contributor_email = "fallback_contributor@test.example"
        headers = await _register_contributor(client, email=contributor_email, username="fallback_contrib")

        cfg_res = await client.get("/api/v1/config/public", headers=headers)
        assert cfg_res.status_code == 200
        flash_model = next(
            m for m in cfg_res.json()["models"] if m["platform"] is True and m["model_id"] == "gemini-4-hydrogen"
        )

        # Control case on active Trial: exhausted Flash candidates produce Lite Fallback Offers.
        trial_res = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={
                "input_mode": "text",
                "model_row_id": flash_model["id"],
                "text_input": SAMPLE_TEXT_CONCEPT,
            },
        )
        assert trial_res.status_code == 201, trial_res.text
        await queue.drain()

        trial_detail = await client.get(f"/api/v1/batches/{trial_res.json()['id']}", headers=headers)
        assert trial_detail.status_code == 200
        trial_item = trial_detail.json()["items"][0]
        assert trial_item["status"] == "failed"
        assert {offer["label"] for offer in trial_item["available_fallbacks"]} == {
            "Gemini Lite",
            "Gemini 3.1 Lite",
        }

        # Mid-flight Plan change to BYOK Free: Fallback Offers exclude all Platform Catalog Models.
        fake_adapter.entered = asyncio.Event()
        fake_adapter.release = asyncio.Event()
        byok_free_res = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={
                "input_mode": "text",
                "model_row_id": flash_model["id"],
                "text_input": SAMPLE_TEXT_CONCEPT,
            },
        )
        assert byok_free_res.status_code == 201, byok_free_res.text
        await asyncio.wait_for(fake_adapter.entered.wait(), timeout=20.0)
        await _activate_plan_by_email(test_app, contributor_email, PlanSlug.BYOK_FREE)
        fake_adapter.release.set()
        await queue.drain()

        byok_free_detail = await client.get(f"/api/v1/batches/{byok_free_res.json()['id']}", headers=headers)
        assert byok_free_detail.status_code == 200
        byok_free_item = byok_free_detail.json()["items"][0]
        assert byok_free_item["status"] == "failed"
        assert byok_free_item["available_fallbacks"] == []
        assert (await client.get("/api/v1/auth/me", headers=headers)).json()["credit_balance"] == 20


