"""Atomic credit ledger operations."""

import uuid

from sqlalchemy import ColumnElement, case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainValidationError, InsufficientCreditsError
from app.domain.credit_history import CreditEntry
from app.models import CreditTransaction, GenerationItem, User
from app.models.enums import CreditReason, ItemStatus


async def _record(
    session: AsyncSession,
    user_id: uuid.UUID,
    delta: int,
    reason: str,
    batch_id: uuid.UUID | None,
    item_id: uuid.UUID | None,
    note: str | None,
    *,
    balance_after: int,
) -> CreditTransaction:
    tx = CreditTransaction(
        user_id=user_id,
        delta=delta,
        balance_after=balance_after,
        reason=reason,
        batch_id=batch_id,
        item_id=item_id,
        note=note,
    )
    session.add(tx)
    await session.flush()
    return tx


async def reserve(
    session: AsyncSession,
    user_id: uuid.UUID,
    cost: int,
    reason: str,
    batch_id: uuid.UUID | None = None,
    item_id: uuid.UUID | None = None,
    note: str | None = None,
) -> CreditTransaction | None:
    """Atomically subtract credits; raises when the balance is insufficient."""
    if cost <= 0:
        return None
    new_balance = await session.scalar(
        update(User)
        .where(User.id == user_id, User.credit_balance >= cost)
        .values(credit_balance=User.credit_balance - cost)
        .returning(User.credit_balance)
        .execution_options(synchronize_session="fetch")
    )
    if new_balance is None:
        raise InsufficientCreditsError(f"You need at least {cost} credit(s).")
    return await _record(
        session,
        user_id,
        -cost,
        reason,
        batch_id,
        item_id,
        note,
        balance_after=int(new_balance),
    )


async def grant(
    session: AsyncSession,
    user_id: uuid.UUID,
    amount: int,
    reason: str,
    batch_id: uuid.UUID | None = None,
    item_id: uuid.UUID | None = None,
    note: str | None = None,
) -> CreditTransaction | None:
    if amount <= 0:
        return None
    new_balance = await session.scalar(
        update(User)
        .where(User.id == user_id)
        .values(credit_balance=User.credit_balance + amount)
        .returning(User.credit_balance)
        .execution_options(synchronize_session="fetch")
    )
    if new_balance is None:
        return None
    return await _record(
        session,
        user_id,
        amount,
        reason,
        batch_id,
        item_id,
        note,
        balance_after=int(new_balance),
    )


async def adjust(session: AsyncSession, user_id: uuid.UUID, delta: int, note: str | None) -> CreditTransaction:
    if delta == 0:
        raise DomainValidationError("Credit adjustment delta cannot be zero.")
    if delta < 0:
        tx = await reserve(session, user_id, -delta, "admin_adjustment", note=note)
    else:
        tx = await grant(session, user_id, delta, "admin_adjustment", note=note)
    if tx is None:
        raise DomainValidationError("Credit adjustment delta cannot be zero.")
    return tx


async def reserve_item(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    cost: int,
    batch_id: uuid.UUID,
    item_id: uuid.UUID,
) -> int:
    """Reserve credits for a platform-key item. BYOK (cost 0) is free. Returns reserved amount."""
    if cost <= 0:
        return 0
    await reserve(session, user_id, cost, CreditReason.GENERATION_RESERVE, batch_id, item_id)
    return cost


async def refund_item_cas(session: AsyncSession, item: GenerationItem, note: str) -> bool:
    """Refund an item's reserved credits at most once via atomic SQL compare-and-swap."""
    if item.credits_reserved <= 0 or item.credits_refunded:
        return False
    if session.is_modified(item):
        await session.flush()
    claimed = await session.scalar(
        update(GenerationItem)
        .where(
            GenerationItem.id == item.id,
            GenerationItem.credits_reserved > 0,
            GenerationItem.credits_refunded.is_(False),
            GenerationItem.status != ItemStatus.COMPLETED,
        )
        .values(credits_refunded=True)
        .returning(GenerationItem.credits_reserved)
        .execution_options(synchronize_session="fetch")
    )
    if not claimed:
        item.credits_refunded = True
        return False
    item.credits_refunded = True
    await grant(
        session, item.user_id, int(claimed), CreditReason.GENERATION_REFUND, item.batch_id, item.id, note
    )
    await session.flush()
    return True


async def list_transactions(session: AsyncSession, user_id: uuid.UUID, limit: int = 100) -> list[CreditTransaction]:
    result = await session.scalars(
        select(CreditTransaction)
        .where(CreditTransaction.user_id == user_id)
        .order_by(CreditTransaction.created_at.desc())
        .limit(limit)
    )
    return list(result.all())


async def list_history(session: AsyncSession, user_id: uuid.UUID, limit: int = 50) -> list[CreditEntry]:
    """Newest first. Neighbouring Reservations and Refunds of one Batch make one entry, dated at the latest."""
    tx = CreditTransaction
    of_batch = tx.reason.in_([CreditReason.GENERATION_RESERVE, CreditReason.GENERATION_REFUND]) & tx.batch_id.is_not(
        None
    )
    group = case((of_batch, tx.batch_id), else_=tx.id)
    order = (tx.created_at, tx.id)
    # Only neighbouring rows are merged, so that each entry's change still leads to its balance. Rows of one
    # group are neighbours while their position in the whole ledger and in the group advance together.
    island = func.row_number().over(order_by=order) - func.row_number().over(partition_by=group, order_by=order)
    ledger = (
        select(
            tx.id,
            tx.reason,
            tx.delta,
            tx.balance_after,
            tx.note,
            tx.created_at,
            group.label("batch_group"),
            island.label("island"),
        )
        .where(tx.user_id == user_id)
        .subquery()
    )
    merged = (ledger.c.batch_group, ledger.c.island)

    def total(reason: str) -> ColumnElement[int]:
        return func.sum(case((ledger.c.reason == reason, ledger.c.delta), else_=0)).over(partition_by=merged)

    ranked = select(
        ledger,
        func.count().over(partition_by=merged).label("rows"),
        total(CreditReason.GENERATION_RESERVE).label("reserved"),
        total(CreditReason.GENERATION_REFUND).label("refunded"),
        func.row_number()
        .over(partition_by=merged, order_by=(ledger.c.created_at.desc(), ledger.c.id.desc()))
        .label("rank"),
    ).subquery()
    rows = await session.execute(
        select(ranked).where(ranked.c.rank == 1).order_by(ranked.c.created_at.desc(), ranked.c.id.desc()).limit(limit)
    )
    entries = []
    for row in rows.all():
        reason, delta, note = row.reason, row.delta, row.note or ""
        if row.rows > 1:
            reserved, refunded = -int(row.reserved), int(row.refunded)
            reason = CreditReason.GENERATION_RESERVE if reserved else CreditReason.GENERATION_REFUND
            delta = refunded - reserved
            note = f"{reserved} reserved, {refunded} refunded" if refunded else f"{reserved} reserved"
        entries.append(CreditEntry(row.id, reason, delta, row.balance_after, note, row.created_at))
    return entries
