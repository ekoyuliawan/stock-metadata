"""Behavioral tests for Regenerate eligibility, Temporary Preview expiry, and Workspace UX (#1)."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy import event

from app.db.base import utcnow
from app.domain.batch_lifecycle import compute_can_regenerate, is_preview_available
from app.domain.catalog_scope import PLATFORM_SCOPE
from app.domain.model_dispatcher import InferenceSpec, VerifiedEndpoint
from app.models.enums import BatchStatus, ModelTier, PreviewStatus
from app.repositories import generation_repo
from app.services.ai_adapters.base import AdapterError
from app.services.catalog_service import ScopedCatalog
from app.worker.queue import InProcessTaskQueue
from tests.conftest import (
    SAMPLE_TEXT_CONCEPT,
    VALID_METADATA_JSON,
    FakeProviderAdapter,
    credit_balance,
    install_fake_adapter,
    register_contributor,
)

VALID_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)


class ScriptedProviderAdapter(FakeProviderAdapter):
    """Boundary double that fails any call whose prompt mentions a configured filename."""

    def __init__(self, fail_names: set[str] | None = None) -> None:
        super().__init__()
        self.fail_names: set[str] = set(fail_names or ())
        self.calls: int = 0

    async def complete(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: InferenceSpec
    ) -> str:
        self.calls += 1
        if any(name in spec.user_text for name in self.fail_names):
            raise AdapterError("Model rejected request", kind="invalid_request", http_status=400)
        return VALID_METADATA_JSON


async def _pick_lite_model_id(app: FastAPI) -> str:
    container = app.state.container
    async with container.session_factory() as session:
        models = await ScopedCatalog(session, PLATFORM_SCOPE, container.settings).list_models()
        lite = next(m for m in models if m.tier == ModelTier.LITE and m.is_active)
        return str(lite.id)


async def _upload_preview(
    client: httpx.AsyncClient, headers: dict[str, str], filename: str
) -> dict[str, Any]:
    res = await client.post(
        "/api/v1/assets",
        headers={**headers, "X-Original-Filename": filename},
        content=VALID_PNG_BYTES,
    )
    assert res.status_code == 201, res.text
    return dict(res.json())


def test_domain_preview_availability_and_can_regenerate_rules() -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)

    # Exact expiry boundary (expires_at <= now) is ineligible.
    assert is_preview_available(PreviewStatus.UPLOADED, now + timedelta(seconds=1), now=now) is True
    assert is_preview_available(PreviewStatus.UPLOADED, now, now=now) is False
    assert is_preview_available(PreviewStatus.UPLOADED, now - timedelta(seconds=1), now=now) is False
    assert is_preview_available(PreviewStatus.DELETED, now + timedelta(minutes=10), now=now) is False
    assert is_preview_available(PreviewStatus.EXPIRED, now + timedelta(minutes=10), now=now) is False
    assert is_preview_available(PreviewStatus.PENDING, now + timedelta(minutes=10), now=now) is False
    assert is_preview_available(None, now + timedelta(minutes=10), now=now) is False
    assert is_preview_available(PreviewStatus.UPLOADED, None, now=now) is False

    # Running batches cannot be regenerated even with available sources.
    assert not compute_can_regenerate(
        status=BatchStatus.PENDING, regen_count=0, regenerable_items=2, max_regenerations=3
    )
    assert not compute_can_regenerate(
        status=BatchStatus.PROCESSING, regen_count=0, regenerable_items=2, max_regenerations=3
    )

    # Terminal batches with live sources and remaining regen budget are regenerable.
    assert compute_can_regenerate(
        status=BatchStatus.COMPLETED, regen_count=0, regenerable_items=1, max_regenerations=3
    )
    assert compute_can_regenerate(
        status=BatchStatus.PARTIAL, regen_count=2, regenerable_items=1, max_regenerations=3
    )
    assert compute_can_regenerate(
        status=BatchStatus.FAILED, regen_count=0, regenerable_items=1, max_regenerations=3
    )
    assert compute_can_regenerate(
        status=BatchStatus.CANCELED, regen_count=0, regenerable_items=1, max_regenerations=3
    )

    # Zero regenerable items or hitting regen cap disables Regenerate.
    assert not compute_can_regenerate(
        status=BatchStatus.COMPLETED, regen_count=0, regenerable_items=0, max_regenerations=3
    )
    assert not compute_can_regenerate(
        status=BatchStatus.COMPLETED, regen_count=3, regenerable_items=1, max_regenerations=3
    )
    assert not compute_can_regenerate(
        status=BatchStatus.COMPLETED, regen_count=4, regenerable_items=1, max_regenerations=3
    )


async def test_text_concept_batch_eligibility_across_create_and_regenerate_limit(
    test_app: FastAPI,
) -> None:
    install_fake_adapter(test_app, FakeProviderAdapter())
    queue = test_app.state.container.queue
    assert isinstance(queue, InProcessTaskQueue)

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        headers = await register_contributor(
            client, email="text_regen@test.example", username="text_regen"
        )
        model_id = await _pick_lite_model_id(test_app)

        create_res = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={
                "input_mode": "text",
                "model_row_id": model_id,
                "text_input": SAMPLE_TEXT_CONCEPT,
            },
        )
        assert create_res.status_code == 201, create_res.text
        created = create_res.json()
        batch_id = created["id"]
        assert created["status"] == "pending"
        assert created["can_regenerate"] is False
        assert created["regenerable_items"] == 1
        assert created["max_regenerations"] == 3

        await queue.drain()

        detail_res = await client.get(f"/api/v1/batches/{batch_id}", headers=headers)
        assert detail_res.status_code == 200
        detail = detail_res.json()
        assert detail["status"] == "completed"
        assert detail["regen_count"] == 0
        assert detail["can_regenerate"] is True
        assert detail["regenerable_items"] == 1
        assert detail["max_regenerations"] == 3

        for expected_regen in (1, 2, 3):
            regen_res = await client.post(
                f"/api/v1/batches/{batch_id}/regenerate",
                headers=headers,
                json={"model_row_id": model_id},
            )
            assert regen_res.status_code == 200, regen_res.text
            regen_body = regen_res.json()
            assert regen_body["status"] == "pending"
            assert regen_body["regen_count"] == expected_regen
            assert regen_body["can_regenerate"] is False
            assert regen_body["regenerable_items"] == 1
            assert regen_body["max_regenerations"] == 3

            await queue.drain()

            after_res = await client.get(f"/api/v1/batches/{batch_id}", headers=headers)
            assert after_res.status_code == 200
            after = after_res.json()
            assert after["status"] == "completed"
            assert after["regen_count"] == expected_regen
            assert after["regenerable_items"] == 1
            assert after["can_regenerate"] is (expected_regen < 3)

        fourth = await client.post(
            f"/api/v1/batches/{batch_id}/regenerate",
            headers=headers,
            json={"model_row_id": model_id},
        )
        assert fourth.status_code == 409


async def test_completed_media_batch_is_not_regenerable_after_preview_purge(
    test_app: FastAPI,
) -> None:
    install_fake_adapter(test_app, FakeProviderAdapter())
    queue = test_app.state.container.queue
    assert isinstance(queue, InProcessTaskQueue)

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        headers = await register_contributor(
            client, email="media_purged@test.example", username="media_purged"
        )
        model_id = await _pick_lite_model_id(test_app)
        asset = await _upload_preview(client, headers, "sunset.png")

        create_res = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={
                "input_mode": "media",
                "model_row_id": model_id,
                "asset_ids": [asset["id"]],
            },
        )
        assert create_res.status_code == 201, create_res.text
        batch_id = create_res.json()["id"]
        assert create_res.json()["can_regenerate"] is False
        assert create_res.json()["regenerable_items"] == 1

        await queue.drain()

        detail_res = await client.get(f"/api/v1/batches/{batch_id}", headers=headers)
        assert detail_res.status_code == 200
        detail = detail_res.json()
        assert detail["status"] == "completed"
        assert detail["can_regenerate"] is False
        assert detail["regenerable_items"] == 0
        assert detail["max_regenerations"] == 3

        regen_res = await client.post(
            f"/api/v1/batches/{batch_id}/regenerate",
            headers=headers,
            json={"model_row_id": model_id},
        )
        assert regen_res.status_code == 409


async def test_partial_failure_and_canceled_media_batches_report_live_preview_eligibility(
    test_app: FastAPI,
) -> None:
    adapter = ScriptedProviderAdapter({"fail.png"})
    install_fake_adapter(test_app, adapter)
    queue = test_app.state.container.queue
    assert isinstance(queue, InProcessTaskQueue)

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        headers = await register_contributor(
            client, email="partial_media@test.example", username="partial_media"
        )
        model_id = await _pick_lite_model_id(test_app)
        a1 = await _upload_preview(client, headers, "ok.png")
        a2 = await _upload_preview(client, headers, "fail.png")

        res = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={"input_mode": "media", "model_row_id": model_id, "asset_ids": [a1["id"], a2["id"]]},
        )
        assert res.status_code == 201, res.text
        partial_id = res.json()["id"]
        await queue.drain()

        partial_detail = (await client.get(f"/api/v1/batches/{partial_id}", headers=headers)).json()
        assert partial_detail["status"] == "partial_failure"
        assert partial_detail["completed_items"] == 1
        assert partial_detail["failed_items"] == 1
        assert partial_detail["can_regenerate"] is True
        assert partial_detail["regenerable_items"] == 1
        assert partial_detail["max_regenerations"] == 3

        # Retry-failed response reports pending + accurate regenerable_items.
        adapter.fail_names.clear()
        retry_res = await client.post(
            f"/api/v1/batches/{partial_id}/retry-failed",
            headers=headers,
            json={"model_row_id": model_id},
        )
        assert retry_res.status_code == 200, retry_res.text
        retry_body = retry_res.json()
        assert retry_body["status"] == "pending"
        assert retry_body["can_regenerate"] is False
        assert retry_body["regenerable_items"] == 1
        assert retry_body["max_regenerations"] == 3
        await queue.drain()

        # Canceled batch with live unexpired preview reports can_regenerate=True once settled.
        blocking = FakeProviderAdapter()
        blocking.entered = asyncio.Event()
        blocking.release = asyncio.Event()
        install_fake_adapter(test_app, blocking)

        cancel_assets = [await _upload_preview(client, headers, f"cancel_{i}.png") for i in range(5)]
        cancel_create = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={
                "input_mode": "media",
                "model_row_id": model_id,
                "asset_ids": [a["id"] for a in cancel_assets],
            },
        )
        assert cancel_create.status_code == 201, cancel_create.text
        canceled_id = cancel_create.json()["id"]
        await blocking.entered.wait()

        cancel_res = await client.post(f"/api/v1/batches/{canceled_id}/cancel", headers=headers)
        assert cancel_res.status_code == 200, cancel_res.text
        # While in-flight items are still processing, batch is still running -> can_regenerate is False.
        assert cancel_res.json()["can_regenerate"] is False
        assert cancel_res.json()["regenerable_items"] == 5

        blocking.release.set()
        await queue.drain()

        settled_cancel = (await client.get(f"/api/v1/batches/{canceled_id}", headers=headers)).json()
        assert settled_cancel["status"] == "canceled"
        assert settled_cancel["canceled_items"] >= 1
        assert settled_cancel["can_regenerate"] is True
        assert settled_cancel["regenerable_items"] == settled_cancel["canceled_items"]
        assert settled_cancel["max_regenerations"] == 3


async def test_list_batches_computes_eligibility_in_bulk_without_n_plus_one(
    test_app: FastAPI,
) -> None:
    adapter = ScriptedProviderAdapter({"p_fail.png"})
    install_fake_adapter(test_app, adapter)
    queue = test_app.state.container.queue
    assert isinstance(queue, InProcessTaskQueue)

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        headers = await register_contributor(
            client, email="list_bulk@test.example", username="list_bulk"
        )
        model_id = await _pick_lite_model_id(test_app)

        # 1. Completed media batch (purged -> 0 regenerable)
        a_done = await _upload_preview(client, headers, "done.png")
        b_done = (
            await client.post(
                "/api/v1/batches",
                headers=headers,
                json={"input_mode": "media", "model_row_id": model_id, "asset_ids": [a_done["id"]]},
            )
        ).json()["id"]
        await queue.drain()

        # 2. Partial failure media batch (1 purged, 1 failed unexpired -> 1 regenerable)
        a_ok = await _upload_preview(client, headers, "p_ok.png")
        a_fail = await _upload_preview(client, headers, "p_fail.png")
        b_partial = (
            await client.post(
                "/api/v1/batches",
                headers=headers,
                json={"input_mode": "media", "model_row_id": model_id, "asset_ids": [a_ok["id"], a_fail["id"]]},
            )
        ).json()["id"]
        await queue.drain()

        # 3-5. Three completed text batches (1 regenerable each)
        text_ids: list[str] = []
        for idx in range(3):
            tid = (
                await client.post(
                    "/api/v1/batches",
                    headers=headers,
                    json={
                        "input_mode": "text",
                        "model_row_id": model_id,
                        "text_input": f"{SAMPLE_TEXT_CONCEPT} variant {idx}",
                    },
                )
            ).json()["id"]
            text_ids.append(tid)
            await queue.drain()

        # Count SQL SELECT queries executed during GET /api/v1/batches for 5 batches.
        sql_statements: list[str] = []
        sync_engine = test_app.state.container.engine.sync_engine

        def _count_sql(
            _conn: Any, _cursor: Any, statement: str, _params: Any, _context: Any, _executemany: bool
        ) -> None:
            sql_statements.append(statement)

        event.listen(sync_engine, "before_cursor_execute", _count_sql)
        try:
            list_res = await client.get("/api/v1/batches", headers=headers)
        finally:
            event.remove(sync_engine, "before_cursor_execute", _count_sql)

        assert list_res.status_code == 200, list_res.text
        by_id = {b["id"]: b for b in list_res.json()}
        assert len(by_id) == 5

        assert by_id[b_done]["can_regenerate"] is False
        assert by_id[b_done]["regenerable_items"] == 0
        assert by_id[b_done]["max_regenerations"] == 3

        assert by_id[b_partial]["can_regenerate"] is True
        assert by_id[b_partial]["regenerable_items"] == 1
        assert by_id[b_partial]["max_regenerations"] == 3

        for tid in text_ids:
            assert by_id[tid]["can_regenerate"] is True
            assert by_id[tid]["regenerable_items"] == 1
            assert by_id[tid]["max_regenerations"] == 3

        # Auth lookup + list_batches + single bulk count_regenerable_items_by_batch (well below N+1).
        item_queries = [s for s in sql_statements if "generation_items" in s.lower()]
        assert len(item_queries) == 1, f"Expected 1 bulk query on generation_items, got {len(item_queries)}"


async def test_regenerate_rejects_expired_uploaded_preview_before_expiry_sweep(
    test_app: FastAPI,
) -> None:
    adapter = ScriptedProviderAdapter({"expired_fail.png"})
    install_fake_adapter(test_app, adapter)
    queue = test_app.state.container.queue
    assert isinstance(queue, InProcessTaskQueue)

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        headers = await register_contributor(
            client, email="expired_preview@test.example", username="expired_preview"
        )
        model_id = await _pick_lite_model_id(test_app)
        asset = await _upload_preview(client, headers, "expired_fail.png")

        res = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={"input_mode": "media", "model_row_id": model_id, "asset_ids": [asset["id"]]},
        )
        assert res.status_code == 201, res.text
        batch_id = res.json()["id"]
        await queue.drain()

        # Simulate preview TTL elapsing before the periodic Expiry sweep marks status=expired.
        async with test_app.state.container.session_factory() as session:
            db_asset = await generation_repo.get_asset(session, uuid.UUID(asset["id"]))
            assert db_asset is not None
            assert db_asset.status == PreviewStatus.UPLOADED
            db_asset.expires_at = utcnow() - timedelta(seconds=1)
            await session.commit()

        detail = (await client.get(f"/api/v1/batches/{batch_id}", headers=headers)).json()
        assert detail["can_regenerate"] is False
        assert detail["regenerable_items"] == 0

        listed = (await client.get("/api/v1/batches", headers=headers)).json()
        listed_row = next(b for b in listed if b["id"] == batch_id)
        assert listed_row["can_regenerate"] is False
        assert listed_row["regenerable_items"] == 0

        credits_before = await credit_balance(client, headers)
        regen_res = await client.post(
            f"/api/v1/batches/{batch_id}/regenerate",
            headers=headers,
            json={"model_row_id": model_id},
        )
        assert regen_res.status_code == 409

        retry_res = await client.post(
            f"/api/v1/batches/{batch_id}/retry-failed",
            headers=headers,
            json={"model_row_id": model_id},
        )
        assert retry_res.status_code == 409

        assert await credit_balance(client, headers) == credits_before
        after = (await client.get(f"/api/v1/batches/{batch_id}", headers=headers)).json()
        assert after["regen_count"] == 0


async def test_partial_media_regenerate_reruns_only_unexpired_eligible_items(
    test_app: FastAPI,
) -> None:
    adapter = ScriptedProviderAdapter({"expired_fail.png", "live_fail.png"})
    install_fake_adapter(test_app, adapter)
    queue = test_app.state.container.queue
    assert isinstance(queue, InProcessTaskQueue)

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        headers = await register_contributor(
            client, email="partial_regen@test.example", username="partial_regen"
        )
        model_id = await _pick_lite_model_id(test_app)
        a_done = await _upload_preview(client, headers, "keep_done.png")
        a_exp = await _upload_preview(client, headers, "expired_fail.png")
        a_live = await _upload_preview(client, headers, "live_fail.png")

        res = await client.post(
            "/api/v1/batches",
            headers=headers,
            json={
                "input_mode": "media",
                "model_row_id": model_id,
                "asset_ids": [a_done["id"], a_exp["id"], a_live["id"]],
            },
        )
        assert res.status_code == 201, res.text
        batch_id = res.json()["id"]
        await queue.drain()

        async with test_app.state.container.session_factory() as session:
            exp_asset = await generation_repo.get_asset(session, uuid.UUID(a_exp["id"]))
            assert exp_asset is not None
            assert exp_asset.status == PreviewStatus.UPLOADED
            exp_asset.expires_at = utcnow() - timedelta(seconds=5)
            await session.commit()

        before = (await client.get(f"/api/v1/batches/{batch_id}", headers=headers)).json()
        assert before["status"] == "partial_failure"
        assert before["can_regenerate"] is True
        assert before["regenerable_items"] == 1
        assert before["total_items"] == 3

        adapter.fail_names.clear()
        adapter.calls = 0

        regen_res = await client.post(
            f"/api/v1/batches/{batch_id}/regenerate",
            headers=headers,
            json={"model_row_id": model_id},
        )
        assert regen_res.status_code == 200, regen_res.text
        regen_body = regen_res.json()
        assert regen_body["status"] == "pending"
        assert regen_body["regen_count"] == 1
        assert regen_body["can_regenerate"] is False
        assert regen_body["regenerable_items"] == 1

        await queue.drain()

        assert adapter.calls == 1
        after = (await client.get(f"/api/v1/batches/{batch_id}", headers=headers)).json()
        items_by_name = {i["original_filename"]: i for i in after["items"]}
        assert items_by_name["keep_done.png"]["status"] == "completed"
        assert items_by_name["keep_done.png"]["title"] != ""
        assert items_by_name["expired_fail.png"]["status"] == "failed"
        assert items_by_name["live_fail.png"]["status"] == "completed"
        assert after["can_regenerate"] is False
        assert after["regenerable_items"] == 0


async def test_workspace_renders_regenerate_ux_and_history_omits_it(test_app: FastAPI) -> None:
    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        reg = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "ssr_regen@test.example",
                "username": "ssr_regen",
                "password": "StrongPassword123!",
            },
        )
        assert reg.status_code == 201, reg.text

        workspace_res = await client.get("/")
        assert workspace_res.status_code == 200
        workspace_html = workspace_res.text
        assert "canRegenerate()" in workspace_html
        assert "openRegenerateModal()" in workspace_html
        assert 'x-ref="regenerateDialog"' in workspace_html
        assert 'aria-labelledby="regenerate-modal-title"' in workspace_html
        assert "isPartialRegenerate()" in workspace_html
        assert "showPurgedMediaNote()" in workspace_html

        history_res = await client.get("/history")
        assert history_res.status_code == 200
        history_html = history_res.text
        assert "regenerateDialog" not in history_html
        assert "openRegenerateModal" not in history_html
