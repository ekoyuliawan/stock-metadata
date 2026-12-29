"""The History page: what each Batch is called, and the credit history."""

import itertools
import json
import re
from typing import Any

import demo_data
import httpx
from fastapi import FastAPI
from sqlalchemy import select

from app.db.base import Base
from app.db.session import create_engine, create_session_factory
from app.domain.catalog_scope import PLATFORM_SCOPE
from app.models import User
from app.models.enums import CreditReason
from app.repositories import credit_repo, generation_repo
from app.services.catalog_service import ScopedCatalog
from tests.conftest import (
    FakeProviderAdapter,
    build_test_settings,
    install_fake_adapter,
    register_contributor,
)

CONCEPT = "A ceramic coffee mug on a wooden desk in warm morning light"


async def _boot(client: httpx.AsyncClient, headers: dict[str, str]) -> dict[str, Any]:
    page = await client.get("/history", headers=headers)
    assert page.status_code == 200
    match = re.search(r'<script id="history-boot" type="application/json">(.*?)</script>', page.text, re.S)
    assert match
    boot: dict[str, Any] = json.loads(match.group(1))
    return boot


async def test_history_names_each_batch_and_groups_its_credits(test_app: FastAPI) -> None:
    container = test_app.state.container
    install_fake_adapter(test_app, FakeProviderAdapter(fail=True))
    async with container.session_factory() as session:
        models = await ScopedCatalog(session, PLATFORM_SCOPE, container.settings).list_models()
        model_id = str(next(m.id for m in models if m.tier == "flash" and m.is_active))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        other = await register_contributor(client, email="other@example.com", username="other")
        other_boot = await _boot(client, other)
        client.cookies.clear()
        headers = await register_contributor(client, email="history@example.com", username="history")
        payload = {"input_mode": "text", "model_row_id": model_id, "text_input": CONCEPT}
        created = await client.post("/api/v1/batches", headers=headers, json=payload)
        assert created.status_code == 201, created.text
        await container.queue.drain()

        boot = await _boot(client, headers)
        (batch,) = boot["batches"]
        assert batch["first_item_name"] == CONCEPT
        assert batch["failed_items"] == 1

        # The Reservation and the Refund of one Batch are one entry.
        entry, grant = boot["credits"]
        assert grant["reason"] == CreditReason.TRIAL_GRANT
        assert entry["reason"] == CreditReason.GENERATION_RESERVE
        assert entry["delta"] == 0
        assert entry["balance_after"] == grant["balance_after"] == boot["balance"]
        reserved = re.fullmatch(r"(\d+) reserved, (\d+) refunded", entry["note"])
        assert reserved and reserved[1] == reserved[2]
        assert other_boot["batches"] == []
        assert len(other_boot["credits"]) == 1

    async with container.session_factory() as session:
        owner = await session.scalar(select(User).where(User.username == "other"))
        assert owner
        batch_id = (await credit_repo.list_transactions(session, owner.id))[0].batch_id
        assert batch_id is None
        # A Batch is named only for the account that owns it.
        mine = await session.scalar(select(User).where(User.username == "history"))
        assert mine
        (own_batch,) = await generation_repo.list_batches(session, mine.id)
        assert await generation_repo.first_item_names_by_batch(session, owner.id, [own_batch.id]) == {}


async def test_each_media_batch_is_named_by_its_first_item_and_partial_refunds_add_up() -> None:
    settings = build_test_settings()
    engine = create_engine(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with create_session_factory(engine)() as session:
        await demo_data.load(session, settings, worst=False)
        admin = await session.scalar(select(User).where(User.email == settings.bootstrap_admin_email.lower()))
        assert admin
        batches = await generation_repo.list_batches(session, admin.id)
        names = await generation_repo.first_item_names_by_batch(session, admin.id, [b.id for b in batches])
        assert names[batches[0].id] == "coffee-mug-001.jpg"
        entries = await credit_repo.list_history(session, admin.id)
        assert ("50 reserved, 20 refunded", -30) in [(e.note, e.delta) for e in entries]
        assert len(await credit_repo.list_history(session, admin.id, limit=2)) == 2
        # A grant between a Reservation and its Refund keeps them apart, so every balance still adds up.
        batch_id = batches[0].id
        await credit_repo.reserve(session, admin.id, 10, CreditReason.GENERATION_RESERVE, batch_id)
        await credit_repo.grant(session, admin.id, 50, CreditReason.ADMIN_ADJUSTMENT)
        await credit_repo.grant(session, admin.id, 5, CreditReason.GENERATION_REFUND, batch_id)
        newest = await credit_repo.list_history(session, admin.id, limit=4)
        assert [e.delta for e in newest[:3]] == [5, 50, -10]
        assert all(a.balance_after - a.delta == b.balance_after for a, b in itertools.pairwise(newest))
    await engine.dispose()


async def test_the_header_balance_has_thousands_separators(test_app: FastAPI) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        headers = await register_contributor(client, email="rich@example.com", username="rich")
        async with test_app.state.container.session_factory() as session:
            user = (await session.execute(select(User).where(User.username == "rich"))).scalar_one()
            await credit_repo.adjust(session, user.id, 1_000_000 - user.credit_balance, "Top-up")
            await session.commit()
        page = await client.get("/history", headers=headers)
    assert '<span id="header-credit-balance">1,000,000</span>' in page.text
