"""The demo data behind `scripts/check.py shots` must add up like real data."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import demo_data
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import Base
from app.db.session import create_engine, create_session_factory
from app.models import CreditTransaction, GenerationBatch, GenerationItem, User
from app.models.enums import TERMINAL_BATCH_STATUSES, ItemStatus
from tests.conftest import build_test_settings


@asynccontextmanager
async def loaded(*, worst: bool) -> AsyncIterator[tuple[AsyncSession, demo_data.Accounts]]:
    settings = build_test_settings()
    engine = create_engine(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with create_session_factory(engine)() as session:
        accounts = await demo_data.load(session, settings, worst=worst)
        yield session, accounts
    await engine.dispose()


@pytest.mark.parametrize(("worst", "users", "longest_batch"), [(False, 5, 12), (True, 60, 50)])
async def test_ledger_and_batch_counters_add_up(worst: bool, users: int, longest_batch: int) -> None:
    async with loaded(worst=worst) as (session, accounts):
        all_users = (await session.scalars(select(User))).all()
        assert len(all_users) == users
        for user in all_users:
            total = await session.scalar(
                select(func.coalesce(func.sum(CreditTransaction.delta), 0)).where(CreditTransaction.user_id == user.id)
            )
            assert total == user.credit_balance, user.email

        batches = (await session.scalars(select(GenerationBatch))).all()
        assert len(batches) == 6
        assert {b.status for b in batches} == TERMINAL_BATCH_STATUSES
        assert max(b.total_items for b in batches) == longest_batch
        for batch in batches:
            items = (await session.scalars(select(GenerationItem).where(GenerationItem.batch_id == batch.id))).all()
            statuses = [i.status for i in items]
            assert batch.total_items == len(statuses)
            assert batch.completed_items == statuses.count(ItemStatus.COMPLETED)
            assert batch.failed_items == statuses.count(ItemStatus.FAILED)
            assert batch.canceled_items == statuses.count(ItemStatus.CANCELED)

        assert (accounts.empty is not None) == worst
        if worst:
            assert len(accounts.admin) == 90
            assert max(u.credit_balance for u in all_users) >= 1_000_000
