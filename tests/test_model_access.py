"""May this Contributor use this Model? One answer for the list, Submit, Retry, and Regenerate (#27)."""

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI

from app.db.base import utcnow
from app.domain.catalog_scope import PLATFORM_SCOPE
from app.models import ProviderApiKey
from app.models.enums import ModelTier, ProviderProtocol
from app.repositories import credit_repo, user_repo
from app.schemas.provider import ApiKeyIn, ModelIn, ModelUpdate, ProviderIn
from app.services.catalog_service import ScopedCatalog
from app.worker.queue import InProcessTaskQueue
from tests.conftest import (
    PUBLIC_BYOK_BASE_URL,
    SAMPLE_TEXT_CONCEPT,
    FakeProviderAdapter,
    install_fake_adapter,
    register_contributor,
)

EMAIL = "access@test.example"
NOT_AVAILABLE = "Selected model is not available."
NO_ACTIVE_KEY = "This connection has no active API key. Add one in API Connections."
TEXT_ONLY = "This model is text-only and cannot read images. Choose a vision-capable model."
PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture
async def client(test_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        yield http


@pytest.fixture
async def headers(client: httpx.AsyncClient) -> dict[str, str]:
    return await register_contributor(client, email=EMAIL, username="access_contrib")


async def _add_platform_model(app: FastAPI) -> tuple[uuid.UUID, uuid.UUID]:
    """A Flash Model on its own keyless Provider, next to the seeded Gemini Flash that has a key.

    Returns (provider id, model id).
    """
    async with app.state.container.session_factory() as session:
        catalog = ScopedCatalog(session, PLATFORM_SCOPE, app.state.container.settings)
        provider = await catalog.create_provider(
            ProviderIn(slug="gemini", name="Keyless", protocol=ProviderProtocol.GEMINI_NATIVE)
        )
        model = await catalog.create_model(
            ModelIn(provider_id=provider.id, model_id="keyless-flash", label="Keyless Flash", tier=ModelTier.FLASH)
        )
        await session.commit()
        return provider.id, model.id


async def _add_byok_model(client: httpx.AsyncClient, headers: dict[str, str]) -> tuple[str, str]:
    """A BYOK Connection with one Flash Model and no API key. Returns (provider id, model id)."""
    provider = await client.post(
        "/api/v1/byok/providers",
        headers=headers,
        json={
            "slug": "openai",
            "name": "My Gateway",
            "protocol": "openai_compatible",
            "base_url": PUBLIC_BYOK_BASE_URL,
        },
    )
    assert provider.status_code == 201, provider.text
    model = await client.post(
        "/api/v1/byok/models",
        headers=headers,
        json={"provider_id": provider.json()["id"], "model_id": "gpt-4o-mini", "label": "Mine", "tier": "flash"},
    )
    assert model.status_code == 201, model.text
    return provider.json()["id"], model.json()["id"]


async def _add_byok_key(client: httpx.AsyncClient, headers: dict[str, str], provider_id: str) -> str:
    res = await client.post(
        f"/api/v1/byok/providers/{provider_id}/keys", headers=headers, json={"raw_key": "byok-secret-test-key-123456"}
    )
    assert res.status_code == 201, res.text
    return str(res.json()["id"])


async def _set_key(app: FastAPI, key_id: str, **values: object) -> None:
    """Deactivating and cooling down a key have no public write path."""
    async with app.state.container.session_factory() as session:
        key = await session.get(ProviderApiKey, uuid.UUID(key_id))
        assert key is not None
        for field, value in values.items():
            setattr(key, field, value)
        await session.commit()


async def _submit(client: httpx.AsyncClient, headers: dict[str, str], model_row_id: object) -> httpx.Response:
    return await client.post(
        "/api/v1/batches",
        headers=headers,
        json={"input_mode": "text", "model_row_id": str(model_row_id), "text_input": SAMPLE_TEXT_CONCEPT},
    )


async def _money_and_batches(app: FastAPI, client: httpx.AsyncClient, headers: dict[str, str]) -> tuple[int, int, int]:
    """Credit balance, Credit Ledger rows, and Batches."""
    async with app.state.container.session_factory() as session:
        user = await user_repo.get_user_by_email(session, EMAIL)
        assert user is not None
        ledger = await credit_repo.list_transactions(session, user.id)
        balance = user.credit_balance
    batches = await client.get("/api/v1/batches", headers=headers)
    assert batches.status_code == 200, batches.text
    return balance, len(ledger), len(batches.json())


async def test_submit_rejects_keyless_platform_model_before_any_reservation(
    test_app: FastAPI, client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    _, model_id = await _add_platform_model(test_app)
    before = await _money_and_batches(test_app, client, headers)

    res = await _submit(client, headers, model_id)

    assert res.status_code == 404, res.text
    assert res.json()["error"]["message"] == NOT_AVAILABLE
    assert await _money_and_batches(test_app, client, headers) == before


@pytest.mark.parametrize("keys", ["none", "only inactive"])
async def test_submit_rejects_own_byok_model_without_active_key(
    test_app: FastAPI, client: httpx.AsyncClient, headers: dict[str, str], keys: str
) -> None:
    provider_id, model_id = await _add_byok_model(client, headers)
    if keys == "only inactive":
        await _set_key(test_app, await _add_byok_key(client, headers, provider_id), is_active=False)
    before = await _money_and_batches(test_app, client, headers)

    res = await _submit(client, headers, model_id)

    assert res.status_code == 409, res.text
    assert res.json()["error"]["message"] == NO_ACTIVE_KEY
    assert await _money_and_batches(test_app, client, headers) == before


@pytest.mark.parametrize("state", ["with key", "without key", "inactive"])
async def test_another_contributors_byok_model_answers_like_an_unknown_id(
    test_app: FastAPI, client: httpx.AsyncClient, headers: dict[str, str], state: str
) -> None:
    owner = await register_contributor(client, email="owner@test.example", username="model_owner")
    provider_id, model_id = await _add_byok_model(client, owner)
    if state != "without key":
        await _add_byok_key(client, owner, provider_id)
    if state == "inactive":
        deactivated = await client.patch(f"/api/v1/byok/models/{model_id}", headers=owner, json={"is_active": False})
        assert deactivated.status_code == 200, deactivated.text
    before = await _money_and_batches(test_app, client, headers)

    theirs = await _submit(client, headers, model_id)
    unknown = await _submit(client, headers, uuid.uuid4())

    assert theirs.status_code == unknown.status_code == 404
    assert theirs.json() == unknown.json()
    assert theirs.json()["error"]["message"] == NOT_AVAILABLE
    assert await _money_and_batches(test_app, client, headers) == before


async def test_retry_and_regenerate_reject_a_model_whose_key_is_gone(
    test_app: FastAPI, client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    adapter = FakeProviderAdapter(fail=True)
    install_fake_adapter(test_app, adapter)
    queue = test_app.state.container.queue
    assert isinstance(queue, InProcessTaskQueue)
    provider_id, model_id = await _add_platform_model(test_app)
    async with test_app.state.container.session_factory() as session:
        catalog = ScopedCatalog(session, PLATFORM_SCOPE, test_app.state.container.settings)
        key = await catalog.add_key(provider_id, ApiKeyIn(raw_key="second-platform-key-123456"))
        await session.commit()

    submitted = await _submit(client, headers, model_id)
    assert submitted.status_code == 201, submitted.text
    batch_url = f"/api/v1/batches/{submitted.json()['id']}"
    await queue.drain()
    async with test_app.state.container.session_factory() as session:
        catalog = ScopedCatalog(session, PLATFORM_SCOPE, test_app.state.container.settings)
        await catalog.delete_key(provider_id, key.id)
        await session.commit()
    batch_before = (await client.get(batch_url, headers=headers)).json()
    assert batch_before["status"] == "failed"
    money_before = await _money_and_batches(test_app, client, headers)

    for command in ("retry-failed", "regenerate"):
        res = await client.post(f"{batch_url}/{command}", headers=headers, json={})
        assert res.status_code == 404, res.text
        assert res.json()["error"]["message"] == NOT_AVAILABLE
        assert (await client.get(batch_url, headers=headers)).json() == batch_before
        assert await _money_and_batches(test_app, client, headers) == money_before

    adapter.fail = False
    models = (await client.get("/api/v1/config/public", headers=headers)).json()["models"]
    assert str(model_id) not in {m["id"] for m in models}
    other = next(m for m in models if m["platform"] and m["tier"] == "flash" and m["id"] != str(model_id))
    retried = await client.post(f"{batch_url}/retry-failed", headers=headers, json={"model_row_id": other["id"]})
    assert retried.status_code == 200, retried.text
    await queue.drain()
    assert (await client.get(batch_url, headers=headers)).json()["status"] == "completed"


async def test_model_with_every_key_cooling_down_is_still_listed_and_accepted(
    test_app: FastAPI, client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    provider_id, model_id = await _add_byok_model(client, headers)
    key_id = await _add_byok_key(client, headers, provider_id)
    await _set_key(test_app, key_id, cooldown_until=utcnow() + timedelta(hours=1))

    models = (await client.get("/api/v1/config/public", headers=headers)).json()["models"]
    listed = next(m for m in models if m["id"] == model_id)
    res = await _submit(client, headers, model_id)

    assert listed["cooling_down"] is True
    assert res.status_code == 201, res.text


async def _add_text_only_model(app: FastAPI) -> uuid.UUID:
    """A text-only Flash Model on the seeded Provider, so the seeded Gemini Flash could stand in for it."""
    async with app.state.container.session_factory() as session:
        catalog = ScopedCatalog(session, PLATFORM_SCOPE, app.state.container.settings)
        seeded = next(m for m in await catalog.list_models() if m.tier == ModelTier.FLASH and m.supports_vision)
        model = await catalog.create_model(
            ModelIn(
                provider_id=seeded.provider_id,
                model_id="text-only-flash",
                label="Text Only Flash",
                tier=ModelTier.FLASH,
                supports_vision=False,
            )
        )
        await session.commit()
        return model.id


async def _vision_flash_model_id(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    models = (await client.get("/api/v1/config/public", headers=headers)).json()["models"]
    return str(next(m["id"] for m in models if m["platform"] and m["tier"] == "flash" and m["supports_vision"]))


async def _submit_media(client: httpx.AsyncClient, headers: dict[str, str], model_row_id: object) -> httpx.Response:
    asset = await client.post("/api/v1/assets", headers={**headers, "X-Original-Filename": "mug.png"}, content=PNG)
    assert asset.status_code == 201, asset.text
    return await client.post(
        "/api/v1/batches",
        headers=headers,
        json={"input_mode": "media", "model_row_id": str(model_row_id), "asset_ids": [asset.json()["id"]]},
    )


async def test_media_submit_rejects_a_text_only_model_before_any_reservation(
    test_app: FastAPI, client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    model_id = await _add_text_only_model(test_app)
    before = await _money_and_batches(test_app, client, headers)

    res = await _submit_media(client, headers, model_id)

    assert res.status_code == 422, res.text
    assert res.json()["error"]["message"] == TEXT_ONLY
    assert await _money_and_batches(test_app, client, headers) == before


async def test_text_concept_submit_accepts_a_text_only_model(
    test_app: FastAPI, client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    res = await _submit(client, headers, await _add_text_only_model(test_app))

    assert res.status_code == 201, res.text


@pytest.mark.parametrize("command", ["retry-failed", "regenerate"])
async def test_media_retry_and_regenerate_reject_a_text_only_model(
    test_app: FastAPI, client: httpx.AsyncClient, headers: dict[str, str], command: str
) -> None:
    install_fake_adapter(test_app, FakeProviderAdapter(fail=True))
    queue = test_app.state.container.queue
    assert isinstance(queue, InProcessTaskQueue)
    text_only_id = await _add_text_only_model(test_app)
    own_id = await _vision_flash_model_id(client, headers)
    submitted = await _submit_media(client, headers, own_id)
    assert submitted.status_code == 201, submitted.text
    batch_url = f"/api/v1/batches/{submitted.json()['id']}"
    await queue.drain()
    batch_before = (await client.get(batch_url, headers=headers)).json()
    assert batch_before["status"] == "failed"
    money_before = await _money_and_batches(test_app, client, headers)

    async def rejected(body: dict[str, str]) -> None:
        res = await client.post(f"{batch_url}/{command}", headers=headers, json=body)
        assert res.status_code == 422, res.text
        assert res.json()["error"]["message"] == TEXT_ONLY
        assert (await client.get(batch_url, headers=headers)).json() == batch_before
        assert await _money_and_batches(test_app, client, headers) == money_before

    await rejected({"model_row_id": str(text_only_id)})

    async with test_app.state.container.session_factory() as session:
        catalog = ScopedCatalog(session, PLATFORM_SCOPE, test_app.state.container.settings)
        await catalog.update_model(uuid.UUID(own_id), ModelUpdate(supports_vision=False))
        await session.commit()
    await rejected({})


async def test_media_submit_on_another_contributors_text_only_model_answers_not_found(
    test_app: FastAPI, client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    owner = await register_contributor(client, email="owner@test.example", username="model_owner")
    provider_id, model_id = await _add_byok_model(client, owner)
    await _add_byok_key(client, owner, provider_id)
    flagged = await client.patch(f"/api/v1/byok/models/{model_id}", headers=owner, json={"supports_vision": False})
    assert flagged.status_code == 200, flagged.text

    res = await _submit_media(client, headers, model_id)

    assert res.status_code == 404, res.text
    assert res.json()["error"]["message"] == NOT_AVAILABLE
