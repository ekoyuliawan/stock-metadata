"""Behavioral tests for recurring 30-day Plan Allowance credit renewals (#7)."""

import asyncio
import contextlib
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest
from alembic.config import Config
from fastapi import FastAPI
from sqlalchemy import Table
from sqlalchemy.exc import DBAPIError
from taskiq import Context

from alembic import command
from app.core.config import Settings
from app.core.constants import UI_LABELS, format_ui_label
from app.db.base import Base, utcnow
from app.db.seed import seed_database
from app.db.session import create_engine, create_session_factory
from app.domain.billing import (
    BILLING_PERIOD,
    BILLING_PERIOD_DAYS,
    initial_period_end,
    is_subscription_renewal_eligible,
    next_billing_period_end,
)
from app.main import create_app
from app.models import GenerationBatch, GenerationItem, Plan, Subscription, User
from app.models.enums import (
    BatchStatus,
    CreditReason,
    InputMode,
    ItemStatus,
    KeySource,
    PlanSlug,
    SubscriptionStatus,
    UserRole,
)
from app.repositories import credit_repo, generation_repo, user_repo
from app.services import billing_service
from app.services.batch_state import STALE_PROCESSING
from app.worker.main import renew_due_subscriptions_job
from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD, register_contributor


def test_billing_period_policy_and_ledger_labels() -> None:
    now = datetime(2026, 12, 16, 11, 0, 0, tzinfo=UTC)

    assert BILLING_PERIOD_DAYS == 30
    assert BILLING_PERIOD.days == 30

    assert initial_period_end(now, plan_allowance=500) == datetime(2027, 1, 15, 11, 0, 0, tzinfo=UTC)
    assert initial_period_end(now, plan_allowance=0) is None

    # On-time renewal preserves the 30-day billing anchor.
    assert next_billing_period_end(now, now) == datetime(2027, 1, 15, 11, 0, 0, tzinfo=UTC)
    # Slight delay (< 30 days overdue) preserves the original billing anchor.
    assert next_billing_period_end(now - timedelta(days=5), now) == datetime(2027, 1, 10, 11, 0, 0, tzinfo=UTC)
    # Exact 30-day overdue or multi-period offline catch-up resets anchor to now + 30 days.
    assert next_billing_period_end(now - timedelta(days=30), now) == datetime(2027, 1, 15, 11, 0, 0, tzinfo=UTC)
    assert next_billing_period_end(now - timedelta(days=75), now) == datetime(2027, 1, 15, 11, 0, 0, tzinfo=UTC)

    plan_id = uuid.uuid4()
    other_plan_id = uuid.uuid4()
    due = now - timedelta(minutes=1)
    assert (
        is_subscription_renewal_eligible(
            subscription_status=SubscriptionStatus.ACTIVE,
            current_period_end=due,
            contributor_is_active=True,
            contributor_plan_id=plan_id,
            subscription_plan_id=plan_id,
            plan_is_active=True,
            plan_allowance=500,
            now=now,
        )
        is True
    )
    assert (
        is_subscription_renewal_eligible(
            subscription_status=SubscriptionStatus.CANCELED,
            current_period_end=due,
            contributor_is_active=True,
            contributor_plan_id=plan_id,
            subscription_plan_id=plan_id,
            plan_is_active=True,
            plan_allowance=500,
            now=now,
        )
        is False
    )
    assert (
        is_subscription_renewal_eligible(
            subscription_status=SubscriptionStatus.ACTIVE,
            current_period_end=None,
            contributor_is_active=True,
            contributor_plan_id=plan_id,
            subscription_plan_id=plan_id,
            plan_is_active=True,
            plan_allowance=500,
            now=now,
        )
        is False
    )
    assert (
        is_subscription_renewal_eligible(
            subscription_status=SubscriptionStatus.ACTIVE,
            current_period_end=now + timedelta(seconds=1),
            contributor_is_active=True,
            contributor_plan_id=plan_id,
            subscription_plan_id=plan_id,
            plan_is_active=True,
            plan_allowance=500,
            now=now,
        )
        is False
    )
    assert (
        is_subscription_renewal_eligible(
            subscription_status=SubscriptionStatus.ACTIVE,
            current_period_end=due,
            contributor_is_active=False,
            contributor_plan_id=plan_id,
            subscription_plan_id=plan_id,
            plan_is_active=True,
            plan_allowance=500,
            now=now,
        )
        is False
    )
    assert (
        is_subscription_renewal_eligible(
            subscription_status=SubscriptionStatus.ACTIVE,
            current_period_end=due,
            contributor_is_active=True,
            contributor_plan_id=other_plan_id,
            subscription_plan_id=plan_id,
            plan_is_active=True,
            plan_allowance=500,
            now=now,
        )
        is False
    )
    assert (
        is_subscription_renewal_eligible(
            subscription_status=SubscriptionStatus.ACTIVE,
            current_period_end=due,
            contributor_is_active=True,
            contributor_plan_id=plan_id,
            subscription_plan_id=plan_id,
            plan_is_active=False,
            plan_allowance=500,
            now=now,
        )
        is False
    )
    assert (
        is_subscription_renewal_eligible(
            subscription_status=SubscriptionStatus.ACTIVE,
            current_period_end=due,
            contributor_is_active=True,
            contributor_plan_id=plan_id,
            subscription_plan_id=plan_id,
            plan_is_active=True,
            plan_allowance=0,
            now=now,
        )
        is False
    )

    assert CreditReason.PLAN_ALLOWANCE.value == "plan_allowance"
    assert UI_LABELS["ledger_reason"]["plan_allowance"] == "Plan Allowance"
    assert UI_LABELS["ledger_reason"]["purchase"] == "Plan Credits"
    assert format_ui_label("plan_allowance", "ledger_reason") == "Plan Allowance"


def _alembic_config_for(db_path: Path) -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    return cfg


def test_alembic_migration_0004_adds_and_drops_subscription_renewal_index(tmp_path: Path) -> None:
    assert isinstance(Subscription.__table__, Table)
    index_names = {idx.name for idx in Subscription.__table__.indexes}
    assert "ix_subscriptions_status_period_end" in index_names

    db_path = tmp_path / "mig0004.db"
    cfg = _alembic_config_for(db_path)

    command.upgrade(cfg, "0003")
    with sqlite3.connect(db_path) as conn:
        before_indexes = {row[1] for row in conn.execute("PRAGMA index_list(subscriptions)").fetchall()}
        assert "ix_subscriptions_status_period_end" not in before_indexes

    command.upgrade(cfg, "head")
    with sqlite3.connect(db_path) as conn:
        after_indexes = {row[1] for row in conn.execute("PRAGMA index_list(subscriptions)").fetchall()}
        assert "ix_subscriptions_status_period_end" in after_indexes
        cols = [
            row[2]
            for row in sorted(
                conn.execute("PRAGMA index_info(ix_subscriptions_status_period_end)").fetchall(),
                key=lambda r: r[0],
            )
        ]
        assert cols == ["status", "current_period_end"]

    command.downgrade(cfg, "0003")
    with sqlite3.connect(db_path) as conn:
        downgraded_indexes = {row[1] for row in conn.execute("PRAGMA index_list(subscriptions)").fetchall()}
        assert "ix_subscriptions_status_period_end" not in downgraded_indexes


async def test_activate_and_switch_plans_manage_subscriptions_and_ledger(test_app: FastAPI) -> None:
    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        headers = await register_contributor(
            client, email="plan_switch@test.example", username="plan_switch_contrib"
        )

    t0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(days=10)
    t2 = t1 + timedelta(days=5)
    t3 = t2 + timedelta(days=2)

    container = test_app.state.container
    async with container.session_factory() as session:
        contributor = await user_repo.get_user_by_email(session, "plan_switch@test.example")
        assert contributor is not None
        pro_plan = await user_repo.get_plan_by_slug(session, PlanSlug.PRO)
        agency_plan = await user_repo.get_plan_by_slug(session, PlanSlug.AGENCY)
        byok_plan = await user_repo.get_plan_by_slug(session, PlanSlug.BYOK_FREE)
        trial_plan = await user_repo.get_plan_by_slug(session, PlanSlug.TRIAL)
        assert pro_plan is not None and agency_plan is not None and byok_plan is not None and trial_plan is not None

        # Activate Pro Plan: sets 30-day period_end and grants 500 under plan_allowance.
        await billing_service.activate_plan(session, contributor, PlanSlug.PRO, now=t0)
        await session.commit()

        subs = await user_repo.list_subscriptions_for_user(session, contributor.id)
        assert len(subs) == 1
        assert subs[0].plan_id == pro_plan.id
        assert subs[0].status == SubscriptionStatus.ACTIVE
        assert subs[0].current_period_end == t0 + timedelta(days=30)

        txs = await credit_repo.list_transactions(session, contributor.id, limit=20)
        assert txs[0].reason == CreditReason.PLAN_ALLOWANCE
        assert txs[0].delta == 500

        # Switch Pro -> Agency: prior Pro subscription becomes CANCELED, Agency is ACTIVE with 30-day period_end.
        await billing_service.activate_plan(session, contributor, PlanSlug.AGENCY, now=t1)
        await session.commit()

        subs = await user_repo.list_subscriptions_for_user(session, contributor.id)
        assert len(subs) == 2
        assert subs[0].status == SubscriptionStatus.CANCELED
        assert subs[1].plan_id == agency_plan.id
        assert subs[1].status == SubscriptionStatus.ACTIVE
        assert subs[1].current_period_end == t1 + timedelta(days=30)

        txs = await credit_repo.list_transactions(session, contributor.id, limit=20)
        assert txs[0].reason == CreditReason.PLAN_ALLOWANCE
        assert txs[0].delta == 3000

        # Switch Agency -> BYOK Free: cancels Agency, creates BYOK Free with current_period_end=None, no grant.
        balance_before_byok = contributor.credit_balance
        await billing_service.activate_plan(session, contributor, PlanSlug.BYOK_FREE, now=t2)
        await session.commit()

        subs = await user_repo.list_subscriptions_for_user(session, contributor.id)
        assert len(subs) == 3
        assert subs[0].status == SubscriptionStatus.CANCELED
        assert subs[1].status == SubscriptionStatus.CANCELED
        assert subs[2].plan_id == byok_plan.id
        assert subs[2].status == SubscriptionStatus.ACTIVE
        assert subs[2].current_period_end is None
        assert contributor.credit_balance == balance_before_byok

        # Switch BYOK Free -> Trial: cancels BYOK Free, creates Trial with current_period_end=None, no grant.
        await billing_service.activate_plan(session, contributor, PlanSlug.TRIAL, now=t3)
        await session.commit()

        subs = await user_repo.list_subscriptions_for_user(session, contributor.id)
        assert len(subs) == 4
        assert [s.status for s in subs] == [
            SubscriptionStatus.CANCELED,
            SubscriptionStatus.CANCELED,
            SubscriptionStatus.CANCELED,
            SubscriptionStatus.ACTIVE,
        ]
        assert subs[3].plan_id == trial_plan.id
        assert subs[3].current_period_end is None
        assert contributor.credit_balance == balance_before_byok

        # Historical "purchase" ledger entry still formats as "Plan Credits".
        await credit_repo.grant(session, contributor.id, 10, CreditReason.PURCHASE, note="Legacy purchase")
        await session.commit()

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        history_res = await client.get("/history", headers=headers)
        assert history_res.status_code == 200, history_res.text
        assert "Plan Allowance" in history_res.text
        assert "Plan Credits" in history_res.text


def _build_local_file_settings(db_path: Path, transit_dir: Path, *, task_queue_backend: str = "inprocess") -> Settings:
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


async def test_renew_due_subscriptions_grants_once_catches_up_and_skips_ineligible(
    test_app: FastAPI,
) -> None:
    transport = httpx.ASGITransport(app=test_app)
    emails = [
        "due_ontime@test.example",
        "overdue_catchup@test.example",
        "legacy_null@test.example",
        "inactive_contributor@test.example",
        "mismatched_plan@test.example",
        "inactive_plan@test.example",
        "zero_credit@test.example",
        "future_due@test.example",
    ]
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for idx, email in enumerate(emails):
            await register_contributor(client, email=email, username=f"renew_contrib_{idx}")

    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    container = test_app.state.container
    async with container.session_factory() as session:
        pro_plan = await user_repo.get_plan_by_slug(session, PlanSlug.PRO)
        agency_plan = await user_repo.get_plan_by_slug(session, PlanSlug.AGENCY)
        byok_plan = await user_repo.get_plan_by_slug(session, PlanSlug.BYOK_FREE)
        assert pro_plan is not None and agency_plan is not None and byok_plan is not None

        custom_inactive_plan = Plan(
            slug="legacy_inactive",
            name="Legacy Inactive",
            monthly_credits=250,
            allow_pro_tier=False,
            price_cents=900,
            is_active=False,
        )
        session.add(custom_inactive_plan)
        await session.flush()

        contributors: dict[str, User] = {}
        for email in emails:
            contrib = await user_repo.get_user_by_email(session, email)
            assert contrib is not None
            contributors[email] = contrib

        # 1. On-time due Pro subscription (expired 2 hours ago -> old_end + 30d > now).
        await billing_service.activate_plan(
            session, contributors["due_ontime@test.example"], PlanSlug.PRO, now=now - timedelta(days=30, hours=2)
        )
        due_ontime_sub = (
            await user_repo.list_subscriptions_for_user(session, contributors["due_ontime@test.example"].id)
        )[-1]
        ontime_old_end = due_ontime_sub.current_period_end
        assert ontime_old_end == now - timedelta(hours=2)

        # 2. Multi-period overdue Agency subscription (expired 75 days ago -> resets to now + 30d, grants once).
        await billing_service.activate_plan(
            session, contributors["overdue_catchup@test.example"], PlanSlug.AGENCY, now=now - timedelta(days=105)
        )
        overdue_sub = (
            await user_repo.list_subscriptions_for_user(session, contributors["overdue_catchup@test.example"].id)
        )[-1]
        assert overdue_sub.current_period_end == now - timedelta(days=75)

        # 3. Legacy subscription with current_period_end = None.
        contributors["legacy_null@test.example"].plan_id = pro_plan.id
        await user_repo.add_subscription(
            session, contributors["legacy_null@test.example"].id, pro_plan.id, current_period_end=None
        )

        # 4. Inactive Contributor with due Pro subscription.
        await billing_service.activate_plan(
            session, contributors["inactive_contributor@test.example"], PlanSlug.PRO, now=now - timedelta(days=31)
        )
        contributors["inactive_contributor@test.example"].is_active = False

        # 5. Mismatched User.plan_id != Subscription.plan_id.
        await billing_service.activate_plan(
            session, contributors["mismatched_plan@test.example"], PlanSlug.PRO, now=now - timedelta(days=31)
        )
        contributors["mismatched_plan@test.example"].plan_id = agency_plan.id

        # 6. Inactive Plan with due subscription.
        contributors["inactive_plan@test.example"].plan_id = custom_inactive_plan.id
        await user_repo.add_subscription(
            session,
            contributors["inactive_plan@test.example"].id,
            custom_inactive_plan.id,
            current_period_end=now - timedelta(days=1),
        )

        # 7. Zero-credit Plan with non-null past current_period_end.
        contributors["zero_credit@test.example"].plan_id = byok_plan.id
        await user_repo.add_subscription(
            session,
            contributors["zero_credit@test.example"].id,
            byok_plan.id,
            current_period_end=now - timedelta(days=1),
        )

        # 8. Future due subscription (not yet due).
        await billing_service.activate_plan(
            session, contributors["future_due@test.example"], PlanSlug.PRO, now=now - timedelta(days=10)
        )

        await session.commit()

        initial_balances = {email: c.credit_balance for email, c in contributors.items()}

    renewed = await billing_service.renew_due_subscriptions(container.session_factory, now=now)
    assert renewed == 2

    # Repeat sweep at same timestamp grants nothing.
    assert await billing_service.renew_due_subscriptions(container.session_factory, now=now) == 0

    async with container.session_factory() as session:
        ontime_contributor = await user_repo.get_user_by_email(session, "due_ontime@test.example")
        overdue_contributor = await user_repo.get_user_by_email(session, "overdue_catchup@test.example")
        assert ontime_contributor is not None and overdue_contributor is not None
        assert ontime_contributor.credit_balance == initial_balances["due_ontime@test.example"] + 500
        assert overdue_contributor.credit_balance == initial_balances["overdue_catchup@test.example"] + 3000

        ontime_sub_after = (await user_repo.list_subscriptions_for_user(session, ontime_contributor.id))[-1]
        overdue_sub_after = (await user_repo.list_subscriptions_for_user(session, overdue_contributor.id))[-1]
        assert ontime_sub_after.current_period_end == ontime_old_end + timedelta(days=30)
        assert overdue_sub_after.current_period_end == now + timedelta(days=30)

        ontime_txs = await credit_repo.list_transactions(session, ontime_contributor.id, limit=10)
        assert ontime_txs[0].reason == CreditReason.PLAN_ALLOWANCE
        assert ontime_txs[0].delta == 500
        assert ontime_txs[0].balance_after == ontime_contributor.credit_balance

        for skipped_email in emails[2:]:
            skipped_contributor = await user_repo.get_user_by_email(session, skipped_email)
            assert skipped_contributor is not None
            assert skipped_contributor.credit_balance == initial_balances[skipped_email]


async def test_concurrent_renewal_sweeps_grant_at_most_once_and_retry_sqlite_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "concurrent_renew.db"
    settings = _build_local_file_settings(db_path, tmp_path / "transit")
    engine = create_engine(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    contributor_email = "concurrent_renew@test.example"

    try:
        async with session_factory() as session:
            await seed_database(session, settings)
            contributor = User(
                email=contributor_email,
                username="concurrent_renew_contrib",
                password_hash="hashed",
                role=UserRole.MEMBER,
                credit_balance=20,
                is_active=True,
            )
            session.add(contributor)
            await session.flush()
            await billing_service.activate_plan(session, contributor, PlanSlug.PRO, now=now - timedelta(days=31))
            await session.commit()
            contributor_id = contributor.id
            balance_after_activation = contributor.credit_balance

        results = await asyncio.gather(
            billing_service.renew_due_subscriptions(session_factory, now=now),
            billing_service.renew_due_subscriptions(session_factory, now=now),
            billing_service.renew_due_subscriptions(session_factory, now=now),
            billing_service.renew_due_subscriptions(session_factory, now=now),
        )
        assert sum(results) == 1

        async with session_factory() as session:
            contributor_after = await user_repo.get_user(session, contributor_id)
            assert contributor_after is not None
            assert contributor_after.credit_balance == balance_after_activation + 500
            txs = await credit_repo.list_transactions(session, contributor_id, limit=20)
            allowance_txs = [tx for tx in txs if tx.reason == CreditReason.PLAN_ALLOWANCE]
            assert len(allowance_txs) == 2

            # Seed another due period and verify commit_with_retry handles transient SQLite lock.
            sub = (await user_repo.list_subscriptions_for_user(session, contributor_id))[-1]
            sub.current_period_end = now - timedelta(minutes=5)
            await session.commit()

        commit_attempts = 0

        @contextlib.asynccontextmanager
        async def _flaky_session_factory() -> Any:
            async with session_factory() as session:
                real_commit = session.commit

                async def _commit_once_locked() -> None:
                    nonlocal commit_attempts
                    commit_attempts += 1
                    if commit_attempts == 1:
                        raise DBAPIError("COMMIT", {}, sqlite3.OperationalError("database is locked"))
                    await real_commit()

                monkeypatch.setattr(session, "commit", _commit_once_locked)
                yield session

        retried_count = await billing_service.renew_due_subscriptions(_flaky_session_factory, now=now)  # type: ignore[arg-type]
        assert retried_count == 1
        assert commit_attempts == 2

        async with session_factory() as session:
            contributor_final = await user_repo.get_user(session, contributor_id)
            assert contributor_final is not None
            assert contributor_final.credit_balance == balance_after_activation + 1000
    finally:
        await engine.dispose()


async def _bootstrap_sqlite_schema(settings: Settings) -> None:
    engine = create_engine(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()


async def _stop_watchdog(app: FastAPI) -> None:
    container = app.state.container
    if container.watchdog_task is not None:
        container.watchdog_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await container.watchdog_task
        container.watchdog_task = None


async def _seed_stale_inflight_item(session: Any, *, user_id: uuid.UUID) -> uuid.UUID:
    ts = utcnow() - (STALE_PROCESSING + timedelta(minutes=2))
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
        text_input="Stale concept",
        status=ItemStatus.PROCESSING,
        credits_reserved=0,
        credits_refunded=False,
        updated_at=ts,
    )
    session.add(item)
    await session.flush()
    return item.id


async def test_local_mode_startup_and_watchdog_renew_due_subscriptions_with_fault_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "local_renewal.db"
    transit_dir = tmp_path / "transit"
    settings = _build_local_file_settings(db_path, transit_dir, task_queue_backend="inprocess")
    await _bootstrap_sqlite_schema(settings)

    email = "local_renewal@test.example"

    # Session 1: register Contributor, activate Pro plan with a due period_end in the past.
    app1 = create_app(settings)
    async with app1.router.lifespan_context(app1):
        await _stop_watchdog(app1)
        transport = httpx.ASGITransport(app=app1)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await register_contributor(client, email=email, username="local_renewal_contrib")

        async with app1.state.container.session_factory() as session:
            contributor = await user_repo.get_user_by_email(session, email)
            assert contributor is not None
            await billing_service.activate_plan(
                session, contributor, PlanSlug.PRO, now=utcnow() - timedelta(days=31)
            )
            await session.commit()
            contributor_id = contributor.id
            balance_before_startup = contributor.credit_balance

    # Session 2: Local Mode startup immediately renews the due subscription.
    app2 = create_app(settings)
    async with app2.router.lifespan_context(app2):
        await _stop_watchdog(app2)
        async with app2.state.container.session_factory() as session:
            contributor_after_startup = await user_repo.get_user(session, contributor_id)
            assert contributor_after_startup is not None
            assert contributor_after_startup.credit_balance == balance_before_startup + 500
            sub = (await user_repo.list_subscriptions_for_user(session, contributor_id))[-1]
            assert sub.current_period_end is not None
            assert sub.current_period_end > utcnow()

            # Make subscription due again for watchdog tick verification.
            sub.current_period_end = utcnow() - timedelta(minutes=2)
            await session.commit()

        app2.state.container.start_watchdog(interval_seconds=0.02)
        async with asyncio.timeout(3.0):
            while True:
                async with app2.state.container.session_factory() as session:
                    contributor_polled = await user_repo.get_user(session, contributor_id)
                    if (
                        contributor_polled is not None
                        and contributor_polled.credit_balance == balance_before_startup + 1000
                    ):
                        break
                await asyncio.sleep(0.01)

        await _stop_watchdog(app2)

        # Verify fault isolation: renewal error on startup/watchdog does not crash startup or block Recovery.
        async with app2.state.container.session_factory() as session:
            stale_item_id = await _seed_stale_inflight_item(session, user_id=contributor_id)
            await session.commit()

    renewal_attempts = 0

    async def _failing_renew(session_factory: Any, *, now: datetime | None = None) -> int:
        nonlocal renewal_attempts
        _ = (session_factory, now)
        renewal_attempts += 1
        raise RuntimeError("Simulated billing renewal fault")

    monkeypatch.setattr(billing_service, "renew_due_subscriptions", _failing_renew)

    app3 = create_app(settings)
    async with app3.router.lifespan_context(app3):
        assert renewal_attempts == 1
        await _stop_watchdog(app3)

        async with app3.state.container.session_factory() as session:
            recovered = await generation_repo.get_item(session, stale_item_id)
            assert recovered is not None
            assert recovered.status == ItemStatus.FAILED

            watchdog_stale_item_id = await _seed_stale_inflight_item(session, user_id=contributor_id)
            await session.commit()

        app3.state.container.start_watchdog(interval_seconds=0.02)
        async with asyncio.timeout(3.0):
            while True:
                async with app3.state.container.session_factory() as session:
                    item = await generation_repo.get_item(session, watchdog_stale_item_id)
                    if item is not None and item.status == ItemStatus.FAILED:
                        break
                await asyncio.sleep(0.01)

        assert renewal_attempts >= 2


async def test_production_mode_skips_web_renewal_and_runs_via_taskiq_scheduled_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "prod_renewal.db"
    transit_dir = tmp_path / "transit"
    local_seed_settings = _build_local_file_settings(db_path, transit_dir, task_queue_backend="inprocess")
    await _bootstrap_sqlite_schema(local_seed_settings)

    email = "prod_renewal@test.example"
    seed_app = create_app(local_seed_settings)
    async with seed_app.router.lifespan_context(seed_app):
        await _stop_watchdog(seed_app)
        transport = httpx.ASGITransport(app=seed_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await register_contributor(client, email=email, username="prod_renewal_contrib")

        async with seed_app.state.container.session_factory() as session:
            contributor = await user_repo.get_user_by_email(session, email)
            assert contributor is not None
            await billing_service.activate_plan(
                session, contributor, PlanSlug.PRO, now=utcnow() - timedelta(days=31)
            )
            stale_item_id = await _seed_stale_inflight_item(session, user_id=contributor.id)
            await session.commit()
            contributor_id = contributor.id
            balance_before = contributor.credit_balance

    monkeypatch.setattr("app.worker.main.broker.startup", AsyncMock())
    monkeypatch.setattr("app.worker.main.broker.shutdown", AsyncMock())

    prod_settings = _build_local_file_settings(db_path, transit_dir, task_queue_backend="taskiq")
    prod_app = create_app(prod_settings)
    async with prod_app.router.lifespan_context(prod_app):
        container = prod_app.state.container
        await _stop_watchdog(prod_app)

        # Web startup in Production Mode must NOT run subscription renewal.
        async with container.session_factory() as session:
            contrib_after_startup = await user_repo.get_user(session, contributor_id)
            assert contrib_after_startup is not None
            assert contrib_after_startup.credit_balance == balance_before
            # Confirm Recovery ran on startup, then seed another stale item to prove a full watchdog tick runs.
            startup_item = await generation_repo.get_item(session, stale_item_id)
            assert startup_item is not None and startup_item.status == ItemStatus.FAILED
            watchdog_item_id = await _seed_stale_inflight_item(session, user_id=contributor_id)
            await session.commit()

        container.start_watchdog(interval_seconds=0.02)
        async with asyncio.timeout(3.0):
            while True:
                async with container.session_factory() as session:
                    item = await generation_repo.get_item(session, watchdog_item_id)
                    if item is not None and item.status == ItemStatus.FAILED:
                        break
                await asyncio.sleep(0.01)

        await _stop_watchdog(prod_app)

        # After a full Production Mode watchdog tick, renewal still did NOT run.
        async with container.session_factory() as session:
            contrib_after_watchdog = await user_repo.get_user(session, contributor_id)
            assert contrib_after_watchdog is not None
            assert contrib_after_watchdog.credit_balance == balance_before
        assert await container.renew_due_subscriptions() == 0

        # Verify Taskiq task registration & schedule metadata, then run it as Production Mode scheduler/worker.
        assert renew_due_subscriptions_job.task_name == "renew_due_subscriptions"
        assert renew_due_subscriptions_job.labels.get("schedule") == [{"cron": "0 * * * *"}]

        fake_context = cast(Context, SimpleNamespace(state=SimpleNamespace(container=container)))
        worker_renewed = await renew_due_subscriptions_job.original_func(context=fake_context)
        assert worker_renewed == 1

        async with container.session_factory() as session:
            contrib_after_worker = await user_repo.get_user(session, contributor_id)
            assert contrib_after_worker is not None
            assert contrib_after_worker.credit_balance == balance_before + 500
            sub_after = (await user_repo.list_subscriptions_for_user(session, contributor_id))[-1]
            assert sub_after.current_period_end is not None
            assert sub_after.current_period_end > utcnow()
