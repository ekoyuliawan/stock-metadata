"""Shared Local Mode test fixtures and ProviderAdapter boundary double."""

import asyncio
import contextlib
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from alembic.config import Config
from fastapi import FastAPI

from app.core.config import Settings
from app.db.base import Base
from app.db.session import create_engine
from app.domain.catalog_scope import PLATFORM_SCOPE
from app.domain.model_dispatcher import DiscoveryResult, InferenceSpec, PingSpec, VerifiedEndpoint
from app.main import create_app
from app.models.enums import PlanSlug, ProviderProtocol
from app.repositories import provider_repo, user_repo
from app.schemas.provider import ApiKeyIn, ProviderUpdate
from app.services import billing_service
from app.services.ai_adapters.base import AdapterError, ProviderAdapter
from app.services.catalog_service import ScopedCatalog
from app.services.model_dispatcher import ModelDispatcher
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
        "content_type": "Photos",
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
        return DiscoveryResult(model_ids=(), vision_map={})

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
            # It names a long wait, so the app gives up at once and no test waits for a further attempt.
            raise AdapterError("Upstream unavailable", kind="transient", http_status=503, retry_after_seconds=60.0)
        return VALID_METADATA_JSON


def _check_fake_adapter_protocol(adapter: FakeProviderAdapter) -> ProviderAdapter:
    return adapter


def install_fake_adapter(app: FastAPI, adapter: ProviderAdapter) -> None:
    container = app.state.container
    container.model_dispatcher = ModelDispatcher(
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
        container.batches,
        container.previews,
        container.model_dispatcher,
    )
    assert isinstance(container.queue, InProcessTaskQueue)
    container.queue.processor = container.processor


def bearer_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def allow_email_trial_credits(app: FastAPI) -> None:
    """For tests that sign up by email and spend the Trial Grant: by default only Google sign-ups get it."""
    async with app.state.container.session_factory() as session:
        (await provider_repo.get_settings_row(session)).trial_credits_google_only = False
        await session.commit()


async def activate_plan_by_email(app: FastAPI, email: str, plan_slug: PlanSlug) -> None:
    async with app.state.container.session_factory() as session:
        user = await user_repo.get_user_by_email(session, email)
        assert user is not None
        await billing_service.activate_plan(session, user, plan_slug)
        await session.commit()


async def register_contributor(
    client: httpx.AsyncClient, *, email: str, username: str, password: str = "StrongPassword123!"
) -> dict[str, str]:
    res = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "username": username, "password": password},
    )
    assert res.status_code == 201, res.text
    return bearer_headers(res.json()["access_token"])


async def credit_balance(client: httpx.AsyncClient, headers: dict[str, str]) -> int:
    res = await client.get("/api/v1/auth/me", headers=headers)
    assert res.status_code == 200, res.text
    return int(res.json()["credit_balance"])


def build_test_settings() -> Settings:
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


def build_local_file_settings(
    db_path: Path, transit_dir: Path, *, task_queue_backend: str = "inprocess"
) -> Settings:
    return build_test_settings().model_copy(
        update={
            "database_url": f"sqlite+aiosqlite:///{db_path.as_posix()}",
            "storage_backend": "local",
            "transit_storage_dir": str(transit_dir),
            "task_queue_backend": task_queue_backend,
        }
    )


def database_url_for(db_path: Path) -> str:
    """File-backed SQLite, or the throwaway PostgreSQL that `scripts/check.py postgres` provides."""
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{db_path.as_posix()}"


async def reset_schema(settings: Settings) -> None:
    """Empty schema on either dialect, so tests sharing one PostgreSQL database stay independent."""
    engine = create_engine(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()


async def bootstrap_sqlite_schema(settings: Settings) -> None:
    engine = create_engine(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()


async def stop_watchdog(app: FastAPI) -> None:
    container = app.state.container
    if container.watchdog_task is not None:
        container.watchdog_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await container.watchdog_task
        container.watchdog_task = None


def alembic_config_for(db_path: Path) -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    return cfg


@pytest.fixture
async def test_app(tmp_path: Path) -> AsyncIterator[FastAPI]:
    # File-backed, not ":memory:": StaticPool would hand requests and background Item tasks one shared connection.
    settings = build_test_settings().model_copy(update={"database_url": database_url_for(tmp_path / "test_app.db")})
    await reset_schema(settings)
    app = create_app(settings)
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
        await allow_email_trial_credits(app)
        yield app
