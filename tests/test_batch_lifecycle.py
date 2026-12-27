"""Behavioral tests for the deepened BatchLifecycle module and domain rules."""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.exceptions import (
    ConflictError,
    DomainValidationError,
    ForbiddenError,
    NotFoundError,
    TurnstileError,
)
from app.db.base import Base, utcnow
from app.db.seed import seed_database
from app.db.session import create_engine, create_session_factory
from app.domain import batch_lifecycle as bl
from app.domain.batch_lifecycle import (
    STALE_PROCESSING,
    TERMINAL_ITEM_STATUSES,
    ClaimedItem,
    CompleteItem,
    FailItem,
)
from app.domain.catalog_scope import PLATFORM_SCOPE, ByokUserScope
from app.domain.item_failure import ItemFailureCode
from app.domain.model_dispatcher import InferenceSpec, VerifiedEndpoint
from app.models import (
    AIProvider,
    CreditTransaction,
    GenerationBatch,
    GenerationItem,
    ProviderApiKey,
    TemporaryPreview,
    User,
)
from app.models.enums import (
    BatchStatus,
    CreditReason,
    ExportFormat,
    InputMode,
    ItemStatus,
    LogCategory,
    ModelTier,
    PlanSlug,
    PreviewStatus,
    ProviderProtocol,
    UserRole,
)
from app.repositories import credit_repo, generation_repo, log_repo, provider_repo, user_repo
from app.schemas.ai import GeneratedMetadata, PreGenerationAudit
from app.schemas.generation import BatchCreate
from app.schemas.provider import ApiKeyIn, ModelIn, ProviderIn
from app.services import batch_lifecycle as batch_lifecycle_service
from app.services.batch_lifecycle import BatchCsvExport, BatchLifecycle
from app.services.catalog_service import ScopedCatalog
from app.services.events import EventSubscription, InMemoryEventBus
from app.services.model_dispatcher import ModelDispatcher
from app.services.rpm_pacer import InMemoryRpmPacer, SlotWaits
from app.services.temporary_previews import TemporaryPreviews
from app.services.transit_storage import MemoryTransitStorage
from app.services.turnstile_service import TurnstileService
from app.worker.processor import BatchProcessor
from app.worker.queue import InProcessTaskQueue
from tests.conftest import (
    PUBLIC_BYOK_BASE_URL,
    SAMPLE_TEXT_CONCEPT,
    FakeProviderAdapter,
    credit_balance,
    database_url_for,
    install_fake_adapter,
    register_contributor,
    reset_schema,
)


class _RecordingQueue:
    def __init__(self, sf: async_sessionmaker[AsyncSession]) -> None:
        self._sf = sf
        self.enqueued: list[uuid.UUID] = []
        self.committed_at_enqueue: list[bool] = []
        self.during_enqueue: Callable[[uuid.UUID], Awaitable[None]] | None = None

    async def enqueue_batch(self, batch_id: uuid.UUID) -> None:
        self.enqueued.append(batch_id)
        async with self._sf() as session:
            batch = await generation_repo.get_batch(session, batch_id)
            self.committed_at_enqueue.append(batch is not None)
        if self.during_enqueue is not None:
            await self.during_enqueue(batch_id)

    async def close(self) -> None:
        return None


async def _queue_is_down(_batch_id: uuid.UUID) -> None:
    raise ConnectionError("redis://queue.internal:6379 refused the connection")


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
    *, clock: _FakeClock | None = None, db_path: Path | None = None, heartbeat_seconds: float = 15.0
) -> AsyncIterator[
    tuple[
        async_sessionmaker[AsyncSession],
        MemoryTransitStorage,
        InMemoryEventBus,
        _RecordingQueue,
        _FakeClock,
        BatchLifecycle,
    ]
]:
    db_url = database_url_for(db_path) if db_path is not None else "sqlite+aiosqlite:///:memory:"
    settings = Settings(database_url=db_url)
    engine: AsyncEngine = create_engine(settings)
    sf = create_session_factory(engine)
    if db_path is not None:
        await reset_schema(settings)
    else:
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
        TemporaryPreviews(storage, clock=fake_clock),
        events,
        queue,
        TurnstileService(sf, http, settings),
        clock=fake_clock,
        slot_heartbeat_seconds=heartbeat_seconds,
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


async def _seed_uploaded_previews(
    sf: async_sessionmaker[AsyncSession],
    storage: MemoryTransitStorage,
    user_id: uuid.UUID,
    filenames: list[str],
    *,
    now: datetime,
) -> list[tuple[uuid.UUID, str]]:
    seeded: list[tuple[uuid.UUID, str]] = []
    async with sf() as session:
        for name in filenames:
            aid = uuid.uuid7()
            key = f"u/{user_id}/{aid}"
            await storage.put(key, b"\xff\xd8\xff\xe0", "image/jpeg")
            session.add(
                TemporaryPreview(
                    id=aid,
                    user_id=user_id,
                    original_filename=name,
                    storage_key=key,
                    mime_type="image/jpeg",
                    size_bytes=4,
                    status=PreviewStatus.UPLOADED,
                    expires_at=now + timedelta(minutes=30),
                )
            )
            seeded.append((aid, key))
        await session.commit()
    return seeded


async def _seed_media_batch_with_item_statuses(
    sf: async_sessionmaker[AsyncSession],
    lifecycle: BatchLifecycle,
    user_id: uuid.UUID,
    model_id: uuid.UUID,
    storage: MemoryTransitStorage,
    statuses: list[ItemStatus],
    *,
    now: datetime,
) -> uuid.UUID:
    previews = await _seed_uploaded_previews(
        sf, storage, user_id, [f"img_{i}.jpg" for i in range(len(statuses))], now=now
    )
    batch = await lifecycle.submit(
        user_id,
        BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=[aid for aid, _ in previews]),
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


def _sample_metadata(title: str = "Minimalist ceramic mug on oak desk in morning light") -> GeneratedMetadata:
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


def test_domain_surface_and_lifecycle_scaffolding() -> None:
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
        TemporaryPreviews(storage),
        InMemoryEventBus(),
        InProcessTaskQueue(),
        TurnstileService(sf, client, settings),
        clock=utcnow,
    )
    assert lifecycle is not None


async def test_submit_reads_isolation_and_export_csv() -> None:
    async with _lifecycle_harness() as (sf, _storage, _events, queue, clock, lifecycle):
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

        async with sf() as session:
            item = await session.get(GenerationItem, submitted.items[0].id)
            assert item is not None
            item.status = ItemStatus.COMPLETED
            item.title = '=HYPERLINK("http://evil")'
            item.keywords = "coffee, mug"
            item.category = "Drinks"
            item.content_type = "Photos"
            item.model_label_used = "Gemini Flash"
            item.completed_at = clock()
            await session.commit()

        exported = await lifecycle.export_csv(alice_id, submitted.id, ExportFormat.ADOBE_STOCK)
        assert isinstance(exported, BatchCsvExport)
        assert exported.filename == f"aidoforyou_adobe_stock_{str(submitted.id)[:8]}.csv"
        assert "\"'=HYPERLINK" in exported.content


async def test_submit_checks_the_trial_window_against_the_injected_clock() -> None:
    async with _lifecycle_harness() as (sf, _storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="trial@example.com", username="trial_u", credits=20)
        async with sf() as session:
            user = await user_repo.get_user(session, user_id)
            trial = await user_repo.get_plan_by_slug(session, PlanSlug.TRIAL)
            assert user is not None and trial is not None
            user.plan_id, user.trial_expires_at = trial.id, clock() + timedelta(seconds=1)
            await session.commit()
        payload = BatchCreate(input_mode=InputMode.TEXT, model_row_id=model_id, text_input="Ceramic mug on oak desk")

        assert (await lifecycle.submit(user_id, payload)).status == BatchStatus.PENDING

        clock.advance(timedelta(seconds=2))
        with pytest.raises(ForbiddenError, match="Your trial has ended"):
            await lifecycle.submit(user_id, payload)


async def test_submit_turnstile_misconfigured_persists_audit_log() -> None:
    async with _lifecycle_harness() as (sf, _storage, _events, queue, _clock, lifecycle):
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
            logs, total = await log_repo.list_logs(session, category="turnstile")
            assert total == 1
            assert "missing" in logs[0].message.lower()


@pytest.mark.parametrize(
    ("item_statuses", "expected_batch_status"),
    [
        ([ItemStatus.FAILED, ItemStatus.PENDING], BatchStatus.FAILED),
        ([ItemStatus.COMPLETED, ItemStatus.FAILED, ItemStatus.PENDING], BatchStatus.PARTIAL),
        ([ItemStatus.COMPLETED, ItemStatus.PENDING], BatchStatus.CANCELED),
    ],
)
async def test_immediate_cancel_uses_derive_batch_status(
    item_statuses: list[ItemStatus],
    expected_batch_status: BatchStatus,
) -> None:
    async with _lifecycle_harness() as (sf, storage, events, _queue, clock, lifecycle):
        alice_id, model_id = await _create_contributor(sf, email="cancel@example.com", username="cancel_u", credits=20)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, alice_id, model_id, storage, item_statuses, now=clock()
        )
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
            assert u.credit_balance == pre_balance + 5

        # Calling run_batch on an already-canceled Batch is a clean no-op (does not overwrite CANCELED).
        ran = False

        async def _should_not_run(_item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            nonlocal ran
            ran = True
            return CompleteItem(_sample_metadata(), model_id, "G", "P", (), 1)

        await lifecycle.run_batch(batch_id, _should_not_run)
        assert ran is False
        assert (await lifecycle.detail(alice_id, batch_id)).status == expected_batch_status


async def test_concurrent_retry_failed_uses_atomic_cas_without_double_reservation(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "retry.db") as (
        sf,
        storage,
        _events,
        queue,
        clock,
        lifecycle,
    ):
        alice_id, model_id = await _create_contributor(sf, email="retry@example.com", username="retry_u", credits=20)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, alice_id, model_id, storage, [ItemStatus.FAILED], now=clock()
        )
        async with sf() as session:
            await credit_repo.grant(session, alice_id, 5, CreditReason.GENERATION_REFUND, note="sim refund")
            b = await generation_repo.get_batch(session, batch_id)
            assert b is not None
            b.status = BatchStatus.FAILED
            b.failed_items = 1
            b.started_at = clock() - timedelta(minutes=20)  # Old started_at must be cleared by retry_failed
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

        # Freshly retried Batch must NOT be prematurely killed by recover_stale() despite old prior started_at.
        assert await lifecycle.recover_stale(fail_all_inflight=False) == 0
        assert (await lifecycle.detail(alice_id, batch_id)).status == BatchStatus.PENDING

        async with sf() as session:
            u = await user_repo.get_user(session, alice_id)
            assert u is not None
            assert u.credit_balance == 15


async def test_concurrent_regenerate_uses_atomic_cas_and_never_refunds_completed_item(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "regen.db") as (
        sf,
        _storage,
        _events,
        queue,
        _clock,
        lifecycle,
    ):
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

        async with sf() as session:
            u = await user_repo.get_user(session, alice_id)
            assert u is not None
            assert u.credit_balance == 10
            txs = await credit_repo.list_transactions(session, alice_id)
            assert all(tx.reason != CreditReason.GENERATION_REFUND for tx in txs)


async def test_retry_and_regenerate_respect_injected_clock_for_preview_expiry() -> None:
    fake_clock = _FakeClock()
    async with _lifecycle_harness(clock=fake_clock) as (sf, storage, _events, _queue, _c, lifecycle):
        alice_id, model_id = await _create_contributor(sf, email="exp@example.com", username="exp_u", credits=20)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, alice_id, model_id, storage, [ItemStatus.FAILED], now=fake_clock()
        )
        async with sf() as session:
            b = await generation_repo.get_batch(session, batch_id)
            assert b is not None
            b.status = BatchStatus.FAILED
            b.failed_items = 1
            await session.commit()

        fake_clock.advance(timedelta(minutes=31))
        with pytest.raises(ConflictError):
            await lifecycle.retry_failed(alice_id, batch_id)
        with pytest.raises(ConflictError):
            await lifecycle.regenerate(alice_id, batch_id)


async def test_run_batch_completes_purges_preview_and_emits_post_commit_sse() -> None:
    async with _lifecycle_harness() as (sf, storage, events, _queue, clock, lifecycle):
        alice_id, model_id = await _create_contributor(sf, email="run_ok@example.com", username="run_ok", credits=10)
        [(aid, key)] = await _seed_uploaded_previews(sf, storage, alice_id, ["mug.jpg"], now=clock())

        submitted = await lifecycle.submit(
            alice_id,
            BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=[aid]),
        )

        observed_claims: list[ClaimedItem] = []

        async def _exec(item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            observed_claims.append(item)
            return CompleteItem(
                metadata=_sample_metadata(),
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
        assert await storage.get(key) is None

        detail = await lifecycle.detail(alice_id, submitted.id)
        assert detail.status == BatchStatus.COMPLETED
        assert detail.completed_items == 1
        assert detail.items[0].status == ItemStatus.COMPLETED
        assert detail.items[0].title == "Minimalist ceramic mug on oak desk in morning light"

        async with sf() as session:
            asset = await session.get(TemporaryPreview, aid)
            assert asset is not None
            assert asset.status == PreviewStatus.DELETED
            u = await user_repo.get_user(session, alice_id)
            assert u is not None
            assert u.credit_balance == 5

        event_types = [e["type"] for e in collected]
        assert "batch" in event_types
        assert "item" in event_types
        assert "progress" in event_types
        assert collected[-1]["type"] == "batch"
        assert collected[-1]["status"] == BatchStatus.COMPLETED


async def test_run_batch_unifies_failures_refunds_and_storage_logs() -> None:
    async with _lifecycle_harness() as (sf, storage, _events, _queue, clock, lifecycle):
        alice_id, model_id = await _create_contributor(sf, email="fail4@example.com", username="fail4", credits=30)
        previews = await _seed_uploaded_previews(
            sf, storage, alice_id, [f"f{idx}.jpg" for idx in range(4)], now=clock()
        )
        submitted = await lifecycle.submit(
            alice_id,
            BatchCreate(
                input_mode=InputMode.MEDIA,
                model_row_id=model_id,
                asset_ids=[aid for aid, _ in previews],
            ),
        )

        async def _exec(item: ClaimedItem, _waits: SlotWaits) -> FailItem:
            if item.filename == "f0.jpg":
                return FailItem(
                    ItemFailureCode.STORAGE_ERROR, "Storage is unavailable.", log_detail="Transit disk offline"
                )
            if item.filename == "f1.jpg":
                return FailItem(ItemFailureCode.ALL_MODELS_EXHAUSTED, "Busy", ("p/m: transient",))
            if item.filename == "f2.jpg":
                await asyncio.sleep(0.5)
                return FailItem(ItemFailureCode.TIMEOUT, "should timeout")
            raise RuntimeError("secret-db-detail-must-not-leak")

        await lifecycle.run_batch(submitted.id, _exec, concurrency=4, item_timeout_seconds=0.05)
        detail = await lifecycle.detail(alice_id, submitted.id)
        assert detail.status == BatchStatus.FAILED
        assert detail.failed_items == 4
        by_name = {i.original_filename: i for i in detail.items}
        assert by_name["f0.jpg"].error_code == "storage_error"
        assert by_name["f1.jpg"].error_code == "all_models_exhausted"
        assert by_name["f2.jpg"].error_code == "timeout"
        assert by_name["f2.jpg"].error_message == (
            "Generation timed out waiting for the AI Provider. Try again or choose another Model. "
            "Your reserved Credits were refunded."
        )
        assert by_name["f3.jpg"].error_code == "internal_error"
        # SEC-3: raw exception details are masked from Contributor-facing error_message.
        assert "secret-db-detail-must-not-leak" not in by_name["f3.jpg"].error_message
        assert "RuntimeError" in by_name["f3.jpg"].error_message

        async with sf() as session:
            u = await user_repo.get_user(session, alice_id)
            assert u is not None
            assert u.credit_balance == 30

            _batch_logs, batch_total = await log_repo.list_logs(session, category=LogCategory.BATCH)
            storage_logs, storage_total = await log_repo.list_logs(session, category=LogCategory.STORAGE)
            assert batch_total == 4
            assert storage_total == 1
            assert storage_logs[0].http_status == 503
            assert str(submitted.items[0].id) in storage_logs[0].message
            assert storage_logs[0].message.endswith("storage read failed: Transit disk offline")
        assert "Transit disk offline" not in by_name["f0.jpg"].error_message


async def _create_byok_model(sf: async_sessionmaker[AsyncSession], user_id: uuid.UUID) -> uuid.UUID:
    async with sf() as session:
        catalog = ScopedCatalog(session, ByokUserScope(user_id), Settings())
        provider = await catalog.create_provider(
            ProviderIn(
                slug="openai",
                name="Mine",
                protocol=ProviderProtocol.OPENAI_COMPATIBLE,
                base_url=PUBLIC_BYOK_BASE_URL,
            )
        )
        await catalog.add_key(provider.id, ApiKeyIn(label="Mine", raw_key="byok-own-key-123456"))
        model = await catalog.create_model(
            ModelIn(provider_id=provider.id, model_id="gpt-4o-mini", label="Mine", tier=ModelTier.FLASH)
        )
        await session.commit()
        return model.id


@pytest.mark.parametrize(
    ("catalog", "failure_message", "stored"),
    [
        ("platform", "Too slow.", "Too slow. Your reserved Credits were refunded."),
        ("byok", "Too slow.", "Too slow."),
        # The Item keeps 1000 characters, and a long reason never cuts the refund sentence.
        ("platform", "x" * 1200, "x" * 963 + " Your reserved Credits were refunded."),
    ],
    ids=["reserved_credits", "no_reservation", "long_message"],
)
async def test_failed_item_mentions_a_refund_only_when_credits_were_reserved(
    catalog: str, failure_message: str, stored: str
) -> None:
    async with _lifecycle_harness() as (sf, _storage, events, _queue, _clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="msg@example.com", username="msg", credits=10)
        if catalog == "byok":
            model_id = await _create_byok_model(sf, user_id)
        batch = await lifecycle.submit(
            user_id,
            BatchCreate(input_mode=InputMode.TEXT, model_row_id=model_id, text_input=SAMPLE_TEXT_CONCEPT),
        )

        async def _exec(_item: ClaimedItem, _waits: SlotWaits) -> FailItem:
            return FailItem(ItemFailureCode.TIMEOUT, failure_message, log_detail="raw upstream text")

        published: list[dict[str, object]] = []
        async with events.subscribe(str(batch.id)) as sub:
            await lifecycle.run_batch(batch.id, _exec)
            while (event := await sub.get(wait_seconds=0.2)) is not None:
                published.append(event)

        detail = await lifecycle.detail(user_id, batch.id)
        assert detail.items[0].error_message == stored
        assert [e["error"] for e in published if e["type"] == "item" and e["status"] == "failed"] == [stored]
        assert "raw upstream text" not in detail.model_dump_json() + str(published)
        async with sf() as session:
            user = await user_repo.get_user(session, user_id)
            assert user is not None
            assert user.credit_balance == 10
            [entry], _total = await log_repo.list_logs(session, category=LogCategory.BATCH)
            assert entry.details["error"] == "raw upstream text"


async def test_run_batch_midflight_cancel_race_and_stale_reset_and_recovery(tmp_path: Path) -> None:
    clock = _FakeClock()
    async with _lifecycle_harness(clock=clock, db_path=tmp_path / "race.db") as (
        sf,
        storage,
        events,
        _queue,
        _clock,
        lifecycle,
    ):
        alice_id, model_id = await _create_contributor(sf, email="race@example.com", username="race_u", credits=35)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, alice_id, model_id, storage, [ItemStatus.PENDING, ItemStatus.PENDING], now=clock()
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _exec(item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            entered.set()
            await release.wait()
            return CompleteItem(
                metadata=_sample_metadata(),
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

        # Stale PROCESSING reset in run_batch + stranded teardown ("interrupted")
        b2_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, alice_id, model_id, storage, [ItemStatus.PROCESSING], now=clock()
        )
        async with sf() as session:
            it = (await generation_repo.list_items(session, b2_id))[0]
            it.updated_at = clock() - STALE_PROCESSING - timedelta(minutes=1)
            await session.commit()

        entered2 = asyncio.Event()

        async def _hang(_item: ClaimedItem, _waits: SlotWaits) -> FailItem:
            entered2.set()
            await asyncio.sleep(10)
            return FailItem(ItemFailureCode.INTERNAL_ERROR, "never")

        t2 = asyncio.create_task(lifecycle.run_batch(b2_id, _hang, concurrency=1))
        await asyncio.wait_for(entered2.wait(), timeout=2.0)
        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2

        b2_detail = await lifecycle.detail(alice_id, b2_id)
        assert b2_detail.status == BatchStatus.FAILED
        assert b2_detail.items[0].error_code == "interrupted"
        interrupted = "Processing was interrupted. Please try again. Your reserved Credits were refunded."
        assert b2_detail.items[0].error_message == interrupted

        # Partial recover_stale emits item + progress SSE while preserving fresh PROCESSING item;
        # full recover_stale emits item + terminal batch SSE.
        b3_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, alice_id, model_id, storage, [ItemStatus.PROCESSING, ItemStatus.PROCESSING], now=clock()
        )
        async with sf() as session:
            b3 = await generation_repo.get_batch(session, b3_id)
            assert b3 is not None
            b3.status = BatchStatus.PROCESSING
            b3.started_at = clock()
            items3 = await generation_repo.list_items(session, b3_id)
            items3[0].updated_at = clock() - STALE_PROCESSING - timedelta(minutes=1)
            items3[1].updated_at = clock() - timedelta(minutes=1)
            await session.commit()

        partial_events: list[dict[str, object]] = []
        async with events.subscribe(str(b3_id)) as sub:
            assert await lifecycle.recover_stale(fail_all_inflight=False) == 1
            while True:
                ev = await sub.get(wait_seconds=0.2)
                if ev is None:
                    break
                partial_events.append(ev)
        assert [e["type"] for e in partial_events] == ["item", "progress"]
        assert (await lifecycle.detail(alice_id, b3_id)).status == BatchStatus.PROCESSING

        clock.advance(STALE_PROCESSING + timedelta(minutes=1))
        final_events: list[dict[str, object]] = []
        async with events.subscribe(str(b3_id)) as sub:
            assert await lifecycle.recover_stale(fail_all_inflight=False) == 1
            while True:
                ev = await sub.get(wait_seconds=0.2)
                if ev is None:
                    break
                final_events.append(ev)
        assert [e["type"] for e in final_events] == ["item", "batch"]
        assert final_events[-1]["status"] == BatchStatus.FAILED
        b3_detail = await lifecycle.detail(alice_id, b3_id)
        assert b3_detail.status == BatchStatus.FAILED
        assert all(i.error_code == "interrupted" for i in b3_detail.items)
        assert [i.error_message for i in b3_detail.items] == [interrupted, interrupted]
        assert [e["error"] for e in (partial_events[0], final_events[0])] == [interrupted, interrupted]

        async with sf() as session:
            _logs, total_batch_logs = await log_repo.list_logs(session, category=LogCategory.BATCH)
            assert total_batch_logs >= 3
            u = await user_repo.get_user(session, alice_id)
            assert u is not None
            assert u.credit_balance == 30  # 35 - 5 (only completed item in batch 1 kept charge)


def _completed(model_id: uuid.UUID) -> CompleteItem:
    return CompleteItem(
        metadata=_sample_metadata(),
        model_id=model_id,
        model_label="Gemini Flash",
        provider_name="Gemini",
        fallback_chain=(),
        elapsed_ms=10,
    )


async def test_recovery_keeps_waiting_items_of_a_long_running_batch(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "long.db") as (sf, storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="long@example.com", username="long_u", credits=50)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, user_id, model_id, storage, [ItemStatus.PENDING] * 10, now=clock()
        )

        async def _exec(_item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            clock.advance(timedelta(minutes=2))
            await lifecycle.recover_stale()
            return _completed(model_id)

        await lifecycle.run_batch(batch_id, _exec, concurrency=1)

        detail = await lifecycle.detail(user_id, batch_id)
        assert detail.status == BatchStatus.COMPLETED
        assert detail.completed_items == 10
        async with sf() as session:
            user = await user_repo.get_user(session, user_id)
            assert user is not None
            assert user.credit_balance == 0


async def test_second_delivery_of_a_running_batch_does_nothing(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "twice.db") as (sf, storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="twice@example.com", username="twice_u", credits=10)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, user_id, model_id, storage, [ItemStatus.PENDING] * 2, now=clock()
        )
        entered, release = asyncio.Event(), asyncio.Event()
        second_calls: list[uuid.UUID] = []

        async def _first(_item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            entered.set()
            await release.wait()
            return _completed(model_id)

        async def _second(item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            second_calls.append(item.item_id)
            return _completed(model_id)

        first_run = asyncio.create_task(lifecycle.run_batch(batch_id, _first, concurrency=1))
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        await asyncio.wait_for(lifecycle.run_batch(batch_id, _second, concurrency=1), timeout=2.0)
        release.set()
        await asyncio.wait_for(first_run, timeout=2.0)

        assert second_calls == []
        detail = await lifecycle.detail(user_id, batch_id)
        assert detail.status == BatchStatus.COMPLETED
        assert detail.completed_items == 2


async def _mark_batch_running(
    sf: async_sessionmaker[AsyncSession], batch_id: uuid.UUID, *, at: datetime
) -> None:
    """A run that started at `at`, with every Item last touched then."""
    async with sf() as session:
        await session.execute(
            update(GenerationBatch)
            .where(GenerationBatch.id == batch_id)
            .values(status=BatchStatus.PROCESSING, started_at=at, updated_at=at)
        )
        await session.execute(
            update(GenerationItem).where(GenerationItem.batch_id == batch_id).values(updated_at=at)
        )
        await session.commit()


async def test_recovery_fails_and_refunds_a_stopped_batch_once() -> None:
    async with _lifecycle_harness() as (sf, storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="dead@example.com", username="dead_u", credits=15)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf,
            lifecycle,
            user_id,
            model_id,
            storage,
            [ItemStatus.PROCESSING, ItemStatus.PENDING, ItemStatus.PENDING],
            now=clock(),
        )
        await _mark_batch_running(sf, batch_id, at=clock())
        clock.advance(timedelta(minutes=11))

        assert await lifecycle.recover_stale() == 3
        assert await lifecycle.recover_stale() == 0

        detail = await lifecycle.detail(user_id, batch_id)
        assert detail.status == BatchStatus.FAILED
        assert [i.error_code for i in detail.items] == ["interrupted"] * 3
        async with sf() as session:
            user = await user_repo.get_user(session, user_id)
            assert user is not None
            assert user.credit_balance == 15


async def test_recovering_a_stalled_item_does_not_prolong_a_stopped_batch() -> None:
    async with _lifecycle_harness() as (sf, storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="stall@example.com", username="stall_u", credits=15)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf,
            lifecycle,
            user_id,
            model_id,
            storage,
            [ItemStatus.PROCESSING, ItemStatus.COMPLETED, ItemStatus.PENDING],
            now=clock(),
        )
        started = clock()
        await _mark_batch_running(sf, batch_id, at=started)
        async with sf() as session:
            rows = await generation_repo.list_items(session, batch_id)
            rows[1].updated_at = started + timedelta(minutes=10)
            await session.commit()

        clock.advance(timedelta(minutes=11))
        assert await lifecycle.recover_stale() == 1  # only the stalled Item; the run moved 1 minute ago
        clock.advance(timedelta(minutes=9, seconds=30))
        assert await lifecycle.recover_stale() == 1  # the waiting Item, 10.5 minutes after real progress

        detail = await lifecycle.detail(user_id, batch_id)
        assert detail.status == BatchStatus.PARTIAL
        assert [i.status for i in detail.items] == ["failed", "completed", "failed"]


async def test_stopped_batch_is_taken_over_by_one_delivery_only(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "takeover.db") as (
        sf,
        storage,
        events,
        _queue,
        clock,
        lifecycle,
    ):
        user_id, model_id = await _create_contributor(sf, email="take@example.com", username="take_u", credits=10)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, user_id, model_id, storage, [ItemStatus.PROCESSING, ItemStatus.PENDING], now=clock()
        )
        await _mark_batch_running(sf, batch_id, at=clock())
        clock.advance(timedelta(minutes=11))
        calls: list[uuid.UUID] = []

        async def _exec(item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            calls.append(item.item_id)
            return _completed(model_id)

        batch_events_seen: list[object] = []
        async with events.subscribe(str(batch_id)) as sub:
            await asyncio.gather(
                lifecycle.run_batch(batch_id, _exec, concurrency=1),
                lifecycle.run_batch(batch_id, _exec, concurrency=1),
            )
            while (ev := await sub.get(wait_seconds=0.2)) is not None:
                if ev["type"] == "batch":
                    batch_events_seen.append(ev["status"])

        assert batch_events_seen == [BatchStatus.PROCESSING, BatchStatus.COMPLETED]
        assert len(calls) == len(set(calls)) == 2
        detail = await lifecycle.detail(user_id, batch_id)
        assert detail.completed_items == 2


@pytest.mark.parametrize(("api_timeout", "item_limit"), [(85, 212.5), (300, 540.0)])
async def test_item_time_limit_stays_below_the_stalled_threshold(api_timeout: int, item_limit: float) -> None:
    async with _lifecycle_harness() as (sf, storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="limit@example.com", username="limit_u")
        async with sf() as session:
            cfg = await provider_repo.get_settings_row(session)
            cfg.api_timeout_seconds = api_timeout
            await session.commit()
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, user_id, model_id, storage, [ItemStatus.PENDING], now=clock()
        )
        limits: list[float] = []

        async def _exec(item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            limits.append(item.timeout_seconds)
            return _completed(model_id)

        await lifecycle.run_batch(batch_id, _exec)

        assert limits == [item_limit]


def test_last_run_activity_ignores_waiting_and_interrupted_items() -> None:
    started = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)

    def _item(status: str, minutes: int, error_code: str = "") -> GenerationItem:
        return GenerationItem(status=status, error_code=error_code, updated_at=started + timedelta(minutes=minutes))

    idle = [_item(ItemStatus.PENDING, 9), _item(ItemStatus.FAILED, 8, "interrupted")]
    assert bl.last_run_activity(started, idle) == started
    worked = [_item(ItemStatus.PROCESSING, 3), _item(ItemStatus.COMPLETED, 5), _item(ItemStatus.FAILED, 4, "timeout")]
    moved = [*idle, *worked]
    assert bl.last_run_activity(started, moved) == started + timedelta(minutes=5)


async def test_asgi_and_ssr_routes_wire_through_container_batches(test_app: FastAPI) -> None:
    container = test_app.state.container
    assert hasattr(container, "batches")
    assert not hasattr(container.processor, "state")
    assert not hasattr(container.processor, "recover_stale_batches")

    install_fake_adapter(test_app, FakeProviderAdapter(fail=False))
    async with container.session_factory() as session:
        models = await ScopedCatalog(session, PLATFORM_SCOPE, container.settings).list_models()
        model_id = str(next(m.id for m in models if m.tier == "flash" and m.is_active))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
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

        install_fake_adapter(test_app, FakeProviderAdapter(fail=True))
        regen_res = await client.post(
            f"/api/v1/batches/{batch_id}/regenerate",
            headers=headers,
            json={"model_row_id": model_id},
        )
        assert regen_res.status_code == 200, regen_res.text
        await container.queue.drain()

        failed_res = await client.get(f"/api/v1/batches/{batch_id}", headers=headers)
        assert failed_res.json()["status"] == BatchStatus.FAILED

        install_fake_adapter(test_app, FakeProviderAdapter(fail=False))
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

        home_res = await client.get("/", headers=headers)
        assert home_res.status_code == 200
        history_res = await client.get("/history", headers=headers)
        assert history_res.status_code == 200


async def test_batch_detail_reports_when_the_run_started_and_whether_cancel_was_requested(
    test_app: FastAPI,
) -> None:
    container = test_app.state.container
    install_fake_adapter(test_app, FakeProviderAdapter(fail=False))
    async with container.session_factory() as session:
        models = await ScopedCatalog(session, PLATFORM_SCOPE, container.settings).list_models()
        model_id = str(next(m.id for m in models if m.tier == "flash" and m.is_active))
    payload = {"input_mode": "text", "model_row_id": model_id, "text_input": SAMPLE_TEXT_CONCEPT}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        headers = await register_contributor(client, email="run_state@example.com", username="run_state")

        ran_id = (await client.post("/api/v1/batches", headers=headers, json=payload)).json()["id"]
        await container.queue.drain()
        ran = (await client.get(f"/api/v1/batches/{ran_id}", headers=headers)).json()
        assert datetime.fromisoformat(ran["started_at"]).tzinfo is not None
        assert ran["cancel_requested"] is False

        waiting_id = (await client.post("/api/v1/batches", headers=headers, json=payload)).json()["id"]
        await client.post(f"/api/v1/batches/{waiting_id}/cancel", headers=headers)
        canceled = (await client.get(f"/api/v1/batches/{waiting_id}", headers=headers)).json()
        assert canceled["cancel_requested"] is True
        await container.queue.drain()


async def test_submit_rejects_expired_preview_before_reserving_credits() -> None:
    async with _lifecycle_harness() as (sf, storage, _events, queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="late@example.com", username="late", credits=10)
        [(stale_id, _)] = await _seed_uploaded_previews(sf, storage, user_id, ["stale.jpg"], now=clock())
        clock.advance(timedelta(minutes=31))
        [(fresh_id, _)] = await _seed_uploaded_previews(sf, storage, user_id, ["fresh.jpg"], now=clock())

        with pytest.raises(ConflictError, match=r"stale\.jpg"):
            await lifecycle.submit(
                user_id,
                BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=[fresh_id, stale_id]),
            )

        assert queue.enqueued == []
        assert await lifecycle.list_for_contributor(user_id) == []
        async with sf() as session:
            user = await user_repo.get_user(session, user_id)
            assert user is not None
            assert user.credit_balance == 10


async def test_submit_rejects_preview_repeated_or_already_used_by_an_item() -> None:
    async with _lifecycle_harness() as (sf, storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="twice@example.com", username="twice", credits=20)
        [(aid, _)] = await _seed_uploaded_previews(sf, storage, user_id, ["mug.jpg"], now=clock())

        with pytest.raises(DomainValidationError, match=r"mug\.jpg"):
            await lifecycle.submit(
                user_id,
                BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=[aid, aid]),
            )

        payload = BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=[aid])
        first = await lifecycle.submit(user_id, payload)
        with pytest.raises(ConflictError, match=r"mug\.jpg"):
            await lifecycle.submit(user_id, payload)

        assert [b.id for b in await lifecycle.list_for_contributor(user_id)] == [first.id]
        async with sf() as session:
            user = await user_repo.get_user(session, user_id)
            assert user is not None
            assert user.credit_balance == 15


async def test_concurrent_submits_of_one_preview_create_one_batch(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "race.db") as (sf, storage, _e, _q, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="race@example.com", username="race", credits=20)
        [(aid, _)] = await _seed_uploaded_previews(sf, storage, user_id, ["mug.jpg"], now=clock())
        payload = BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=[aid])

        results = await asyncio.gather(
            *(lifecycle.submit(user_id, payload) for _ in range(3)), return_exceptions=True
        )

        assert len([r for r in results if isinstance(r, ConflictError)]) == 2
        assert len(await lifecycle.list_for_contributor(user_id)) == 1
        async with sf() as session:
            user = await user_repo.get_user(session, user_id)
            assert user is not None
            assert user.credit_balance == 15


async def test_item_fails_and_refunds_when_preview_expires_before_it_is_claimed() -> None:
    async with _lifecycle_harness() as (sf, storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="slow@example.com", username="slow", credits=10)
        [(aid, key)] = await _seed_uploaded_previews(sf, storage, user_id, ["mug.jpg"], now=clock())
        batch = await lifecycle.submit(
            user_id, BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=[aid])
        )
        clock.advance(timedelta(minutes=31))
        assert await storage.get(key) is not None

        dispatcher = ModelDispatcher(sf, httpx.AsyncClient(), InMemoryRpmPacer(), None)
        previews = TemporaryPreviews(storage, clock=clock)
        await BatchProcessor(lifecycle, previews, dispatcher).process_batch(batch.id)

        detail = await lifecycle.detail(user_id, batch.id)
        assert detail.status == BatchStatus.FAILED
        assert detail.items[0].error_code == "asset_expired"
        async with sf() as session:
            user = await user_repo.get_user(session, user_id)
            assert user is not None
            assert user.credit_balance == 10


async def test_failed_commit_on_completion_keeps_the_preview_file(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _lifecycle_harness() as (sf, storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="commit@example.com", username="commit", credits=10)
        [(aid, key)] = await _seed_uploaded_previews(sf, storage, user_id, ["mug.jpg"], now=clock())
        batch = await lifecycle.submit(
            user_id, BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=[aid])
        )

        async def _complete(_item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            async def _broken_commit(_self: AsyncSession) -> None:
                raise RuntimeError("database went away")

            monkeypatch.setattr(AsyncSession, "commit", _broken_commit)
            return CompleteItem(
                metadata=_sample_metadata(),
                model_id=model_id,
                model_label="Gemini Flash",
                provider_name="Gemini",
                fallback_chain=(),
                elapsed_ms=1,
            )

        with contextlib.suppress(RuntimeError):
            await lifecycle.run_batch(batch.id, _complete)
        monkeypatch.undo()

        assert await storage.get(key) is not None


async def test_batch_reports_how_many_failed_items_can_be_retried() -> None:
    async with _lifecycle_harness() as (sf, storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="count@example.com", username="count", credits=30)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf,
            lifecycle,
            user_id,
            model_id,
            storage,
            [ItemStatus.FAILED, ItemStatus.FAILED, ItemStatus.CANCELED],
            now=clock(),
        )
        detail = await lifecycle.detail(user_id, batch_id)
        assert (detail.retryable_items, detail.regenerable_items) == (2, 3)

        clock.advance(timedelta(minutes=31))
        detail = await lifecycle.detail(user_id, batch_id)
        assert (detail.retryable_items, detail.regenerable_items) == (0, 0)
        assert (await lifecycle.list_for_contributor(user_id))[0].retryable_items == 0


async def test_submit_during_a_preview_delete_cannot_also_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "delete_race.db") as (sf, storage, _e, _q, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="dr@example.com", username="dr", credits=10)
        [(aid, _)] = await _seed_uploaded_previews(sf, storage, user_id, ["mug.jpg"], now=clock())
        payload = BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=[aid])
        submits: list[asyncio.Task[object]] = []
        real_check = generation_repo.preview_has_active_item

        async def _check_then_let_submit_run(session: AsyncSession, preview_id: uuid.UUID) -> bool:
            active = await real_check(session, preview_id)
            submits.append(asyncio.create_task(lifecycle.submit(user_id, payload)))
            await asyncio.wait(submits, timeout=0.5)
            return active

        monkeypatch.setattr(generation_repo, "preview_has_active_item", _check_then_let_submit_run)
        async with sf() as session:
            user = await user_repo.get_user(session, user_id)
            assert user is not None
            await TemporaryPreviews(storage, clock=clock).delete_owned(session, user, aid)

        with pytest.raises(ConflictError, match=r"mug\.jpg"):
            await submits[0]
        assert await lifecycle.list_for_contributor(user_id) == []


_NOT_STARTED = "Processing could not be started. Please try again in a moment. Your reserved Credits were refunded."


async def _balance_and_refunds(
    sf: async_sessionmaker[AsyncSession], user_id: uuid.UUID
) -> tuple[int, list[uuid.UUID]]:
    async with sf() as session:
        user = await user_repo.get_user(session, user_id)
        assert user is not None
        rows = await session.scalars(
            select(CreditTransaction.item_id).where(
                CreditTransaction.user_id == user_id,
                CreditTransaction.reason == CreditReason.GENERATION_REFUND,
            )
        )
        return user.credit_balance, [r for r in rows if r is not None]


async def test_submit_that_cannot_be_queued_returns_a_settled_batch_and_retry_works() -> None:
    async with _lifecycle_harness() as (sf, storage, _events, queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="down@example.com", username="down_u", credits=10)
        previews = await _seed_uploaded_previews(sf, storage, user_id, ["a.jpg", "b.jpg"], now=clock())
        queue.during_enqueue = _queue_is_down

        with structlog.testing.capture_logs() as server_log:
            batch = await lifecycle.submit(
                user_id,
                BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=[aid for aid, _ in previews]),
            )
        [logged] = [e for e in server_log if e["event"] == "batch_enqueue_failed"]
        assert logged["error"] == "ConnectionError: redis://queue.internal:6379 refused the connection"

        assert batch.status == BatchStatus.FAILED
        assert [i.status for i in batch.items] == ["failed", "failed"]
        assert [i.error_code for i in batch.items] == ["interrupted", "interrupted"]
        assert [i.error_message for i in batch.items] == [_NOT_STARTED, _NOT_STARTED]
        assert batch.failed_items == 2
        assert batch.retryable_items == 2
        assert batch.completed_at is not None
        balance, refunded = await _balance_and_refunds(sf, user_id)
        assert balance == 10
        assert sorted(refunded) == sorted(i.id for i in batch.items)
        async with sf() as session:
            logs, _total = await log_repo.list_logs(session, category=LogCategory.BATCH)
            assert "queue.internal" not in " ".join(f"{entry.message} {entry.details}" for entry in logs)

        queue.during_enqueue = None
        retried = await lifecycle.retry_failed(user_id, batch.id)
        assert retried.status == BatchStatus.PENDING

        async def _exec(_item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            return _completed(model_id)

        await lifecycle.run_batch(batch.id, _exec, concurrency=1)
        assert (await lifecycle.detail(user_id, batch.id)).status == BatchStatus.COMPLETED


async def test_retry_that_cannot_be_queued_settles_only_the_retried_items() -> None:
    async with _lifecycle_harness() as (sf, storage, events, queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="r2@example.com", username="r2_u", credits=15)
        previews = await _seed_uploaded_previews(sf, storage, user_id, ["a.jpg", "b.jpg", "c.jpg"], now=clock())
        batch = await lifecycle.submit(
            user_id,
            BatchCreate(input_mode=InputMode.MEDIA, model_row_id=model_id, asset_ids=[aid for aid, _ in previews]),
        )

        async def _first_run(item: ClaimedItem, _waits: SlotWaits) -> CompleteItem | FailItem:
            if item.filename == "a.jpg":
                return _completed(model_id)
            return FailItem(ItemFailureCode.TIMEOUT, "slow")

        await lifecycle.run_batch(batch.id, _first_run, concurrency=1)
        queue.during_enqueue = _queue_is_down

        published: list[dict[str, object]] = []
        async with events.subscribe(str(batch.id)) as sub:
            out = await lifecycle.retry_failed(user_id, batch.id)
            while (ev := await sub.get(wait_seconds=0.2)) is not None:
                published.append(ev)

        assert [e["type"] for e in published] == ["item", "item", "batch"]
        assert published[-1]["status"] == BatchStatus.PARTIAL
        assert out.status == BatchStatus.PARTIAL
        assert [i.status for i in out.items] == ["completed", "failed", "failed"]
        assert out.items[0].title == _sample_metadata().title
        assert [i.error_message for i in out.items[1:]] == [_NOT_STARTED, _NOT_STARTED]
        assert out.retryable_items == 2
        balance, _refunded = await _balance_and_refunds(sf, user_id)
        assert balance == 10  # 15 - the completed Item


async def test_regenerate_that_cannot_be_queued_is_not_counted() -> None:
    async with _lifecycle_harness() as (sf, _storage, _events, queue, _clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="regen0@example.com", username="regen0_u", credits=10)
        batch = await lifecycle.submit(
            user_id, BatchCreate(input_mode=InputMode.TEXT, model_row_id=model_id, text_input=SAMPLE_TEXT_CONCEPT)
        )

        async def _exec(_item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            return _completed(model_id)

        await lifecycle.run_batch(batch.id, _exec)
        balance_before, _ = await _balance_and_refunds(sf, user_id)
        queue.during_enqueue = _queue_is_down

        out = await lifecycle.regenerate(user_id, batch.id)

        assert out.status == BatchStatus.FAILED
        assert out.regen_count == 0
        assert out.can_regenerate is True
        assert out.items[0].error_message == _NOT_STARTED
        assert (await _balance_and_refunds(sf, user_id))[0] == balance_before


async def test_batch_run_before_the_queue_call_raised_keeps_its_result() -> None:
    async with _lifecycle_harness() as (sf, _storage, _events, queue, _clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="ran@example.com", username="ran_u", credits=10)

        async def _exec(_item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            return _completed(model_id)

        async def _accepted_then_raised(batch_id: uuid.UUID) -> None:
            await lifecycle.run_batch(batch_id, _exec)
            raise ConnectionError("reply lost")

        queue.during_enqueue = _accepted_then_raised

        out = await lifecycle.submit(
            user_id, BatchCreate(input_mode=InputMode.TEXT, model_row_id=model_id, text_input=SAMPLE_TEXT_CONCEPT)
        )

        assert out.status == BatchStatus.COMPLETED
        assert out.completed_items == 1
        balance, refunded = await _balance_and_refunds(sf, user_id)
        assert balance == 5
        assert refunded == []


async def test_late_delivery_of_a_settled_batch_calls_no_provider() -> None:
    async with _lifecycle_harness() as (sf, _storage, _events, queue, _clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="late1@example.com", username="late1_u", credits=10)
        queue.during_enqueue = _queue_is_down
        batch = await lifecycle.submit(
            user_id, BatchCreate(input_mode=InputMode.TEXT, model_row_id=model_id, text_input=SAMPLE_TEXT_CONCEPT)
        )
        called: list[uuid.UUID] = []

        async def _exec(item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            called.append(item.item_id)
            return _completed(model_id)

        await lifecycle.run_batch(batch.id, _exec)

        assert called == []
        assert (await lifecycle.detail(user_id, batch.id)).status == BatchStatus.FAILED


async def test_byok_batch_that_cannot_be_queued_settles_without_credits() -> None:
    async with _lifecycle_harness() as (sf, _storage, _events, queue, _clock, lifecycle):
        user_id, _model_id = await _create_contributor(sf, email="byokq@example.com", username="byokq_u", credits=10)
        byok_model_id = await _create_byok_model(sf, user_id)
        queue.during_enqueue = _queue_is_down

        out = await lifecycle.submit(
            user_id,
            BatchCreate(input_mode=InputMode.TEXT, model_row_id=byok_model_id, text_input=SAMPLE_TEXT_CONCEPT),
        )

        assert out.status == BatchStatus.FAILED
        assert out.items[0].error_message == "Processing could not be started. Please try again in a moment."
        balance, refunded = await _balance_and_refunds(sf, user_id)
        assert balance == 10
        assert refunded == []


async def test_queue_that_hangs_is_settled_after_the_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    assert batch_lifecycle_service.ENQUEUE_TIMEOUT_SECONDS == 10
    monkeypatch.setattr(batch_lifecycle_service, "ENQUEUE_TIMEOUT_SECONDS", 0.05)
    async with _lifecycle_harness() as (sf, _storage, _events, queue, _clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="hang@example.com", username="hang_u", credits=10)

        async def _hangs(_batch_id: uuid.UUID) -> None:
            await asyncio.Event().wait()

        queue.during_enqueue = _hangs

        out = await asyncio.wait_for(
            lifecycle.submit(
                user_id,
                BatchCreate(input_mode=InputMode.TEXT, model_row_id=model_id, text_input=SAMPLE_TEXT_CONCEPT),
            ),
            timeout=5.0,
        )

        assert out.status == BatchStatus.FAILED
        assert (await _balance_and_refunds(sf, user_id))[0] == 10


@pytest.mark.parametrize("first", ["worker", "settlement"])
async def test_only_one_of_settlement_and_a_worker_claim_wins(
    first: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "unqueued.db") as (
        sf,
        _storage,
        _events,
        queue,
        _clock,
        lifecycle,
    ):
        user_id, model_id = await _create_contributor(sf, email="win@example.com", username="win_u", credits=10)
        claim_run = generation_repo.claim_batch_run
        claim_unstarted = generation_repo.claim_unstarted_batch
        winner_holds_row = asyncio.Event()
        runs: list[asyncio.Task[None]] = []
        called: list[uuid.UUID] = []
        run_claims: list[bool] = []

        async def _exec(item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            called.append(item.item_id)
            return _completed(model_id)

        async def _hold() -> None:
            winner_holds_row.set()
            await asyncio.sleep(0.2)  # the other side reaches its write while this transaction is still open

        async def _claim_run_first(*args: Any, **kwargs: Any) -> bool:
            won = await claim_run(*args, **kwargs)
            run_claims.append(won)
            await _hold()
            return won

        async def _settle_first(*args: Any, **kwargs: Any) -> bool:
            won = await claim_unstarted(*args, **kwargs)
            runs.append(asyncio.create_task(lifecycle.run_batch(args[1], _exec)))
            await _hold()
            return won

        async def _deliver_then_raise(batch_id: uuid.UUID) -> None:
            if first == "worker":
                runs.append(asyncio.create_task(lifecycle.run_batch(batch_id, _exec)))
                await winner_holds_row.wait()
            raise ConnectionError("reply lost")

        if first == "worker":
            monkeypatch.setattr(generation_repo, "claim_batch_run", _claim_run_first)
        else:

            async def _record_run_claim(*args: Any, **kwargs: Any) -> bool:
                run_claims.append(await claim_run(*args, **kwargs))
                return run_claims[-1]

            monkeypatch.setattr(generation_repo, "claim_batch_run", _record_run_claim)
            monkeypatch.setattr(generation_repo, "claim_unstarted_batch", _settle_first)
        queue.during_enqueue = _deliver_then_raise

        out = await lifecycle.submit(
            user_id, BatchCreate(input_mode=InputMode.TEXT, model_row_id=model_id, text_input=SAMPLE_TEXT_CONCEPT)
        )
        await asyncio.wait_for(runs[0], timeout=5.0)

        final = await lifecycle.detail(user_id, out.id)
        balance, refunded = await _balance_and_refunds(sf, user_id)
        if first == "worker":
            assert run_claims == [True]
            assert final.status == BatchStatus.COMPLETED
            assert len(called) == 1
            assert (balance, refunded) == (5, [])
        else:
            assert run_claims == [False]  # the worker read it as waiting, then lost the claim
            assert final.status == BatchStatus.FAILED
            assert called == []
            assert (balance, len(refunded)) == (10, 1)


async def test_api_answers_201_with_the_settled_batch_when_the_queue_is_down(
    test_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(test_app.state.container.queue, "enqueue_batch", _queue_is_down)
    async with test_app.state.container.session_factory() as session:
        models = await ScopedCatalog(session, PLATFORM_SCOPE, test_app.state.container.settings).list_models()
        model_id = str(next(m.id for m in models if m.tier == "flash" and m.is_active))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        headers = await register_contributor(client, email="asgi_down@example.com", username="asgi_down")
        before = await credit_balance(client, headers)

        res = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={"input_mode": "text", "model_row_id": model_id, "text_input": SAMPLE_TEXT_CONCEPT},
        )

        assert res.status_code == 201, res.text
        assert res.json()["status"] == BatchStatus.FAILED
        assert res.json()["items"][0]["error_message"] == _NOT_STARTED
        assert await credit_balance(client, headers) == before


async def test_a_late_queue_failure_leaves_a_newer_queueing_alone() -> None:
    async with _lifecycle_harness() as (sf, _storage, _events, queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="stale@example.com", username="stale_u", credits=30)

        async def _exec(_item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            return _completed(model_id)

        async def _runs_then_times_out_after_a_regenerate(batch_id: uuid.UUID) -> None:
            queue.during_enqueue = None
            await lifecycle.run_batch(batch_id, _exec)
            clock.advance(timedelta(seconds=5))
            await lifecycle.regenerate(user_id, batch_id)
            raise TimeoutError

        queue.during_enqueue = _runs_then_times_out_after_a_regenerate

        out = await lifecycle.submit(
            user_id, BatchCreate(input_mode=InputMode.TEXT, model_row_id=model_id, text_input=SAMPLE_TEXT_CONCEPT)
        )

        assert out.status == BatchStatus.PENDING
        assert out.regen_count == 1
        assert [i.status for i in out.items] == ["pending"]
        assert (await _balance_and_refunds(sf, user_id)) == (20, [])


async def test_events_that_hang_do_not_hold_back_the_settled_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(batch_lifecycle_service, "SETTLED_PUBLISH_TIMEOUT_SECONDS", 0.05)
    async with _lifecycle_harness() as (sf, _storage, events, queue, _clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="mute@example.com", username="mute_u", credits=10)

        async def _never_answers(*_args: object) -> None:
            await asyncio.Event().wait()

        monkeypatch.setattr(events, "publish", _never_answers)
        queue.during_enqueue = _queue_is_down

        out = await asyncio.wait_for(
            lifecycle.submit(
                user_id,
                BatchCreate(input_mode=InputMode.TEXT, model_row_id=model_id, text_input=SAMPLE_TEXT_CONCEPT),
            ),
            timeout=5.0,
        )

        assert out.status == BatchStatus.FAILED


# --- Waiting for a Peak RPM slot -----------------------------------------------


class _ScriptedCalls(FakeProviderAdapter):
    """Counts the generation calls; a call whose number is in `slow` answers only after `release`."""

    def __init__(self, *, slow: tuple[int, ...] = ()) -> None:
        super().__init__()
        self.calls = 0
        self._slow = slow
        self.called = asyncio.Event()
        self.answer = asyncio.Event()

    async def complete(self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: InferenceSpec) -> str:
        self.calls += 1
        self.called.set()
        if self.calls in self._slow:
            await self.answer.wait()
        return await super().complete(client, endpoint, spec)


@asynccontextmanager
async def _processor(
    sf: async_sessionmaker[AsyncSession],
    storage: MemoryTransitStorage,
    lifecycle: BatchLifecycle,
    clock: _FakeClock,
    adapter: _ScriptedCalls,
    *,
    rpm: int,
    item_timeout_seconds: float = 30.0,
    slots_taken: bool = False,
) -> AsyncIterator[BatchProcessor]:
    """The real processor, dispatcher and in-memory pacer, with every Provider at `rpm`."""
    pacer = InMemoryRpmPacer()
    async with sf() as session:
        await session.execute(update(AIProvider).values(peak_rpm=rpm))
        key_ids = list(await session.scalars(select(ProviderApiKey.id)))
        await session.commit()
    if slots_taken:
        for key_id in key_ids:
            await pacer.try_acquire(f"key:{key_id}", rpm)
    async with httpx.AsyncClient() as http:
        dispatcher = ModelDispatcher(sf, http, pacer, None, adapters={ProviderProtocol.GEMINI_NATIVE: adapter})
        yield BatchProcessor(
            lifecycle,
            TemporaryPreviews(storage, clock=clock),
            dispatcher,
            item_timeout_seconds=item_timeout_seconds,
        )


async def _until_waiting(sub: EventSubscription) -> dict[str, Any]:
    while (event := await sub.get(wait_seconds=2.0)) is not None:
        if event.get("waiting"):
            return event
    raise AssertionError("no Item reported that it waits")


async def _refunds(sf: async_sessionmaker[AsyncSession], user_id: uuid.UUID) -> int:
    async with sf() as session:
        rows = await session.scalars(
            select(CreditTransaction).where(
                CreditTransaction.user_id == user_id, CreditTransaction.reason == CreditReason.GENERATION_REFUND
            )
        )
        return len(list(rows))


async def test_items_waiting_for_a_slot_do_not_use_up_their_time(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "queue.db") as (sf, storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="q@example.com", username="q_u", credits=60)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, user_id, model_id, storage, [ItemStatus.PENDING] * 12, now=clock()
        )
        adapter = _ScriptedCalls()

        # A slot every 0.1 s: the last Item gets one long after its 0.5 s time limit.
        async with _processor(
            sf, storage, lifecycle, clock, adapter, rpm=600, item_timeout_seconds=0.5
        ) as processor:
            await processor.process_batch(batch_id)

        detail = await lifecycle.detail(user_id, batch_id)
        assert (detail.status, detail.completed_items, adapter.calls) == (BatchStatus.COMPLETED, 12, 12)
        assert await _refunds(sf, user_id) == 0


async def test_a_slow_provider_call_still_times_out_after_a_wait(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "slow.db") as (sf, storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="s@example.com", username="slow_u", credits=10)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, user_id, model_id, storage, [ItemStatus.PENDING] * 2, now=clock()
        )
        adapter = _ScriptedCalls(slow=(2,))  # the second call is made after a wait, and never answers

        async with _processor(
            sf, storage, lifecycle, clock, adapter, rpm=600, item_timeout_seconds=0.5
        ) as processor:
            await asyncio.wait_for(processor.process_batch(batch_id), timeout=5.0)

        detail = await lifecycle.detail(user_id, batch_id)
        assert detail.status == BatchStatus.PARTIAL
        [failed] = [i for i in detail.items if i.status == ItemStatus.FAILED]
        assert failed.error_code == "timeout"
        assert failed.error_message == (
            "Generation timed out waiting for the AI Provider. Try again or choose another Model."
            " Your reserved Credits were refunded."
        )
        assert await _refunds(sf, user_id) == 1


async def test_an_item_that_waits_until_its_preview_expires_fails_and_is_refunded(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "expire.db") as (sf, storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="e@example.com", username="exp_u", credits=10)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, user_id, model_id, storage, [ItemStatus.PENDING], now=clock()
        )
        async with sf() as session:
            await session.execute(update(TemporaryPreview).values(expires_at=clock() + timedelta(seconds=0.3)))
            await session.commit()
        adapter = _ScriptedCalls()

        async with _processor(
            sf, storage, lifecycle, clock, adapter, rpm=1, item_timeout_seconds=0.1, slots_taken=True
        ) as processor:
            await asyncio.wait_for(processor.process_batch(batch_id), timeout=5.0)

        detail = await lifecycle.detail(user_id, batch_id)
        assert detail.status == BatchStatus.FAILED
        assert detail.items[0].error_code == "timeout"
        assert detail.items[0].error_message == (
            "The AI Provider's queue was too long. Try again later or choose another Model."
            " Your reserved Credits were refunded."
        )
        assert (adapter.calls, await _refunds(sf, user_id)) == (0, 1)


async def test_cancel_stops_a_waiting_item_and_lets_a_provider_call_finish(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "cancel.db", heartbeat_seconds=0.05) as (
        sf,
        storage,
        events,
        _queue,
        clock,
        lifecycle,
    ):
        user_id, model_id = await _create_contributor(sf, email="c@example.com", username="can_u", credits=10)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, user_id, model_id, storage, [ItemStatus.PENDING] * 2, now=clock()
        )
        adapter = _ScriptedCalls(slow=(1,))

        async with (
            _processor(sf, storage, lifecycle, clock, adapter, rpm=1) as processor,
            events.subscribe(str(batch_id)) as sub,
        ):
            run = asyncio.create_task(processor.process_batch(batch_id))
            waiting = await _until_waiting(sub)
            assert waiting["status"] == ItemStatus.PROCESSING
            await asyncio.wait_for(adapter.called.wait(), timeout=2.0)

            await lifecycle.cancel(user_id, batch_id)
            while (event := await sub.get(wait_seconds=2.0)) is not None:
                if event.get("status") == ItemStatus.CANCELED:
                    break
            assert event is not None
            assert event["item_id"] == waiting["item_id"]

            adapter.answer.set()
            await asyncio.wait_for(run, timeout=5.0)

        detail = await lifecycle.detail(user_id, batch_id)
        assert (detail.status, detail.completed_items, detail.canceled_items) == (BatchStatus.CANCELED, 1, 1)
        assert (adapter.calls, await _refunds(sf, user_id)) == (1, 1)
        async with sf() as session:
            user = await user_repo.get_user(session, user_id)
            assert user is not None
            assert user.credit_balance == 5


async def test_a_long_wait_is_not_taken_for_a_stalled_item(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "alive.db", heartbeat_seconds=0.05) as (
        sf,
        storage,
        events,
        _queue,
        clock,
        lifecycle,
    ):
        user_id, model_id = await _create_contributor(sf, email="a@example.com", username="alive_u", credits=10)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, user_id, model_id, storage, [ItemStatus.PENDING], now=clock()
        )
        adapter = _ScriptedCalls()

        async with (
            _processor(sf, storage, lifecycle, clock, adapter, rpm=1, slots_taken=True) as processor,
            events.subscribe(str(batch_id)) as sub,
        ):
            run = asyncio.create_task(processor.process_batch(batch_id))
            await _until_waiting(sub)
            clock.advance(STALE_PROCESSING + timedelta(minutes=1))
            await asyncio.sleep(0.2)  # a heartbeat after the clock moved

            assert await lifecycle.recover_stale() == 0
            await asyncio.wait_for(processor.process_batch(batch_id), timeout=2.0)  # a second delivery
            detail = await lifecycle.detail(user_id, batch_id)
            assert detail.items[0].status == ItemStatus.PROCESSING

            await lifecycle.cancel(user_id, batch_id)
            await asyncio.wait_for(run, timeout=5.0)

        detail = await lifecycle.detail(user_id, batch_id)
        assert (detail.status, adapter.calls, await _refunds(sf, user_id)) == (BatchStatus.CANCELED, 0, 1)


async def test_without_heartbeats_recovery_still_finds_a_waiting_item(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "quiet.db", heartbeat_seconds=3600) as (
        sf,
        storage,
        events,
        _queue,
        clock,
        lifecycle,
    ):
        user_id, model_id = await _create_contributor(sf, email="n@example.com", username="quiet_u", credits=10)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, user_id, model_id, storage, [ItemStatus.PENDING], now=clock()
        )

        async with (
            _processor(sf, storage, lifecycle, clock, _ScriptedCalls(), rpm=1, slots_taken=True) as processor,
            events.subscribe(str(batch_id)) as sub,
        ):
            run = asyncio.create_task(processor.process_batch(batch_id))
            await _until_waiting(sub)  # the only heartbeat: the one on entering the wait
            clock.advance(STALE_PROCESSING + timedelta(minutes=1))

            assert await lifecycle.recover_stale() == 1
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run

        assert await _refunds(sf, user_id) == 1


async def test_a_waiting_item_stops_once_someone_else_has_settled_it(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "settled.db", heartbeat_seconds=0.05) as (
        sf,
        storage,
        events,
        _queue,
        clock,
        lifecycle,
    ):
        user_id, model_id = await _create_contributor(sf, email="o@example.com", username="other_u", credits=10)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, user_id, model_id, storage, [ItemStatus.PENDING], now=clock()
        )
        adapter = _ScriptedCalls()

        async with (
            _processor(sf, storage, lifecycle, clock, adapter, rpm=1, slots_taken=True) as processor,
            events.subscribe(str(batch_id)) as sub,
        ):
            run = asyncio.create_task(processor.process_batch(batch_id))
            await _until_waiting(sub)
            assert await lifecycle.recover_stale(fail_all_inflight=True) == 1
            await asyncio.wait_for(run, timeout=5.0)

        detail = await lifecycle.detail(user_id, batch_id)
        assert detail.items[0].error_code == "interrupted"
        assert (adapter.calls, await _refunds(sf, user_id)) == (0, 1)


async def test_an_item_whose_slot_comes_after_cancel_calls_no_provider(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "late.db", heartbeat_seconds=3600) as (
        sf,
        storage,
        events,
        _queue,
        clock,
        lifecycle,
    ):
        user_id, model_id = await _create_contributor(sf, email="l@example.com", username="late_u", credits=10)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, user_id, model_id, storage, [ItemStatus.PENDING], now=clock()
        )
        adapter = _ScriptedCalls()

        # The slot is free after 1.5 s, long before the next heartbeat.
        async with (
            _processor(sf, storage, lifecycle, clock, adapter, rpm=40, slots_taken=True) as processor,
            events.subscribe(str(batch_id)) as sub,
        ):
            run = asyncio.create_task(processor.process_batch(batch_id))
            await _until_waiting(sub)
            await lifecycle.cancel(user_id, batch_id)
            await asyncio.wait_for(run, timeout=5.0)

        detail = await lifecycle.detail(user_id, batch_id)
        assert (detail.status, adapter.calls, await _refunds(sf, user_id)) == (BatchStatus.CANCELED, 0, 1)


async def test_a_wait_gives_back_only_the_time_that_was_left(tmp_path: Path) -> None:
    async with _lifecycle_harness(db_path=tmp_path / "left.db") as (sf, storage, _events, _queue, clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="t@example.com", username="left_u", credits=10)
        batch_id = await _seed_media_batch_with_item_statuses(
            sf, lifecycle, user_id, model_id, storage, [ItemStatus.PENDING], now=clock()
        )

        async def _exec(_item: ClaimedItem, waits: SlotWaits) -> CompleteItem:
            await asyncio.sleep(0.3)
            async with waits.waiting():
                await asyncio.sleep(0.2)
            await asyncio.sleep(0.35)  # 0.65 s of work in all, more than the 0.5 s limit
            return _completed(model_id)

        await lifecycle.run_batch(batch_id, _exec, item_timeout_seconds=0.5)

        detail = await lifecycle.detail(user_id, batch_id)
        assert [i.error_code for i in detail.items] == ["timeout"]
