"""Behavioral tests for the deepened BatchLifecycle module and domain rules."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.exceptions import NotFoundError, TurnstileError
from app.db.base import Base, utcnow
from app.db.seed import seed_database
from app.db.session import create_engine, create_session_factory
from app.domain import batch_lifecycle as bl
from app.domain.catalog_scope import PLATFORM_SCOPE
from app.models import GenerationItem, User
from app.models.enums import BatchStatus, CreditReason, ExportFormat, InputMode, ItemStatus, PlanSlug, UserRole
from app.repositories import credit_repo, provider_repo, user_repo
from app.schemas.generation import BatchCreate
from app.schemas.provider import ApiKeyIn
from app.services.catalog_service import ScopedCatalog
from app.services.events import InMemoryEventBus
from app.services.storage_service import AssetService
from app.services.transit_storage import MemoryTransitStorage
from app.services.turnstile_service import TurnstileService
from app.worker.queue import InProcessTaskQueue


class _RecordingQueue:
    def __init__(self, sf: async_sessionmaker[AsyncSession]) -> None:
        self._sf = sf
        self.enqueued: list[uuid.UUID] = []
        self.committed_at_enqueue: list[bool] = []

    async def enqueue_batch(self, batch_id: uuid.UUID) -> None:
        self.enqueued.append(batch_id)
        async with self._sf() as session:
            from app.repositories import generation_repo

            batch = await generation_repo.get_batch(session, batch_id)
            self.committed_at_enqueue.append(batch is not None)

    async def close(self) -> None:
        return None


class _FakeClock:
    def __init__(self, initial: datetime | None = None) -> None:
        self.now = initial or datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> datetime:
        self.now = self.now + delta
        return self.now


@asynccontextmanager
async def _lifecycle_harness(
    *, clock: _FakeClock | None = None, db_path: Path | None = None
) -> AsyncIterator[
    tuple[
        async_sessionmaker[AsyncSession],
        MemoryTransitStorage,
        InMemoryEventBus,
        _RecordingQueue,
        _FakeClock,
        object,
    ]
]:
    from app.services.batch_lifecycle import BatchLifecycle

    db_url = f"sqlite+aiosqlite:///{db_path.as_posix()}" if db_path is not None else "sqlite+aiosqlite:///:memory:"
    settings = Settings(database_url=db_url)
    engine: AsyncEngine = create_engine(settings)
    sf = create_session_factory(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with sf() as session:
        await seed_database(session, settings)
        catalog = ScopedCatalog(session, PLATFORM_SCOPE, settings)
        providers = await catalog.list_providers()
        gemini = next(p for p in providers if p.slug == "gemini")
        await catalog.add_key(gemini.id, ApiKeyIn(label="Primary", raw_key="test-key-1234567890"))
        await session.commit()

    storage = MemoryTransitStorage()
    events = InMemoryEventBus()
    queue = _RecordingQueue(sf)
    http = httpx.AsyncClient()
    fake_clock = clock or _FakeClock()
    lifecycle = BatchLifecycle(
        sf,
        AssetService(storage),
        events,
        queue,
        TurnstileService(http, settings),
        clock=fake_clock,
    )
    try:
        yield sf, storage, events, queue, fake_clock, lifecycle
    finally:
        await http.aclose()
        await engine.dispose()


async def _create_contributor(
    sf: async_sessionmaker[AsyncSession], *, email: str, username: str, credits: int = 20
) -> tuple[uuid.UUID, uuid.UUID]:
    async with sf() as session:
        plan = await user_repo.get_plan_by_slug(session, PlanSlug.PRO)
        assert plan is not None
        user = User(
            email=email,
            username=username,
            password_hash="hashed",
            role=UserRole.MEMBER,
            plan_id=plan.id,
            credit_balance=0,
        )
        session.add(user)
        await session.flush()
        if credits > 0:
            await credit_repo.grant(session, user.id, credits, CreditReason.ADMIN_ADJUSTMENT, note="seed")
        models = await provider_repo.list_models(session, PLATFORM_SCOPE, active_only=True)
        flash_model = next(m for m, _ in models if m.tier == "flash")
        await session.commit()
        return user.id, flash_model.id


def test_domain_surface_and_lifecycle_scaffolding() -> None:
    from app.domain.batch_lifecycle import STALE_PROCESSING, TERMINAL_ITEM_STATUSES, ClaimedItem
    from app.services.batch_lifecycle import BatchLifecycle

    assert timedelta(minutes=10) == STALE_PROCESSING
    assert not hasattr(bl, "CancelItem")
    assert set(TERMINAL_ITEM_STATUSES) == {"completed", "failed", "canceled"}
    assert ClaimedItem.__dataclass_params__.frozen is True  # type: ignore[attr-defined]

    assert bl.derive_batch_status(bl.ItemTallies(completed=2), cancel_requested=False) == BatchStatus.COMPLETED
    assert (
        bl.derive_batch_status(bl.ItemTallies(completed=1, canceled=1), cancel_requested=True)
        == BatchStatus.CANCELED
    )
    assert (
        bl.derive_batch_status(bl.ItemTallies(completed=1, failed=1, canceled=1), cancel_requested=True)
        == BatchStatus.PARTIAL
    )
    assert (
        bl.derive_batch_status(bl.ItemTallies(failed=1, canceled=1), cancel_requested=True)
        == BatchStatus.FAILED
    )

    settings = Settings(database_url="sqlite+aiosqlite:///:memory:")
    engine = create_engine(settings)
    sf = create_session_factory(engine)
    storage = MemoryTransitStorage()
    client = httpx.AsyncClient()
    lifecycle = BatchLifecycle(
        sf,
        AssetService(storage),
        InMemoryEventBus(),
        InProcessTaskQueue(),
        TurnstileService(client, settings),
        clock=utcnow,
    )
    assert lifecycle is not None


async def test_submit_reads_isolation_and_export_csv() -> None:
    from app.services.batch_lifecycle import BatchCsvExport, BatchLifecycle

    async with _lifecycle_harness() as (sf, _storage, _events, queue, _clock, raw_lifecycle):
        lifecycle: BatchLifecycle = raw_lifecycle  # type: ignore[assignment]
        alice_id, model_id = await _create_contributor(sf, email="alice@example.com", username="alice", credits=10)
        bob_id, _ = await _create_contributor(sf, email="bob@example.com", username="bob", credits=10)

        submitted = await lifecycle.submit(
            alice_id,
            BatchCreate(
                input_mode=InputMode.TEXT,
                model_row_id=model_id,
                text_input="Minimalist ceramic mug on oak desk in sunlight",
                user_context="Commercial coffee concept",
            ),
            client_ip="203.0.113.5",
        )
        assert submitted.status == BatchStatus.PENDING
        assert submitted.total_items == 1
        assert len(submitted.items) == 1
        assert submitted.items[0].credits_reserved == 5
        assert queue.enqueued == [submitted.id]
        assert queue.committed_at_enqueue == [True]

        assert await lifecycle.active_batch_id(alice_id) == str(submitted.id)
        assert await lifecycle.active_batch_id(bob_id) == ""
        assert (await lifecycle.detail(alice_id, submitted.id)).id == submitted.id
        assert [b.id for b in await lifecycle.list_for_contributor(alice_id)] == [submitted.id]
        assert await lifecycle.list_for_contributor(bob_id) == []

        with pytest.raises(NotFoundError):
            await lifecycle.detail(bob_id, submitted.id)

        # Populate completed item with formula-leading title to verify SEC-5 CSV export
        async with sf() as session:
            item = await session.get(GenerationItem, submitted.items[0].id)
            assert item is not None
            item.status = ItemStatus.COMPLETED
            item.title = "=HYPERLINK(\"http://evil\")"
            item.keywords = "coffee, mug"
            item.category = "Drinks"
            item.content_type = "Photos"
            item.model_label_used = "Gemini Flash"
            item.completed_at = _FakeClock().now
            await session.commit()

        exported = await lifecycle.export_csv(alice_id, submitted.id, ExportFormat.ADOBE_STOCK)
        assert isinstance(exported, BatchCsvExport)
        assert exported.filename == f"aidoforyou_adobe_stock_{str(submitted.id)[:8]}.csv"
        assert "\"'=HYPERLINK" in exported.content


async def test_submit_turnstile_misconfigured_persists_audit_log() -> None:
    from app.services.batch_lifecycle import BatchLifecycle

    async with _lifecycle_harness() as (sf, _storage, _events, queue, _clock, raw_lifecycle):
        lifecycle: BatchLifecycle = raw_lifecycle  # type: ignore[assignment]
        alice_id, model_id = await _create_contributor(sf, email="alice2@example.com", username="alice2", credits=10)
        async with sf() as session:
            cfg = await provider_repo.get_settings_row(session)
            cfg.turnstile_enabled = True
            cfg.turnstile_site_key = ""
            cfg.turnstile_secret_encrypted = ""
            await session.commit()

        with pytest.raises(TurnstileError):
            await lifecycle.submit(
                alice_id,
                BatchCreate(
                    input_mode=InputMode.TEXT,
                    model_row_id=model_id,
                    text_input="Minimalist ceramic mug on oak desk in sunlight",
                ),
            )
        assert queue.enqueued == []
        async with sf() as session:
            from app.repositories import log_repo

            logs, total = await log_repo.list_logs(session, category="turnstile")
            assert total == 1
            assert "missing" in logs[0].message.lower()


async def _seed_media_batch_with_item_statuses(
    sf: async_sessionmaker[AsyncSession],
    lifecycle: object,
    user_id: uuid.UUID,
    model_id: uuid.UUID,
    storage: MemoryTransitStorage,
    statuses: list[ItemStatus],
) -> uuid.UUID:
    from app.models import EphemeralAsset
    from app.models.enums import AssetStatus
    from app.services.batch_lifecycle import BatchLifecycle

    blc: BatchLifecycle = lifecycle  # type: ignore[assignment]
    asset_ids: list[uuid.UUID] = []
    async with sf() as session:
        for i in range(len(statuses)):
            aid = uuid.uuid7()
            key = f"u/{user_id}/{aid}"
            await storage.put(key, b"\xff\xd8\xff\xe0", "image/jpeg")
            session.add(
                EphemeralAsset(
                    id=aid,
                    user_id=user_id,
                    original_filename=f"img_{i}.jpg",
                    storage_key=key,
                    mime_type="image/jpeg",
                    size_bytes=4,
                    status=AssetStatus.UPLOADED,
                    expires_at=_FakeClock().now + timedelta(minutes=30),
                )
            )
            asset_ids.append(aid)
        await session.commit()

    batch = await blc.submit(
        user_id,
        BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=asset_ids),
    )
    async with sf() as session:
        for item_out, target_status in zip(batch.items, statuses, strict=True):
            row = await session.get(GenerationItem, item_out.id)
            assert row is not None
            row.status = target_status
            if target_status == ItemStatus.FAILED:
                row.credits_refunded = True
        await session.commit()
    return batch.id


@pytest.mark.parametrize(
    ("item_statuses", "expected_batch_status", "expected_credits_after"),
    [
        ([ItemStatus.FAILED, ItemStatus.PENDING], BatchStatus.FAILED, 15),
        ([ItemStatus.COMPLETED, ItemStatus.FAILED, ItemStatus.PENDING], BatchStatus.PARTIAL, 10),
        ([ItemStatus.COMPLETED, ItemStatus.PENDING], BatchStatus.CANCELED, 15),
    ],
)
async def test_immediate_cancel_uses_derive_batch_status(
    item_statuses: list[ItemStatus],
    expected_batch_status: BatchStatus,
    expected_credits_after: int,
) -> None:
    from app.services.batch_lifecycle import BatchLifecycle

    async with _lifecycle_harness() as (sf, storage, events, _queue, _clock, raw_lifecycle):
        lifecycle: BatchLifecycle = raw_lifecycle  # type: ignore[assignment]
        alice_id, model_id = await _create_contributor(sf, email="cancel@example.com", username="cancel_u", credits=20)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, alice_id, model_id, storage, item_statuses
        )
        # Note: item_statuses with FAILED simulated as already refunded (balance was 20 - 5*N + 5 if 1 failed)
        # Normalize balance check cleanly by checking delta from pre-cancel balance
        async with sf() as session:
            u = await user_repo.get_user(session, alice_id)
            assert u is not None
            pre_balance = u.credit_balance

        async with events.subscribe(str(batch_id)) as sub:
            out = await lifecycle.cancel(alice_id, batch_id)
            ev = await sub.get(wait_seconds=1.0)

        assert out.status == expected_batch_status
        assert out.completed_items == sum(1 for s in item_statuses if s == ItemStatus.COMPLETED)
        assert out.failed_items == sum(1 for s in item_statuses if s == ItemStatus.FAILED)
        assert out.canceled_items == sum(1 for s in item_statuses if s == ItemStatus.PENDING)
        assert ev is not None
        assert ev["type"] == "batch"
        assert ev["status"] == expected_batch_status

        async with sf() as session:
            u = await user_repo.get_user(session, alice_id)
            assert u is not None
            # Only the single PENDING item was refunded (+5)
            assert u.credit_balance == pre_balance + 5
        _ = expected_credits_after


async def test_concurrent_retry_failed_uses_atomic_cas_without_double_reservation(tmp_path: Path) -> None:
    import asyncio

    from app.core.exceptions import ConflictError
    from app.services.batch_lifecycle import BatchLifecycle

    async with _lifecycle_harness(db_path=tmp_path / "retry.db") as (
        sf,
        storage,
        _events,
        queue,
        _clock,
        raw_lifecycle,
    ):
        lifecycle: BatchLifecycle = raw_lifecycle  # type: ignore[assignment]
        alice_id, model_id = await _create_contributor(sf, email="retry@example.com", username="retry_u", credits=20)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, alice_id, model_id, storage, [ItemStatus.FAILED]
        )
        # Simulate that initial failed item was refunded (balance back to 20) and batch is FAILED
        async with sf() as session:
            u = await user_repo.get_user(session, alice_id)
            assert u is not None
            await credit_repo.grant(session, alice_id, 5, CreditReason.GENERATION_REFUND, note="sim refund")
            from app.repositories import generation_repo

            b = await generation_repo.get_batch(session, batch_id)
            assert b is not None
            b.status = BatchStatus.FAILED
            b.failed_items = 1
            await session.commit()
        queue.enqueued.clear()

        r1, r2 = await asyncio.gather(
            lifecycle.retry_failed(alice_id, batch_id),
            lifecycle.retry_failed(alice_id, batch_id),
            return_exceptions=True,
        )
        successes = [r for r in (r1, r2) if not isinstance(r, BaseException)]
        conflicts = [r for r in (r1, r2) if isinstance(r, ConflictError)]
        assert len(successes) == 1
        assert len(conflicts) == 1
        assert successes[0].status == BatchStatus.PENDING
        assert len(queue.enqueued) == 1

        async with sf() as session:
            u = await user_repo.get_user(session, alice_id)
            assert u is not None
            assert u.credit_balance == 15  # 20 - 5 reserved once


async def test_concurrent_regenerate_uses_atomic_cas_and_never_refunds_completed_item(tmp_path: Path) -> None:
    import asyncio

    from app.core.exceptions import ConflictError
    from app.repositories import generation_repo
    from app.services.batch_lifecycle import BatchLifecycle

    async with _lifecycle_harness(db_path=tmp_path / "regen.db") as (
        sf,
        _storage,
        _events,
        queue,
        _clock,
        raw_lifecycle,
    ):
        lifecycle: BatchLifecycle = raw_lifecycle  # type: ignore[assignment]
        alice_id, model_id = await _create_contributor(sf, email="regen@example.com", username="regen_u", credits=20)
        submitted = await lifecycle.submit(
            alice_id,
            BatchCreate(
                input_mode=InputMode.TEXT,
                model_row_id=model_id,
                text_input="Minimalist ceramic mug on oak desk in sunlight",
            ),
        )
        async with sf() as session:
            b = await generation_repo.get_batch(session, submitted.id)
            assert b is not None
            b.status = BatchStatus.COMPLETED
            b.completed_items = 1
            item = (await generation_repo.list_items(session, submitted.id))[0]
            item.status = ItemStatus.COMPLETED
            item.title = "Old title"
            await session.commit()
        queue.enqueued.clear()

        r1, r2 = await asyncio.gather(
            lifecycle.regenerate(alice_id, submitted.id),
            lifecycle.regenerate(alice_id, submitted.id),
            return_exceptions=True,
        )
        successes = [r for r in (r1, r2) if not isinstance(r, BaseException)]
        conflicts = [r for r in (r1, r2) if isinstance(r, ConflictError)]
        assert len(successes) == 1
        assert len(conflicts) == 1
        assert successes[0].status == BatchStatus.PENDING
        assert successes[0].regen_count == 1
        assert successes[0].items[0].title == ""
        assert len(queue.enqueued) == 1

        # 20 initial - 5 initial completed run (never refunded) - 5 new regenerate reservation = 10
        async with sf() as session:
            u = await user_repo.get_user(session, alice_id)
            assert u is not None
            assert u.credit_balance == 10
            txs = await credit_repo.list_transactions(session, alice_id)
            assert all(tx.reason != CreditReason.GENERATION_REFUND for tx in txs)


async def test_retry_and_regenerate_respect_injected_clock_for_proxy_expiry() -> None:
    from app.core.exceptions import ConflictError
    from app.repositories import generation_repo
    from app.services.batch_lifecycle import BatchLifecycle

    fake_clock = _FakeClock()
    async with _lifecycle_harness(clock=fake_clock) as (sf, storage, _events, _queue, _c, raw_lifecycle):
        lifecycle: BatchLifecycle = raw_lifecycle  # type: ignore[assignment]
        alice_id, model_id = await _create_contributor(sf, email="exp@example.com", username="exp_u", credits=20)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, alice_id, model_id, storage, [ItemStatus.FAILED]
        )
        async with sf() as session:
            b = await generation_repo.get_batch(session, batch_id)
            assert b is not None
            b.status = BatchStatus.FAILED
            b.failed_items = 1
            await session.commit()

        # Advance clock past 30-minute proxy expiry
        fake_clock.advance(timedelta(minutes=31))
        with pytest.raises(ConflictError):
            await lifecycle.retry_failed(alice_id, batch_id)
        with pytest.raises(ConflictError):
            await lifecycle.regenerate(alice_id, batch_id)


def _sample_metadata(title: str = "Minimalist ceramic mug on oak desk in morning light") -> object:
    from app.schemas.ai import GeneratedMetadata, PreGenerationAudit

    return GeneratedMetadata(
        pre_generation_audit=PreGenerationAudit(
            detected_modules=["food"],
            literal_visual_evidence="Ceramic mug on oak desk",
            ip_neutralization_check="No logos",
            commercial_concept="Morning coffee",
            category_and_title_strategy="Drinks",
            keyword_strategy="Literal nouns",
        ),
        content_type="Photos",
        category="Drinks",
        title=title,
        keywords="coffee, mug, ceramic, oak, desk, morning, sunlight, drink",
    )


async def test_run_batch_completes_purges_proxy_and_emits_post_commit_sse() -> None:
    from app.domain.batch_lifecycle import ClaimedItem, CompleteItem
    from app.models import EphemeralAsset
    from app.models.enums import AssetStatus
    from app.repositories import generation_repo
    from app.services.batch_lifecycle import BatchLifecycle

    async with _lifecycle_harness() as (sf, storage, events, _queue, clock, raw_lifecycle):
        lifecycle: BatchLifecycle = raw_lifecycle  # type: ignore[assignment]
        alice_id, model_id = await _create_contributor(sf, email="run_ok@example.com", username="run_ok", credits=10)
        aid = uuid.uuid7()
        key = f"u/{alice_id}/{aid}"
        await storage.put(key, b"\xff\xd8\xff\xe0", "image/jpeg")
        async with sf() as session:
            session.add(
                EphemeralAsset(
                    id=aid,
                    user_id=alice_id,
                    original_filename="mug.jpg",
                    storage_key=key,
                    mime_type="image/jpeg",
                    size_bytes=4,
                    status=AssetStatus.UPLOADED,
                    expires_at=clock() + timedelta(minutes=30),
                )
            )
            await session.commit()

        submitted = await lifecycle.submit(
            alice_id,
            BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=[aid]),
        )

        observed_claims: list[ClaimedItem] = []

        async def _exec(item: ClaimedItem) -> CompleteItem:
            observed_claims.append(item)
            return CompleteItem(
                metadata=_sample_metadata(),  # type: ignore[arg-type]
                model_id=model_id,
                model_label="Gemini Flash",
                provider_name="Gemini",
                fallback_chain=("Gemini/gemini-2.5-flash: ok",),
                elapsed_ms=42,
            )

        collected: list[dict[str, object]] = []
        async with events.subscribe(str(submitted.id)) as sub:
            await lifecycle.run_batch(submitted.id, _exec)
            while True:
                ev = await sub.get(wait_seconds=0.2)
                if ev is None:
                    break
                collected.append(ev)

        assert len(observed_claims) == 1
        assert observed_claims[0].storage_key == key
        assert await storage.get(key) is None  # Purged immediately on completion

        detail = await lifecycle.detail(alice_id, submitted.id)
        assert detail.status == BatchStatus.COMPLETED
        assert detail.completed_items == 1
        assert detail.items[0].status == ItemStatus.COMPLETED
        assert detail.items[0].title == "Minimalist ceramic mug on oak desk in morning light"

        async with sf() as session:
            asset = await generation_repo.get_asset(session, aid)
            assert asset is not None
            assert asset.status == AssetStatus.DELETED
            u = await user_repo.get_user(session, alice_id)
            assert u is not None
            assert u.credit_balance == 5  # 10 - 5; never refunded

        event_types = [e["type"] for e in collected]
        assert "batch" in event_types
        assert "item" in event_types
        assert "progress" in event_types
        assert collected[-1]["type"] == "batch"
        assert collected[-1]["status"] == BatchStatus.COMPLETED


async def test_run_batch_unifies_failures_refunds_and_storage_logs() -> None:
    import asyncio

    from app.domain.batch_lifecycle import ClaimedItem, FailItem
    from app.models import EphemeralAsset
    from app.models.enums import AssetStatus, LogCategory
    from app.repositories import log_repo
    from app.services.batch_lifecycle import BatchLifecycle

    async with _lifecycle_harness() as (sf, storage, _events, _queue, clock, raw_lifecycle):
        lifecycle: BatchLifecycle = raw_lifecycle  # type: ignore[assignment]
        alice_id, model_id = await _create_contributor(sf, email="fail4@example.com", username="fail4", credits=30)
        asset_ids: list[uuid.UUID] = []
        async with sf() as session:
            for idx in range(4):
                aid = uuid.uuid7()
                key = f"u/{alice_id}/{aid}"
                await storage.put(key, b"\xff\xd8\xff\xe0", "image/jpeg")
                session.add(
                    EphemeralAsset(
                        id=aid,
                        user_id=alice_id,
                        original_filename=f"f{idx}.jpg",
                        storage_key=key,
                        mime_type="image/jpeg",
                        size_bytes=4,
                        status=AssetStatus.UPLOADED,
                        expires_at=clock() + timedelta(minutes=30),
                    )
                )
                asset_ids.append(aid)
            await session.commit()

        submitted = await lifecycle.submit(
            alice_id,
            BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=asset_ids),
        )

        async def _exec(item: ClaimedItem) -> FailItem:
            if item.filename == "f0.jpg":
                return FailItem("storage_error", "Transit disk offline")
            if item.filename == "f1.jpg":
                return FailItem("all_models_exhausted", "Busy", ("p/m: transient",))
            if item.filename == "f2.jpg":
                await asyncio.sleep(0.5)
                return FailItem("unreachable", "should timeout")
            raise RuntimeError("boom")

        await lifecycle.run_batch(submitted.id, _exec, concurrency=4, item_timeout_seconds=0.05)
        detail = await lifecycle.detail(alice_id, submitted.id)
        assert detail.status == BatchStatus.FAILED
        assert detail.failed_items == 4
        by_name = {i.original_filename: i for i in detail.items}
        assert by_name["f0.jpg"].error_code == "storage_error"
        assert by_name["f1.jpg"].error_code == "all_models_exhausted"
        assert by_name["f2.jpg"].error_code == "timeout"
        assert by_name["f3.jpg"].error_code == "internal_error"

        async with sf() as session:
            u = await user_repo.get_user(session, alice_id)
            assert u is not None
            assert u.credit_balance == 30  # All 4 items refunded once

            batch_logs, batch_total = await log_repo.list_logs(session, category=LogCategory.BATCH)
            storage_logs, storage_total = await log_repo.list_logs(session, category=LogCategory.STORAGE)
            assert batch_total == 4
            assert storage_total == 1
            assert storage_logs[0].http_status == 503
            assert str(submitted.items[0].id) in storage_logs[0].message
            _ = batch_logs


async def test_run_batch_midflight_cancel_race_and_stale_reset_and_recovery(tmp_path: Path) -> None:
    import asyncio

    from app.domain.batch_lifecycle import STALE_PROCESSING, ClaimedItem, CompleteItem, FailItem
    from app.models.enums import LogCategory
    from app.repositories import generation_repo, log_repo
    from app.services.batch_lifecycle import BatchLifecycle

    clock = _FakeClock()
    async with _lifecycle_harness(clock=clock, db_path=tmp_path / "race.db") as (
        sf,
        storage,
        events,
        _queue,
        _clock,
        raw_lifecycle,
    ):
        lifecycle: BatchLifecycle = raw_lifecycle  # type: ignore[assignment]
        alice_id, model_id = await _create_contributor(sf, email="race@example.com", username="race_u", credits=30)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, alice_id, model_id, storage, [ItemStatus.PENDING, ItemStatus.PENDING]
        )
        # Force concurrency=1: Item 1 enters PROCESSING and pauses; cancel() cancels Item 2 immediately.
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _exec(item: ClaimedItem) -> CompleteItem:
            entered.set()
            await release.wait()
            return CompleteItem(
                metadata=_sample_metadata(),  # type: ignore[arg-type]
                model_id=model_id,
                model_label="Gemini Flash",
                provider_name="Gemini",
                fallback_chain=(),
                elapsed_ms=10,
            )

        worker_task = asyncio.create_task(lifecycle.run_batch(batch_id, _exec, concurrency=1))
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        cancel_out = await lifecycle.cancel(alice_id, batch_id)
        assert cancel_out.canceled_items == 1
        assert cancel_out.status == BatchStatus.PROCESSING

        release.set()
        await asyncio.wait_for(worker_task, timeout=2.0)
        final_out = await lifecycle.detail(alice_id, batch_id)
        assert final_out.status == BatchStatus.CANCELED
        assert final_out.completed_items == 1
        assert final_out.canceled_items == 1

        # Now verify stale PROCESSING reset in run_batch + stranded teardown ("interrupted") + recover_stale
        b2_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, alice_id, model_id, storage, [ItemStatus.PROCESSING]
        )
        async with sf() as session:
            it = (await generation_repo.list_items(session, b2_id))[0]
            it.updated_at = clock() - STALE_PROCESSING - timedelta(minutes=1)
            await session.commit()

        # Cancellation of worker mid-flight strands item -> finally marks it failed with "interrupted"
        entered2 = asyncio.Event()

        async def _hang(_item: ClaimedItem) -> FailItem:
            entered2.set()
            await asyncio.sleep(10)
            return FailItem("never", "never")

        t2 = asyncio.create_task(lifecycle.run_batch(b2_id, _hang, concurrency=1))
        await asyncio.wait_for(entered2.wait(), timeout=2.0)
        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2

        b2_detail = await lifecycle.detail(alice_id, b2_id)
        assert b2_detail.status == BatchStatus.FAILED
        assert b2_detail.items[0].error_code == "interrupted"

        # Seed a third batch stuck in PROCESSING to test recover_stale(fail_all_inflight=False vs True)
        b3_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, alice_id, model_id, storage, [ItemStatus.PROCESSING]
        )
        async with sf() as session:
            b3 = await generation_repo.get_batch(session, b3_id)
            assert b3 is not None
            b3.status = BatchStatus.PROCESSING
            b3.started_at = clock()
            it3 = (await generation_repo.list_items(session, b3_id))[0]
            it3.updated_at = clock() - timedelta(minutes=2)
            await session.commit()

        assert await lifecycle.recover_stale(fail_all_inflight=False) == 0
        clock.advance(STALE_PROCESSING + timedelta(minutes=1))
        async with events.subscribe(str(b3_id)) as sub:
            recovered = await lifecycle.recover_stale(fail_all_inflight=False)
            ev = await sub.get(wait_seconds=1.0)
        assert recovered == 1
        assert ev is not None and ev["type"] == "batch" and ev["status"] == BatchStatus.FAILED
        b3_detail = await lifecycle.detail(alice_id, b3_id)
        assert b3_detail.status == BatchStatus.FAILED
        assert b3_detail.items[0].error_code == "interrupted"

        async with sf() as session:
            _logs, total_batch_logs = await log_repo.list_logs(session, category=LogCategory.BATCH)
            assert total_batch_logs >= 2
            u = await user_repo.get_user(session, alice_id)
            assert u is not None
            # Initial 30 - 5 (single completed item in batch 1) = 25
            assert u.credit_balance == 25


async def test_asgi_and_ssr_routes_wire_through_container_batches(test_app: object) -> None:
    from fastapi import FastAPI

    from tests.conftest import (
        SAMPLE_TEXT_CONCEPT,
        FakeProviderAdapter,
        install_fake_adapter,
        register_contributor,
    )

    app: FastAPI = test_app  # type: ignore[assignment]
    container = app.state.container
    assert hasattr(container, "batches")
    assert not hasattr(container.processor, "state")
    assert not hasattr(container.processor, "recover_stale_batches")

    adapter = FakeProviderAdapter(fail=False)
    install_fake_adapter(app, adapter)

    async with container.session_factory() as session:
        models = await ScopedCatalog(session, PLATFORM_SCOPE, container.settings).list_models()
        model_id = str(next(m.id for m in models if m.tier == "flash" and m.is_active))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        headers = await register_contributor(client, email="asgi_bl@example.com", username="asgi_bl")

        create_res = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={"input_mode": "text", "model_row_id": model_id, "text_input": SAMPLE_TEXT_CONCEPT},
        )
        assert create_res.status_code == 201, create_res.text
        batch_id = create_res.json()["id"]
        await container.queue.drain()

        detail_res = await client.get(f"/api/v1/batches/{batch_id}", headers=headers)
        assert detail_res.status_code == 200
        assert detail_res.json()["status"] == BatchStatus.COMPLETED

        list_res = await client.get("/api/v1/batches", headers=headers)
        assert list_res.status_code == 200
        assert len(list_res.json()) == 1

        csv_res = await client.get(f"/api/v1/batches/{batch_id}/export.csv?format=adobe_stock", headers=headers)
        assert csv_res.status_code == 200
        assert "Minimalist ceramic coffee mug" in csv_res.text

        # Switch to failing adapter, regenerate, and retry-failed
        install_fake_adapter(app, FakeProviderAdapter(fail=True))
        regen_res = await client.post(
            f"/api/v1/batches/{batch_id}/regenerate",
            headers=headers,
            json={"model_row_id": model_id},
        )
        assert regen_res.status_code == 200, regen_res.text
        await container.queue.drain()

        failed_res = await client.get(f"/api/v1/batches/{batch_id}", headers=headers)
        assert failed_res.json()["status"] == BatchStatus.FAILED

        install_fake_adapter(app, FakeProviderAdapter(fail=False))
        retry_res = await client.post(
            f"/api/v1/batches/{batch_id}/retry-failed",
            headers=headers,
            json={"model_row_id": model_id},
        )
        assert retry_res.status_code == 200, retry_res.text
        await container.queue.drain()
        assert (await client.get(f"/api/v1/batches/{batch_id}", headers=headers)).json()[
            "status"
        ] == BatchStatus.COMPLETED

        # SSR routes render cleanly through web_context_service -> container.batches
        home_res = await client.get("/", headers=headers)
        assert home_res.status_code == 200
        history_res = await client.get("/history", headers=headers)
        assert history_res.status_code == 200
