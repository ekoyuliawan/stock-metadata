"""Behavioral tests for the Temporary Preview lifecycle module and its routes (#20)."""

import asyncio
import csv
import io
import sqlite3
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from alembic import command
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.exceptions import StorageError
from app.db.base import Base, utcnow
from app.db.session import create_engine, create_session_factory
from app.domain.catalog_scope import PLATFORM_SCOPE
from app.domain.item_failure import ItemFailureCode
from app.models import GenerationItem, TemporaryPreview, User
from app.models.enums import ExportFormat, ItemStatus, ModelTier, PreviewStatus, UserRole
from app.repositories import provider_repo
from app.services import csv_service
from app.services.catalog_service import ScopedCatalog
from app.services.prompt_service import build_user_text
from app.services.temporary_previews import LoadedPreview, PreviewLoadFailure, TemporaryPreviews
from app.services.transit_storage import MemoryTransitStorage
from app.worker.queue import InProcessTaskQueue
from tests.conftest import (
    FakeProviderAdapter,
    alembic_config_for,
    install_fake_adapter,
    register_contributor,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
NOON = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


class _BrokenDeleteStorage(MemoryTransitStorage):
    async def delete(self, key: str) -> None:
        raise StorageError("Transit disk offline")


class _BrokenReadStorage(MemoryTransitStorage):
    async def get(self, key: str) -> bytes | None:
        raise StorageError("Transit disk offline")


@pytest.fixture
async def sf() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    settings = Settings(database_url="sqlite+aiosqlite:///:memory:")
    engine = create_engine(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield create_session_factory(engine)
    await engine.dispose()


async def _contributor(session: AsyncSession) -> User:
    user = User(email="p@example.com", username="p", password_hash="x", role=UserRole.MEMBER, credit_balance=0)
    session.add(user)
    await session.flush()
    return user


async def test_stored_preview_loads_until_thirty_minutes_then_expires(
    sf: async_sessionmaker[AsyncSession],
) -> None:
    now = NOON
    storage = MemoryTransitStorage()
    previews = TemporaryPreviews(storage, clock=lambda: now)
    async with sf() as session:
        user = await _contributor(session)
        preview = await previews.store(session, user, filename="mug.png", data=PNG)
        await session.commit()
        assert preview.expires_at == datetime(2026, 12, 24, 12, 30, tzinfo=UTC)

        loaded = await previews.load(preview.storage_key)
        assert loaded == LoadedPreview("image/png", PNG)

        now = NOON + timedelta(minutes=29)
        assert await previews.expire(session) == 0
        now = NOON + timedelta(minutes=30)
        assert await previews.expire(session) == 1

    gone = await previews.load(preview.storage_key)
    assert isinstance(gone, PreviewLoadFailure)
    assert gone.error_code == "asset_expired"
    async with sf() as session:
        row = await session.get(TemporaryPreview, preview.id)
        assert row is not None
        assert row.status == PreviewStatus.EXPIRED


async def test_expiry_is_recorded_even_when_the_file_cannot_be_deleted(
    sf: async_sessionmaker[AsyncSession],
) -> None:
    now = NOON
    previews = TemporaryPreviews(_BrokenDeleteStorage(), clock=lambda: now)
    async with sf() as session:
        preview = await previews.store(session, await _contributor(session), filename="mug.png", data=PNG)
        await session.commit()
        now = NOON + timedelta(minutes=31)
        assert await previews.expire(session) == 1
    async with sf() as session:
        row = await session.get(TemporaryPreview, preview.id)
        assert row is not None
        assert row.status == PreviewStatus.EXPIRED


async def test_load_reports_why_a_preview_cannot_be_used() -> None:
    storage = MemoryTransitStorage()
    previews = TemporaryPreviews(storage)
    await storage.put("u/not-an-image", b"plain text", "image/png")
    await storage.put("u/too-big", PNG + b"\x00" * (10 * 1024 * 1024), "image/png")

    failures: dict[str, tuple[str, str]] = {}
    for key in ("u/missing", "u/not-an-image", "u/too-big"):
        result = await previews.load(key)
        assert isinstance(result, PreviewLoadFailure)
        failures[key] = (result.error_code, result.message)
    assert failures == {
        "u/missing": (
            "asset_expired",
            "The temporary preview is no longer available. Previews are kept for up to 30 minutes. "
            "Please add the file again in a new batch.",
        ),
        "u/not-an-image": ("unsupported_media", "The temporary preview is not a valid JPEG, PNG, or WEBP image."),
        "u/too-big": ("unsupported_media", "The temporary preview exceeds the 10 MB limit for AI inspection."),
    }


async def test_load_keeps_the_storage_error_for_the_admin() -> None:
    result = await TemporaryPreviews(_BrokenReadStorage()).load("u/any")

    assert result == PreviewLoadFailure(
        ItemFailureCode.STORAGE_ERROR,
        "Temporary preview storage is unavailable. Please try again shortly.",
        log_detail="Transit disk offline",
    )


async def test_app_sessions_do_not_share_a_transaction(test_app: FastAPI) -> None:
    """A request and a background Item task run at once, so each needs its own connection."""
    factory = test_app.state.container.session_factory
    async with factory() as writer, factory() as reader:
        user = await _contributor(writer)
        assert await reader.get(User, user.id) is None


async def test_contributor_cannot_delete_a_preview_while_its_item_runs(test_app: FastAPI) -> None:
    adapter = FakeProviderAdapter(fail=True)
    adapter.entered, adapter.release = asyncio.Event(), asyncio.Event()
    install_fake_adapter(test_app, adapter)
    container = test_app.state.container
    assert isinstance(container.queue, InProcessTaskQueue)
    async with container.session_factory() as session:
        models = await ScopedCatalog(session, PLATFORM_SCOPE, container.settings).list_models()
        model_id = str(next(m for m in models if m.tier == ModelTier.LITE and m.is_active).id)

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        headers = await register_contributor(client, email="del@test.example", username="del_u")
        up = await client.post(
            "/api/v1/assets", headers={**headers, "X-Original-Filename": "mug.png"}, content=PNG
        )
        preview_url = f"/api/v1/assets/{up.json()['id']}"
        submitted = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={"input_mode": "media", "model_row_id": model_id, "asset_ids": [up.json()["id"]]},
        )
        assert submitted.status_code == 201, submitted.text
        await asyncio.wait_for(adapter.entered.wait(), timeout=5)
        assert (await client.delete(preview_url, headers=headers)).status_code == 409

        adapter.release.set()
        await container.queue.drain()
        assert (await client.delete(preview_url, headers=headers)).status_code == 200
        detail = (await client.get(f"/api/v1/batches/{submitted.json()['id']}", headers=headers)).json()
        assert detail["failed_items"] == 1
        assert detail["retryable_items"] == 0


def test_alembic_migration_0005_keeps_each_preview_on_its_first_item(tmp_path: Path) -> None:
    db_path = tmp_path / "mig0005.db"
    cfg = alembic_config_for(db_path)
    command.upgrade(cfg, "0004")

    preview = uuid.uuid4().hex
    rows = [("a" * 32, "12:00:00", preview), ("b" * 32, "12:00:01", preview), ("c" * 32, "11:00:00", None)]
    with sqlite3.connect(db_path) as conn:
        required = [
            (name, kind)
            for _, name, kind, notnull, default, _ in conn.execute("PRAGMA table_info(generation_items)")
            if notnull and default is None and name not in ("id", "created_at")
        ]
        for item_id, at, asset_id in rows:
            values: dict[str, object] = {
                name: 0 if any(t in kind.upper() for t in ("INT", "BOOL")) else "x" for name, kind in required
            }
            values |= {"id": item_id, "created_at": f"2026-12-24 {at}", "asset_id": asset_id, "title": item_id}
            columns = ", ".join(values)
            marks = ", ".join("?" for _ in values)
            conn.execute(f"INSERT INTO generation_items ({columns}) VALUES ({marks})", list(values.values()))

    command.upgrade(cfg, "head")
    with sqlite3.connect(db_path) as conn:
        kept = dict(conn.execute("SELECT id, asset_id FROM generation_items").fetchall())
        assert kept == {"a" * 32: preview, "b" * 32: None, "c" * 32: None}
        titles = {row[0] for row in conn.execute("SELECT title FROM generation_items")}
        assert titles == {"a" * 32, "b" * 32, "c" * 32}
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE generation_items SET asset_id = ? WHERE id = ?", (preview, "b" * 32))

    command.downgrade(cfg, "0004")
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE generation_items SET asset_id = ? WHERE id = ?", (preview, "b" * 32))


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        ("Tom & Jerry's #1, final+edit@2x.jpg", "Tom & Jerry's #1, final+edit@2x.jpg"),
        ("Sawah di Ubud, 日本の写真.jpg", "Sawah di Ubud, 日本の写真.jpg"),
        ("-sunset.jpg", "-sunset.jpg"),
        (".hidden.jpg", ".hidden.jpg"),
        ("C:\\photos\\a.jpg", "a.jpg"),
        ("../../a.jpg", "a.jpg"),
        ("  a\x00b\r\nc.jpg\t", "abc.jpg"),
        ("folder/", "preview.jpg"),
        ("..", "preview.jpg"),
        ("a" * 296 + ".jpg", "a" * 251 + ".jpg"),
    ],
)
async def test_upload_keeps_the_real_file_name(test_app: FastAPI, sent: str, stored: str) -> None:
    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        headers = await register_contributor(client, email="name@test.example", username="name_u")
        up = await client.post("/api/v1/assets", headers={**headers, "X-Original-Filename": quote(sent)}, content=PNG)

    assert up.status_code == 201, up.text
    assert up.json()["original_filename"] == stored
    async with test_app.state.container.session_factory() as session:
        preview = await session.get(TemporaryPreview, uuid.UUID(up.json()["id"]))
        assert preview is not None
        assert preview.original_filename == stored


@pytest.mark.parametrize("fmt", list(ExportFormat))
def test_csv_writes_the_file_name_as_it_is_and_neutralizes_other_cells(fmt: ExportFormat) -> None:
    names = ["Tom & Jerry's #1, final+edit@2x.jpg", "=1+1.jpg", "-sunset.jpg"]
    items = [
        GenerationItem(
            original_filename=name,
            status=ItemStatus.COMPLETED,
            content_type="Photos",
            category="Graphic Resources",
            title="=HYPERLINK(1)",
            keywords="-a, b",
            model_label_used="Gemini Flash",
            completed_at=NOON,
            updated_at=NOON,
        )
        for name in names
    ]

    rows = list(csv.reader(io.StringIO(csv_service.build_csv(items, fmt))))

    assert [row[0] for row in rows[1:]] == names
    assert rows[1][1:3] == ["'=HYPERLINK(1)", "'-a, b"]


def test_prompt_receives_only_the_restricted_file_name() -> None:
    text = build_user_text(text_input="", user_context="", has_image=True, original_filename="a<x> & <b>.svg")

    assert "<source_filename>a_x_ _ _b_.svg</source_filename>" in text
    assert "<x>" not in text
    assert "&" not in text


QUOTA_MESSAGE = (
    "You have too many temporary previews in use. "
    "Wait for your running Batch to finish, or try again in up to 30 minutes."
)


async def _set_upload_settings(app: FastAPI, *, max_bulk_files: int, max_upload_mb: int = 5) -> None:
    async with app.state.container.session_factory() as session:
        cfg = await provider_repo.get_settings_row(session)
        cfg.max_bulk_files, cfg.max_upload_mb = max_bulk_files, max_upload_mb
        await session.commit()


@pytest.fixture
async def client(test_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        yield http


async def _upload(client: httpx.AsyncClient, headers: dict[str, str], data: bytes = PNG) -> httpx.Response:
    return await client.post("/api/v1/assets", headers={**headers, "X-Original-Filename": "mug.png"}, content=data)


async def _fill(client: httpx.AsyncClient, headers: dict[str, str], count: int, data: bytes = PNG) -> list[str]:
    ids = []
    for _ in range(count):
        res = await _upload(client, headers, data)
        assert res.status_code == 201, res.text
        ids.append(res.json()["id"])
    return ids


def _transit_files(app: FastAPI) -> int:
    storage = app.state.container.storage
    assert isinstance(storage, MemoryTransitStorage)
    return len(storage.objects)


async def _assert_refused(
    app: FastAPI, client: httpx.AsyncClient, headers: dict[str, str], data: bytes = PNG
) -> None:
    before = _transit_files(app)
    res = await _upload(client, headers, data)
    assert res.status_code == 429, res.text
    assert res.json()["error"]["message"] == QUOTA_MESSAGE
    assert _transit_files(app) == before


async def test_account_holds_at_most_three_batches_of_previews(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    await _set_upload_settings(test_app, max_bulk_files=2)
    headers = await register_contributor(client, email="a@test.example", username="a_u")
    other = await register_contributor(client, email="b@test.example", username="b_u")
    ids = await _fill(client, headers, 6)

    await _assert_refused(test_app, client, headers)
    await _fill(client, other, 1)

    assert (await client.delete(f"/api/v1/assets/{ids[0]}", headers=headers)).status_code == 200
    await _fill(client, headers, 1)
    await _assert_refused(test_app, client, headers)


async def test_account_holds_at_most_80_mb_of_previews(test_app: FastAPI, client: httpx.AsyncClient) -> None:
    await _set_upload_settings(test_app, max_bulk_files=50, max_upload_mb=10)
    headers = await register_contributor(client, email="a@test.example", username="a_u")
    ten_mb = PNG + b"\x00" * (10 * 1024 * 1024 - len(PNG))
    await _fill(client, headers, 8, ten_mb)

    await _assert_refused(test_app, client, headers)


async def test_expired_previews_stop_counting_before_the_sweep_runs(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    offset = timedelta()
    container = test_app.state.container
    container.previews = TemporaryPreviews(container.storage, clock=lambda: utcnow() + offset)
    await _set_upload_settings(test_app, max_bulk_files=1)
    headers = await register_contributor(client, email="a@test.example", username="a_u")
    await _fill(client, headers, 3)
    await _assert_refused(test_app, client, headers)

    offset = timedelta(minutes=30)
    await _fill(client, headers, 1)


async def test_previews_of_a_running_batch_count_until_their_items_complete(
    test_app: FastAPI, client: httpx.AsyncClient
) -> None:
    adapter = FakeProviderAdapter()
    adapter.entered, adapter.release = asyncio.Event(), asyncio.Event()
    install_fake_adapter(test_app, adapter)
    await _set_upload_settings(test_app, max_bulk_files=1)
    container = test_app.state.container
    async with container.session_factory() as session:
        models = await ScopedCatalog(session, PLATFORM_SCOPE, container.settings).list_models()
        model_id = str(next(m for m in models if m.tier == ModelTier.LITE and m.is_active).id)
    headers = await register_contributor(client, email="a@test.example", username="a_u")
    ids = await _fill(client, headers, 3)
    submitted = await client.post(
        "/api/v1/batches",
        headers=headers,
        json={"input_mode": "media", "model_row_id": model_id, "asset_ids": ids[:1]},
    )
    assert submitted.status_code == 201, submitted.text
    await asyncio.wait_for(adapter.entered.wait(), timeout=5)

    await _assert_refused(test_app, client, headers)

    adapter.release.set()
    await container.queue.drain()
    await _fill(client, headers, 1)


async def test_simultaneous_uploads_cannot_pass_the_limit(test_app: FastAPI, client: httpx.AsyncClient) -> None:
    await _set_upload_settings(test_app, max_bulk_files=1)
    headers = await register_contributor(client, email="a@test.example", username="a_u")

    responses = await asyncio.gather(*(_upload(client, headers) for _ in range(8)))

    assert sorted(res.status_code for res in responses) == [201] * 3 + [429] * 5
    assert _transit_files(test_app) == 3
