"""Behavioral tests for Issue #4: Vectors Content Type and media_type -> content_type rename."""

import csv
import io
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from alembic.config import Config
from fastapi import FastAPI

from alembic import command
from app.core.constants import DEFAULT_BASE_PROMPT, PREVIOUS_DEFAULT_BASE_PROMPT, UI_LABELS, format_ui_label
from app.db.seed import seed_database
from app.domain.model_dispatcher import InferenceSpec, VerifiedEndpoint
from app.models import AppSettings, GenerationItem
from app.models.enums import ExportFormat, ItemStatus
from app.schemas.ai import GeneratedMetadata
from app.services import csv_service
from app.services.prompt_service import build_json_schema, build_user_text, parse_model_output
from app.worker.queue import InProcessTaskQueue
from tests.conftest import (
    SAMPLE_TEXT_CONCEPT,
    FakeProviderAdapter,
    install_fake_adapter,
    register_contributor,
)


def _payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "pre_generation_audit": {
            "detected_modules": ["illustration"],
            "literal_visual_evidence": "Flat geometric icon set on white background",
            "ip_neutralization_check": "No trademarks",
            "commercial_concept": "Minimal business UI icon collection",
            "category_and_title_strategy": "Graphic Resources category",
            "keyword_strategy": "Vector and icon terms first",
        },
        "content_type": "Vectors",
        "category": "Graphic Resources",
        "title": "Minimalist flat vector business icon set isolated on clean white background",
        "keywords": "vector, icon, business, minimalist, flat, graphic, set, symbol, ui, web",
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize("canonical", ["Photos", "Illustrations", "Vectors", "Videos"])
def test_generated_metadata_accepts_all_four_canonical_content_types(canonical: str) -> None:
    meta = parse_model_output(json.dumps(_payload(content_type=canonical)))
    assert meta.content_type == canonical


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("vector", "Vectors"),
        ("Vectors", "Vectors"),
        ("  VECTORS  ", "Vectors"),
        ("svg", "Vectors"),
        ("SVG", "Vectors"),
        ("illustration", "Illustrations"),
        ("illustrations", "Illustrations"),
        ("graphic", "Illustrations"),
        ("graphics", "Illustrations"),
        ("3d render", "Illustrations"),
        ("render", "Illustrations"),
        ("photo", "Photos"),
        ("photos", "Photos"),
        ("photograph", "Photos"),
        ("photography", "Photos"),
        ("video", "Videos"),
        ("videos", "Videos"),
        ("footage", "Videos"),
        ("clip", "Videos"),
        ("movie", "Videos"),
    ],
)
def test_generated_metadata_normalizes_content_type_synonyms(raw_value: str, expected: str) -> None:
    meta = GeneratedMetadata.model_validate(_payload(content_type=raw_value))
    assert meta.content_type == expected


def test_generated_metadata_accepts_legacy_media_type_alias_when_content_type_absent() -> None:
    raw = _payload()
    raw.pop("content_type")
    raw["media_type"] = "vector"
    meta = parse_model_output(json.dumps(raw))
    assert meta.content_type == "Vectors"


def test_generated_metadata_prefers_content_type_over_legacy_media_type() -> None:
    raw = _payload(content_type="Vectors", media_type="Photos")
    meta = GeneratedMetadata.model_validate(raw)
    assert meta.content_type == "Vectors"


def test_generated_metadata_rejects_unknown_content_type() -> None:
    with pytest.raises(ValueError, match="failed validation"):
        parse_model_output(json.dumps(_payload(content_type="Templates")))


def test_build_json_schema_exposes_four_content_types() -> None:
    schema = build_json_schema()
    props = schema["properties"]
    assert "media_type" not in props
    assert props["content_type"] == {
        "type": "string",
        "enum": ["Photos", "Illustrations", "Vectors", "Videos"],
    }
    assert "content_type" in schema["required"]
    assert "media_type" not in schema["required"]


def test_build_user_text_instructs_vector_and_video_content_types() -> None:
    vector_text = build_user_text(text_input="", user_context="", has_image=True, original_filename="icon.svg")
    assert "content_type" in vector_text
    assert "'Vectors'" in vector_text
    assert "'Illustrations'" not in vector_text
    assert "media_type" not in vector_text

    video_text = build_user_text(text_input="", user_context="", has_image=True, original_filename="clip.mp4")
    assert "Set content_type to 'Videos'" in video_text
    assert "media_type" not in video_text


def test_default_base_prompt_defines_four_content_types() -> None:
    assert "content_type" in DEFAULT_BASE_PROMPT
    assert "CONTENT TYPE:" in DEFAULT_BASE_PROMPT
    for canonical in ("'Photos'", "'Illustrations'", "'Vectors'", "'Videos'"):
        assert canonical in DEFAULT_BASE_PROMPT
    assert "media_type" not in DEFAULT_BASE_PROMPT
    assert "MEDIA TYPE:" not in DEFAULT_BASE_PROMPT


def _completed_item(filename: str, content_type: str) -> GenerationItem:
    ts = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)
    return GenerationItem(
        original_filename=filename,
        status=ItemStatus.COMPLETED,
        content_type=content_type,
        category="Graphic Resources",
        category_id=8,
        title="Sample stock title for export verification",
        keywords="sample, stock, export",
        model_label_used="Gemini Flash",
        completed_at=ts,
        updated_at=ts,
    )


def test_adobe_stock_csv_uses_content_type_header_and_values() -> None:
    items = [
        _completed_item("photo.jpg", "Photos"),
        _completed_item("art.png", "Illustrations"),
        _completed_item("logo.svg", "Vectors"),
        _completed_item("clip.mp4", "Videos"),
    ]
    rows = list(csv.reader(io.StringIO(csv_service.build_csv(items, ExportFormat.ADOBE_STOCK))))
    assert rows[0][5] == "Content Type"
    assert "Media Type" not in rows[0]
    assert [row[5] for row in rows[1:]] == ["Photos", "Illustrations", "Vectors", "Videos"]


def test_shutterstock_csv_marks_illustrations_and_vectors_as_illustration_yes() -> None:
    items = [
        _completed_item("photo.jpg", "Photos"),
        _completed_item("art.png", "Illustrations"),
        _completed_item("logo.svg", "Vectors"),
        _completed_item("clip.mp4", "Videos"),
    ]
    rows = list(csv.reader(io.StringIO(csv_service.build_csv(items, ExportFormat.SHUTTERSTOCK))))
    assert rows[0][6] == "illustration"
    assert [row[6] for row in rows[1:]] == ["no", "yes", "yes", "no"]


class _StaticJsonAdapter(FakeProviderAdapter):
    def __init__(self, responses: list[str]) -> None:
        super().__init__()
        self._responses = list(responses)

    async def complete(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: InferenceSpec
    ) -> str:
        return self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]


async def test_batch_api_exposes_content_type_exports_csv_and_regenerates(test_app: FastAPI) -> None:
    adapter = _StaticJsonAdapter(
        [
            json.dumps(_payload(content_type="Vectors")),
            json.dumps(_payload(content_type="Illustrations")),
        ]
    )
    install_fake_adapter(test_app, adapter)

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = await register_contributor(client, email="vector-user@test.example", username="vectoruser")
        cfg_res = await client.get("/api/v1/config/public", headers=headers)
        assert cfg_res.status_code == 200
        model_row_id = next(m["id"] for m in cfg_res.json()["models"] if m["model_id"] == "gemini-4-hydrogen")

        create_res = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={
                "input_mode": "text",
                "model_row_id": model_row_id,
                "text_input": SAMPLE_TEXT_CONCEPT,
            },
        )
        assert create_res.status_code == 201, create_res.text
        batch_id = create_res.json()["id"]

        queue = test_app.state.container.queue
        assert isinstance(queue, InProcessTaskQueue)
        await queue.drain()

        detail_res = await client.get(f"/api/v1/batches/{batch_id}", headers=headers)
        assert detail_res.status_code == 200
        item = detail_res.json()["items"][0]
        assert item["content_type"] == "Vectors"
        assert "media_type" not in item

        adobe_res = await client.get(f"/api/v1/batches/{batch_id}/export.csv?format=adobe_stock", headers=headers)
        assert adobe_res.status_code == 200
        adobe_rows = list(csv.reader(io.StringIO(adobe_res.text)))
        assert adobe_rows[0][5] == "Content Type"
        assert adobe_rows[1][5] == "Vectors"

        ss_res = await client.get(f"/api/v1/batches/{batch_id}/export.csv?format=shutterstock", headers=headers)
        assert ss_res.status_code == 200
        ss_rows = list(csv.reader(io.StringIO(ss_res.text)))
        assert ss_rows[1][6] == "yes"

        regen_res = await client.post(f"/api/v1/batches/{batch_id}/regenerate", headers=headers, json={})
        assert regen_res.status_code == 200, regen_res.text
        await queue.drain()

        detail_after = await client.get(f"/api/v1/batches/{batch_id}", headers=headers)
        assert detail_after.status_code == 200
        assert detail_after.json()["items"][0]["content_type"] == "Illustrations"


async def test_seed_database_upgrades_untouched_legacy_base_prompt_only(test_app: FastAPI) -> None:
    container = test_app.state.container
    async with container.session_factory() as session:
        cfg = await session.get(AppSettings, 1)
        assert cfg is not None
        cfg.base_prompt = f"\n{PREVIOUS_DEFAULT_BASE_PROMPT.replace('\n', '\r\n')}  \n"
        await session.commit()

    async with container.session_factory() as session:
        await seed_database(session, container.settings)

    async with container.session_factory() as session:
        cfg = await session.get(AppSettings, 1)
        assert cfg is not None
        assert cfg.base_prompt == DEFAULT_BASE_PROMPT

        custom_prompt = "Custom Admin Base Prompt — do not overwrite."
        cfg.base_prompt = custom_prompt
        await session.commit()

    async with container.session_factory() as session:
        await seed_database(session, container.settings)

    async with container.session_factory() as session:
        cfg = await session.get(AppSettings, 1)
        assert cfg is not None
        assert cfg.base_prompt == custom_prompt


def _alembic_config_for(db_path: Path) -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    return cfg


def _seed_v0002_rows(db_path: Path, *, base_prompt: str) -> str:
    now = "2026-12-16 00:00:00"
    user_id = uuid.uuid4().hex
    batch_id = uuid.uuid4().hex
    item_id = uuid.uuid4().hex
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO app_settings (
                id, gemini_proxy_url, media_resolution, google_search_enabled, api_timeout_seconds,
                max_bulk_files, max_upload_mb, trial_credits, trial_days,
                tier_cost_lite, tier_cost_flash, tier_cost_pro, allow_free_byok,
                turnstile_enabled, turnstile_site_key, turnstile_secret_encrypted,
                base_prompt, created_at, updated_at
            ) VALUES (
                1, '', 'default', 0, 60, 50, 5, 20, 14, 1, 2, 5, 1, 0, '', '', ?, ?, ?
            )
            """,
            (base_prompt, now, now),
        )
        conn.execute(
            """
            INSERT INTO users (
                id, email, username, password_hash, role, plan_id, credit_balance,
                trial_expires_at, is_active, oauth_provider, oauth_sub, last_login_at,
                created_at, updated_at
            ) VALUES (?, 'mig@test.example', 'miguser', 'hash', 'user', NULL, 10, NULL, 1, NULL, NULL, NULL, ?, ?)
            """,
            (user_id, now, now),
        )
        conn.execute(
            """
            INSERT INTO generation_batches (
                id, user_id, input_mode, model_row_id, key_source, user_context, status,
                total_items, completed_items, failed_items, canceled_items, regen_count,
                cancel_requested, started_at, completed_at, created_at, updated_at
            ) VALUES (?, ?, 'text', NULL, 'platform', '', 'completed', 1, 1, 0, 0, 0, 0, ?, ?, ?, ?)
            """,
            (batch_id, user_id, now, now, now, now),
        )
        conn.execute(
            """
            INSERT INTO generation_items (
                id, batch_id, user_id, asset_id, original_filename, mime_type, text_input, status,
                commercial_concept, active_modules, media_type, category, category_id, title,
                keywords, audit, model_row_id, model_label_used, provider_name_used,
                fallback_chain, available_fallbacks, credits_reserved, credits_refunded,
                processing_time_ms, retry_count, error_code, error_message, completed_at,
                created_at, updated_at
            ) VALUES (
                ?, ?, ?, NULL, 'icon.svg', 'image/png', '', 'completed',
                'Vector icon', '[]', 'Illustrations', 'Graphic Resources', 8, 'Title',
                'vector, icon', '{}', NULL, 'Gemini Flash', 'Google Gemini',
                '[]', '[]', 2, 0, 100, 0, '', '', ?, ?, ?
            )
            """,
            (item_id, batch_id, user_id, now, now, now),
        )
        conn.commit()
    return item_id


@pytest.mark.parametrize(
    ("initial_prompt", "expected_after_upgrade", "expected_after_downgrade"),
    [
        (f"  {PREVIOUS_DEFAULT_BASE_PROMPT}  ", DEFAULT_BASE_PROMPT, PREVIOUS_DEFAULT_BASE_PROMPT),
        ("Custom admin prompt", "Custom admin prompt", "Custom admin prompt"),
    ],
)
def test_alembic_migration_0003_renames_column_and_safely_upgrades_prompt(
    tmp_path: Path,
    initial_prompt: str,
    expected_after_upgrade: str,
    expected_after_downgrade: str,
) -> None:
    db_path = tmp_path / "migration.db"
    cfg = _alembic_config_for(db_path)

    command.upgrade(cfg, "0002")
    item_id = _seed_v0002_rows(db_path, base_prompt=initial_prompt)

    command.upgrade(cfg, "head")
    with sqlite3.connect(db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(generation_items)").fetchall()}
        assert "content_type" in cols
        assert "media_type" not in cols
        row = conn.execute("SELECT content_type FROM generation_items WHERE id = ?", (item_id,)).fetchone()
        assert row == ("Illustrations",)
        prompt_row = conn.execute("SELECT base_prompt FROM app_settings WHERE id = 1").fetchone()
        assert prompt_row == (expected_after_upgrade,)

    command.downgrade(cfg, "0002")
    with sqlite3.connect(db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(generation_items)").fetchall()}
        assert "media_type" in cols
        assert "content_type" not in cols
        row = conn.execute("SELECT media_type FROM generation_items WHERE id = ?", (item_id,)).fetchone()
        assert row == ("Illustrations",)
        prompt_row = conn.execute("SELECT base_prompt FROM app_settings WHERE id = 1").fetchone()
        assert prompt_row == (expected_after_downgrade,)


def test_ui_labels_include_content_type_group() -> None:
    assert UI_LABELS["content_type"] == {
        "photos": "Photos",
        "illustrations": "Illustrations",
        "vectors": "Vectors",
        "videos": "Videos",
    }
    assert format_ui_label("vectors", "content_type") == "Vectors"
    assert format_ui_label("Illustrations", "content_type") == "Illustrations"


async def test_workspace_html_renders_content_type_card_and_labels(test_app: FastAPI) -> None:
    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = await register_contributor(client, email="ui-user@test.example", username="uiuser")
        res = await client.get("/", headers=headers)
        assert res.status_code == 200
        html = res.text
        assert '<span class="ds-label">Content Type</span>' in html
        assert "formatLabel('content_type', singleItem().content_type)" in html
        assert "copyField('content_type'" in html
        assert '<span class="ds-label">Media Type</span>' not in html
        assert "singleItem().media_type" not in html
