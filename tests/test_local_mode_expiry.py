"""Behavioral tests for Local Mode Inspection Proxy Expiry sweeps (#2)."""

import asyncio
import contextlib
import os
import sqlite3
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import StorageError
from app.db.base import Base, utcnow
from app.db.session import create_engine
from app.domain.catalog_scope import PLATFORM_SCOPE
from app.domain.media_proxy import PROXY_TTL
from app.main import create_app
from app.models import EphemeralAsset, GenerationBatch, GenerationItem
from app.models.enums import AssetStatus, BatchStatus, InputMode, ItemStatus, KeySource
from app.repositories import credit_repo, generation_repo, user_repo
from app.schemas.provider import ApiKeyIn, ProviderUpdate
from app.services.batch_state import STALE_PROCESSING
from app.services.catalog_service import ScopedCatalog
from app.services.transit_storage import LocalTransitStorage
from app.worker.queue import InProcessTaskQueue
from tests.conftest import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    FakeProviderAdapter,
    install_fake_adapter,
    register_contributor,
)

VALID_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _build_local_file_settings(
    db_path: Path, transit_dir: Path, *, task_queue_backend: str = "inprocess"
) -> Settings:
    return Settings(
        database_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        storage_backend="local",
        transit_storage_dir=str(transit_dir),
        task_queue_backend=task_queue_backend,
        secret_key="test-secret-key-at-least-32-chars-long!!",
        encryption_key="test-encrypt-key-at-least-32-chars-long!",
        bootstrap_admin_email=ADMIN_EMAIL,
        bootstrap_admin_username="admin",
        bootstrap_admin_password=ADMIN_PASSWORD,
    )


async def _bootstrap_sqlite_schema(settings: Settings) -> None:
    engine = create_engine(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()


async def _configure_platform_gemini_key(app: FastAPI) -> None:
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


async def _upload_inspection_proxy(
    client: httpx.AsyncClient, headers: dict[str, str], filename: str
) -> dict[str, object]:
    res = await client.post(
        "/api/v1/assets",
        headers={**headers, "X-Original-Filename": filename},
        content=VALID_PNG_BYTES,
    )
    assert res.status_code == 201, res.text
    return dict(res.json())


async def test_local_mode_startup_expires_stale_inspection_proxies_and_preserves_fresh_ones(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "startup.db"
    transit_dir = tmp_path / "transit"
    settings = _build_local_file_settings(db_path, transit_dir, task_queue_backend="inprocess")
    await _bootstrap_sqlite_schema(settings)

    contributor_email = "startup_expiry@test.example"
    pending_asset_id = uuid.uuid7()
    pending_key = ""

    # Session 1: upload Inspection Proxies and leave expired rows + orphan files in Transit.
    app1 = create_app(settings)
    async with app1.router.lifespan_context(app1):
        await _configure_platform_gemini_key(app1)
        transport1 = httpx.ASGITransport(app=app1)
        async with httpx.AsyncClient(transport=transport1, base_url="http://testserver") as client1:
            headers = await register_contributor(
                client1, email=contributor_email, username="startup_expiry_contrib"
            )
            expired_uploaded = await _upload_inspection_proxy(client1, headers, "expired_uploaded.png")
            fresh_uploaded = await _upload_inspection_proxy(client1, headers, "fresh_uploaded.png")

            expired_uploaded_id = uuid.UUID(str(expired_uploaded["id"]))
            fresh_uploaded_id = uuid.UUID(str(fresh_uploaded["id"]))

            async with app1.state.container.session_factory() as session:
                contributor = await user_repo.get_user_by_email(session, contributor_email)
                assert contributor is not None
                uploaded_row = await generation_repo.get_asset(session, expired_uploaded_id)
                assert uploaded_row is not None
                expired_uploaded_key = uploaded_row.storage_key
                uploaded_row.expires_at = utcnow() - timedelta(minutes=1)

                fresh_row = await generation_repo.get_asset(session, fresh_uploaded_id)
                assert fresh_row is not None
                fresh_uploaded_key = fresh_row.storage_key

                pending_key = f"u/{contributor.id}/{pending_asset_id}"
                await app1.state.container.storage.put(pending_key, VALID_PNG_BYTES, "image/png")
                session.add(
                    EphemeralAsset(
                        id=pending_asset_id,
                        user_id=contributor.id,
                        original_filename="expired_pending.png",
                        mime_type="image/png",
                        size_bytes=len(VALID_PNG_BYTES),
                        storage_key=pending_key,
                        status=AssetStatus.PENDING,
                        expires_at=utcnow() - timedelta(seconds=5),
                    )
                )
                await session.commit()

            orphan_dir = transit_dir / "u"
            orphan_dir.mkdir(parents=True, exist_ok=True)
            stale_orphan = orphan_dir / "stale_orphan.png"
            stale_orphan.write_bytes(VALID_PNG_BYTES)
            old_mtime = time.time() - (PROXY_TTL.total_seconds() + 120)
            os.utime(stale_orphan, (old_mtime, old_mtime))

            fresh_orphan = orphan_dir / "fresh_orphan.png"
            fresh_orphan.write_bytes(VALID_PNG_BYTES)

    # Session 2: Local Mode startup immediately sweeps expired Inspection Proxies & stale orphans.
    app2 = create_app(settings)
    async with app2.router.lifespan_context(app2):
        install_fake_adapter(app2, FakeProviderAdapter(fail=False))
        queue = app2.state.container.queue
        assert isinstance(queue, InProcessTaskQueue)

        async with app2.state.container.session_factory() as session:
            expired_uploaded_after = await generation_repo.get_asset(session, expired_uploaded_id)
            expired_pending_after = await generation_repo.get_asset(session, pending_asset_id)
            fresh_after = await generation_repo.get_asset(session, fresh_uploaded_id)

            assert expired_uploaded_after is not None
            assert expired_uploaded_after.status == AssetStatus.EXPIRED
            assert expired_uploaded_after.deleted_at is not None

            assert expired_pending_after is not None
            assert expired_pending_after.status == AssetStatus.EXPIRED
            assert expired_pending_after.deleted_at is not None

            assert fresh_after is not None
            assert fresh_after.status == AssetStatus.UPLOADED
            assert fresh_after.deleted_at is None

        assert await app2.state.container.storage.get(expired_uploaded_key) is None
        assert await app2.state.container.storage.get(pending_key) is None
        assert await app2.state.container.storage.get(fresh_uploaded_key) == VALID_PNG_BYTES
        assert not stale_orphan.exists()
        assert fresh_orphan.exists()

        transport2 = httpx.ASGITransport(app=app2)
        async with httpx.AsyncClient(transport=transport2, base_url="http://testserver") as client2:
            cfg_res = await client2.get("/api/v1/config/public", headers=headers)
            assert cfg_res.status_code == 200, cfg_res.text
            lite_model = next(
                m for m in cfg_res.json()["models"] if m["platform"] is True and m["tier"] == "lite"
            )

            expired_submit = await client2.post(
                "/api/v1/batches",
                headers=headers,
                json={
                    "input_mode": "media",
                    "model_row_id": lite_model["id"],
                    "asset_ids": [str(expired_uploaded_id)],
                },
            )
            assert expired_submit.status_code == 409, expired_submit.text

            fresh_submit = await client2.post(
                "/api/v1/batches",
                headers=headers,
                json={
                    "input_mode": "media",
                    "model_row_id": lite_model["id"],
                    "asset_ids": [str(fresh_uploaded_id)],
                },
            )
            assert fresh_submit.status_code == 201, fresh_submit.text
            await queue.drain()

            batch_detail = await client2.get(
                f"/api/v1/batches/{fresh_submit.json()['id']}", headers=headers
            )
            assert batch_detail.status_code == 200, batch_detail.text
            assert batch_detail.json()["status"] == "completed"
            assert batch_detail.json()["items"][0]["status"] == "completed"


async def test_local_mode_watchdog_periodically_expires_inspection_proxies(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "watchdog.db"
    transit_dir = tmp_path / "transit"
    settings = _build_local_file_settings(db_path, transit_dir, task_queue_backend="inprocess")
    await _bootstrap_sqlite_schema(settings)

    app = create_app(settings)
    async with app.router.lifespan_context(app):
        container = app.state.container
        if container.watchdog_task is not None:
            container.watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await container.watchdog_task
            container.watchdog_task = None

        await _configure_platform_gemini_key(app)
        fake_adapter = FakeProviderAdapter(fail=True)
        install_fake_adapter(app, fake_adapter)
        queue = container.queue
        assert isinstance(queue, InProcessTaskQueue)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            contributor_email = "watchdog_expiry@test.example"
            headers = await register_contributor(
                client, email=contributor_email, username="watchdog_expiry_contrib"
            )
            failed_proxy = await _upload_inspection_proxy(client, headers, "failed_item_proxy.png")
            fresh_proxy = await _upload_inspection_proxy(client, headers, "fresh_proxy.png")
            failed_proxy_id = uuid.UUID(str(failed_proxy["id"]))
            fresh_proxy_id = uuid.UUID(str(fresh_proxy["id"]))

            cfg_res = await client.get("/api/v1/config/public", headers=headers)
            assert cfg_res.status_code == 200, cfg_res.text
            lite_model = next(
                m for m in cfg_res.json()["models"] if m["platform"] is True and m["tier"] == "lite"
            )

            # Submit a media Batch that fails so its Inspection Proxy remains in Transit for Retry.
            batch_res = await client.post(
                "/api/v1/batches",
                headers=headers,
                json={
                    "input_mode": "media",
                    "model_row_id": lite_model["id"],
                    "asset_ids": [str(failed_proxy_id)],
                },
            )
            assert batch_res.status_code == 201, batch_res.text
            failed_batch_id = batch_res.json()["id"]
            await queue.drain()

            # Simulate 30 minutes elapsing for the failed proxy + add an expired PENDING proxy & stale orphan.
            pending_asset_id = uuid.uuid7()
            async with container.session_factory() as session:
                contributor = await user_repo.get_user_by_email(session, contributor_email)
                assert contributor is not None
                failed_row = await generation_repo.get_asset(session, failed_proxy_id)
                assert failed_row is not None
                assert failed_row.status == AssetStatus.UPLOADED
                failed_proxy_key = failed_row.storage_key
                failed_row.expires_at = utcnow() - timedelta(seconds=10)

                fresh_row = await generation_repo.get_asset(session, fresh_proxy_id)
                assert fresh_row is not None
                fresh_proxy_key = fresh_row.storage_key

                pending_key = f"u/{contributor.id}/{pending_asset_id}"
                await container.storage.put(pending_key, VALID_PNG_BYTES, "image/png")
                session.add(
                    EphemeralAsset(
                        id=pending_asset_id,
                        user_id=contributor.id,
                        original_filename="watchdog_pending.png",
                        mime_type="image/png",
                        size_bytes=len(VALID_PNG_BYTES),
                        storage_key=pending_key,
                        status=AssetStatus.PENDING,
                        expires_at=utcnow() - timedelta(seconds=10),
                    )
                )
                await session.commit()

            orphan_dir = transit_dir / "u"
            orphan_dir.mkdir(parents=True, exist_ok=True)
            stale_orphan = orphan_dir / "watchdog_stale_orphan.png"
            stale_orphan.write_bytes(VALID_PNG_BYTES)
            old_mtime = time.time() - (PROXY_TTL.total_seconds() + 120)
            os.utime(stale_orphan, (old_mtime, old_mtime))

            fresh_orphan = orphan_dir / "watchdog_fresh_orphan.png"
            fresh_orphan.write_bytes(VALID_PNG_BYTES)

            # Start the Local Mode watchdog on a short interval and wait for Expiry to complete.
            container.start_watchdog(interval_seconds=0.02)
            async with asyncio.timeout(3.0):
                while True:
                    async with container.session_factory() as session:
                        row = await generation_repo.get_asset(session, failed_proxy_id)
                        if row is not None and row.status == AssetStatus.EXPIRED:
                            break
                    await asyncio.sleep(0.01)

            async with container.session_factory() as session:
                expired_uploaded_after = await generation_repo.get_asset(session, failed_proxy_id)
                expired_pending_after = await generation_repo.get_asset(session, pending_asset_id)
                fresh_after = await generation_repo.get_asset(session, fresh_proxy_id)

                assert expired_uploaded_after is not None
                assert expired_uploaded_after.status == AssetStatus.EXPIRED
                assert expired_uploaded_after.deleted_at is not None

                assert expired_pending_after is not None
                assert expired_pending_after.status == AssetStatus.EXPIRED
                assert expired_pending_after.deleted_at is not None

                assert fresh_after is not None
                assert fresh_after.status == AssetStatus.UPLOADED
                assert fresh_after.deleted_at is None

            assert await container.storage.get(failed_proxy_key) is None
            assert await container.storage.get(pending_key) is None
            assert await container.storage.get(fresh_proxy_key) == VALID_PNG_BYTES
            assert not stale_orphan.exists()
            assert fresh_orphan.exists()

            # Retrying the failed Batch is now rejected (409) because the Inspection Proxy underwent Expiry.
            fake_adapter.fail = False
            retry_res = await client.post(
                f"/api/v1/batches/{failed_batch_id}/retry-failed",
                headers=headers,
                json={},
            )
            assert retry_res.status_code == 409, retry_res.text


async def _seed_inflight_batch_and_item(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    updated_at_offset: timedelta,
    reserve_credits: int = 2,
) -> tuple[uuid.UUID, uuid.UUID]:
    ts = utcnow() - updated_at_offset
    batch = GenerationBatch(
        id=uuid.uuid7(),
        user_id=user_id,
        input_mode=InputMode.TEXT,
        key_source=KeySource.PLATFORM,
        status=BatchStatus.PROCESSING,
        total_items=1,
        started_at=ts,
        updated_at=ts,
    )
    session.add(batch)
    await session.flush()
    item = GenerationItem(
        id=uuid.uuid7(),
        batch_id=batch.id,
        user_id=user_id,
        text_input="Stale inflight concept",
        status=ItemStatus.PROCESSING,
        credits_reserved=reserve_credits,
        credits_refunded=False,
        updated_at=ts,
    )
    session.add(item)
    await session.flush()
    if reserve_credits > 0:
        await credit_repo.reserve_item(
            session,
            user_id=user_id,
            cost=reserve_credits,
            batch_id=batch.id,
            item_id=item.id,
        )
    return batch.id, item.id


async def test_local_mode_expiry_uses_commit_with_retry_and_isolates_errors_from_startup_and_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "resilience.db"
    transit_dir = tmp_path / "transit"
    settings = _build_local_file_settings(db_path, transit_dir, task_queue_backend="inprocess")
    await _bootstrap_sqlite_schema(settings)

    contributor_email = "resilience_expiry@test.example"

    # Part A: commit_with_retry retries a transient SQLite lock error during Local Mode Expiry.
    app1 = create_app(settings)
    async with app1.router.lifespan_context(app1):
        container1 = app1.state.container
        if container1.watchdog_task is not None:
            container1.watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await container1.watchdog_task
            container1.watchdog_task = None

        transport1 = httpx.ASGITransport(app=app1)
        async with httpx.AsyncClient(transport=transport1, base_url="http://testserver") as client1:
            headers = await register_contributor(
                client1, email=contributor_email, username="resilience_contrib"
            )
            uploaded = await _upload_inspection_proxy(client1, headers, "lock_retry_proxy.png")
            lock_asset_id = uuid.UUID(str(uploaded["id"]))

        async with container1.session_factory() as session:
            asset_row = await generation_repo.get_asset(session, lock_asset_id)
            assert asset_row is not None
            lock_asset_key = asset_row.storage_key
            asset_row.expires_at = utcnow() - timedelta(minutes=2)
            await session.commit()

        commit_attempts = 0
        real_session_factory = container1.session_factory

        @contextlib.asynccontextmanager
        async def _flaky_commit_session() -> Any:
            async with real_session_factory() as session:
                real_commit = session.commit

                async def _commit_once_locked() -> None:
                    nonlocal commit_attempts
                    commit_attempts += 1
                    if commit_attempts == 1:
                        raise DBAPIError(
                            "COMMIT",
                            {},
                            sqlite3.OperationalError("database is locked"),
                        )
                    await real_commit()

                monkeypatch.setattr(session, "commit", _commit_once_locked)
                yield session

        container1.session_factory = _flaky_commit_session
        expired_count = await container1.expire_inspection_proxies()
        container1.session_factory = real_session_factory

        assert expired_count >= 1
        assert commit_attempts == 2
        assert await container1.storage.get(lock_asset_key) is None
        async with container1.session_factory() as session:
            persisted = await generation_repo.get_asset(session, lock_asset_id)
            assert persisted is not None
            assert persisted.status == AssetStatus.EXPIRED

            contributor = await user_repo.get_user_by_email(session, contributor_email)
            assert contributor is not None
            contributor_id = contributor.id
            # Seed a stranded in-flight Item for Part B (startup fault isolation).
            _, startup_item_id = await _seed_inflight_batch_and_item(
                session,
                user_id=contributor_id,
                updated_at_offset=timedelta(seconds=30),
                reserve_credits=2,
            )
            await session.commit()

    # Part B & C: Expiry errors (sweep_orphans StorageError) do not crash startup or block Recovery.
    sweep_fault_calls = 0

    async def _failing_sweep_orphans(self: LocalTransitStorage, max_age: timedelta) -> int:
        nonlocal sweep_fault_calls
        _ = (self, max_age)
        sweep_fault_calls += 1
        raise StorageError("Simulated transit volume I/O fault")

    monkeypatch.setattr(LocalTransitStorage, "sweep_orphans", _failing_sweep_orphans)

    app2 = create_app(settings)
    async with app2.router.lifespan_context(app2):
        assert sweep_fault_calls == 1
        container2 = app2.state.container
        if container2.watchdog_task is not None:
            container2.watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await container2.watchdog_task
            container2.watchdog_task = None

        transport2 = httpx.ASGITransport(app=app2)
        async with httpx.AsyncClient(transport=transport2, base_url="http://testserver") as client2:
            health_res = await client2.get("/api/v1/config/public", headers=headers)
            assert health_res.status_code == 200

        async with container2.session_factory() as session:
            startup_item = await generation_repo.get_item(session, startup_item_id)
            assert startup_item is not None
            assert startup_item.status == ItemStatus.FAILED
            assert startup_item.error_code == "interrupted"
            assert startup_item.credits_refunded is True

            # Seed a stale in-flight Item for Part C (watchdog fault isolation).
            _, watchdog_item_id = await _seed_inflight_batch_and_item(
                session,
                user_id=contributor_id,
                updated_at_offset=STALE_PROCESSING + timedelta(minutes=2),
                reserve_credits=2,
            )
            await session.commit()

        container2.start_watchdog(interval_seconds=0.02)
        async with asyncio.timeout(3.0):
            while True:
                async with container2.session_factory() as session:
                    item = await generation_repo.get_item(session, watchdog_item_id)
                    if item is not None and item.status == ItemStatus.FAILED:
                        break
                await asyncio.sleep(0.01)

        assert sweep_fault_calls >= 2
        async with container2.session_factory() as session:
            recovered_item = await generation_repo.get_item(session, watchdog_item_id)
            assert recovered_item is not None
            assert recovered_item.status == ItemStatus.FAILED
            assert recovered_item.error_code == "interrupted"
            assert recovered_item.credits_refunded is True


async def test_production_mode_skips_expiry_on_web_startup_and_watchdog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "prod_mode.db"
    transit_dir = tmp_path / "transit"
    local_seed_settings = _build_local_file_settings(db_path, transit_dir, task_queue_backend="inprocess")
    await _bootstrap_sqlite_schema(local_seed_settings)

    contributor_email = "prod_mode_expiry@test.example"
    pending_asset_id = uuid.uuid7()

    # Seed expired Inspection Proxies, a stale orphan file, and a stale in-flight Item.
    seed_app = create_app(local_seed_settings)
    async with seed_app.router.lifespan_context(seed_app):
        transport = httpx.ASGITransport(app=seed_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            headers = await register_contributor(
                client, email=contributor_email, username="prod_mode_contrib"
            )
            uploaded = await _upload_inspection_proxy(client, headers, "prod_expired_uploaded.png")
            uploaded_asset_id = uuid.UUID(str(uploaded["id"]))

        async with seed_app.state.container.session_factory() as session:
            contributor = await user_repo.get_user_by_email(session, contributor_email)
            assert contributor is not None
            uploaded_row = await generation_repo.get_asset(session, uploaded_asset_id)
            assert uploaded_row is not None
            uploaded_key = uploaded_row.storage_key
            uploaded_row.expires_at = utcnow() - timedelta(minutes=5)

            pending_key = f"u/{contributor.id}/{pending_asset_id}"
            await seed_app.state.container.storage.put(pending_key, VALID_PNG_BYTES, "image/png")
            session.add(
                EphemeralAsset(
                    id=pending_asset_id,
                    user_id=contributor.id,
                    original_filename="prod_expired_pending.png",
                    mime_type="image/png",
                    size_bytes=len(VALID_PNG_BYTES),
                    storage_key=pending_key,
                    status=AssetStatus.PENDING,
                    expires_at=utcnow() - timedelta(minutes=5),
                )
            )
            _, stale_item_id = await _seed_inflight_batch_and_item(
                session,
                user_id=contributor.id,
                updated_at_offset=STALE_PROCESSING + timedelta(minutes=2),
                reserve_credits=2,
            )
            await session.commit()

        orphan_dir = transit_dir / "u"
        orphan_dir.mkdir(parents=True, exist_ok=True)
        stale_orphan = orphan_dir / "prod_stale_orphan.png"
        stale_orphan.write_bytes(VALID_PNG_BYTES)
        old_mtime = time.time() - (PROXY_TTL.total_seconds() + 120)
        os.utime(stale_orphan, (old_mtime, old_mtime))

    # Double only the external Taskiq Redis broker boundary; run real Production Mode lifespan & watchdog.
    monkeypatch.setattr("app.worker.main.broker.startup", AsyncMock())
    monkeypatch.setattr("app.worker.main.broker.shutdown", AsyncMock())

    prod_settings = _build_local_file_settings(db_path, transit_dir, task_queue_backend="taskiq")
    prod_app = create_app(prod_settings)
    async with prod_app.router.lifespan_context(prod_app):
        container = prod_app.state.container
        if container.watchdog_task is not None:
            container.watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await container.watchdog_task
            container.watchdog_task = None

        # Startup in Production Mode must NOT run Expiry.
        async with container.session_factory() as session:
            up_after_startup = await generation_repo.get_asset(session, uploaded_asset_id)
            pend_after_startup = await generation_repo.get_asset(session, pending_asset_id)
            assert up_after_startup is not None
            assert up_after_startup.status == AssetStatus.UPLOADED
            assert up_after_startup.deleted_at is None
            assert pend_after_startup is not None
            assert pend_after_startup.status == AssetStatus.PENDING
            assert pend_after_startup.deleted_at is None
        assert await container.storage.get(uploaded_key) == VALID_PNG_BYTES
        assert await container.storage.get(pending_key) == VALID_PNG_BYTES
        assert stale_orphan.exists()

        # Run watchdog and wait for Recovery to settle a fresh stale Item so a full tick is proven.
        async with container.session_factory() as session:
            contributor = await user_repo.get_user_by_email(session, contributor_email)
            assert contributor is not None
            # Note: startup Recovery already settled stale_item_id; seed another stale Item for watchdog tick.
            stale_startup_item = await generation_repo.get_item(session, stale_item_id)
            assert stale_startup_item is not None
            _, watchdog_stale_item_id = await _seed_inflight_batch_and_item(
                session,
                user_id=contributor.id,
                updated_at_offset=STALE_PROCESSING + timedelta(minutes=2),
                reserve_credits=2,
            )
            await session.commit()

        container.start_watchdog(interval_seconds=0.02)
        async with asyncio.timeout(3.0):
            while True:
                async with container.session_factory() as session:
                    item = await generation_repo.get_item(session, watchdog_stale_item_id)
                    if item is not None and item.status == ItemStatus.FAILED:
                        break
                await asyncio.sleep(0.01)

        # After a full Production Mode watchdog tick, Expiry still has NOT run.
        async with container.session_factory() as session:
            up_after_watchdog = await generation_repo.get_asset(session, uploaded_asset_id)
            pend_after_watchdog = await generation_repo.get_asset(session, pending_asset_id)
            assert up_after_watchdog is not None
            assert up_after_watchdog.status == AssetStatus.UPLOADED
            assert up_after_watchdog.deleted_at is None
            assert pend_after_watchdog is not None
            assert pend_after_watchdog.status == AssetStatus.PENDING
            assert pend_after_watchdog.deleted_at is None
        assert await container.storage.get(uploaded_key) == VALID_PNG_BYTES
        assert await container.storage.get(pending_key) == VALID_PNG_BYTES
        assert stale_orphan.exists()

        assert await container.expire_inspection_proxies() == 0
