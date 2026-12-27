"""The privacy policy and terms of service, and what they promise about deleting an account."""

import re
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, text

from app.core.constants import LEGAL_CONTACT_EMAIL, LEGAL_OPERATOR_NAME
from app.db.base import Base
from tests.conftest import SAMPLE_TEXT_CONCEPT, register_contributor

PAGES = ("/privacy", "/terms")
EMAIL = "reader@test.example"
PASSWORD = "StrongPassword123!"


@pytest.fixture
async def client(test_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://testserver"
    ) as http:
        yield http


async def _sign_in(client: httpx.AsyncClient) -> None:
    await register_contributor(client, email=EMAIL, username="reader", password=PASSWORD)
    res = await client.post("/api/v1/auth/login", json={"identifier": EMAIL, "password": PASSWORD})
    assert res.status_code == 200, res.text


def _assert_links_to_both(html: str) -> None:
    for page in PAGES:
        assert f'href="{page}"' in html


@pytest.mark.parametrize("page", PAGES)
async def test_a_visitor_and_a_contributor_can_read_the_page(client: httpx.AsyncClient, page: str) -> None:
    for signed_in in (False, True):
        if signed_in:
            await _sign_in(client)
        res = await client.get(page)
        assert res.status_code == 200, res.text
        assert LEGAL_OPERATOR_NAME in res.text
        assert LEGAL_CONTACT_EMAIL in res.text
        assert ('aria-label="Primary navigation"' in res.text) is signed_in


@pytest.mark.parametrize("page", PAGES)
async def test_the_list_at_the_top_names_every_section(client: httpx.AsyncClient, page: str) -> None:
    html = (await client.get(page)).text
    html = html[html.index("<article") : html.index("</article>")]
    headings = re.findall(r'<h2 id="([^"]+)">([^<]+)</h2>', html)
    assert headings and len(headings) == html.count("<h2")
    assert re.findall(r'<a href="#([^"]+)">([^<]+)</a>', html) == headings


async def test_register_login_and_workspace_link_to_both_pages(client: httpx.AsyncClient) -> None:
    register = await client.get("/register")
    assert "By creating an account you agree to the" in register.text
    _assert_links_to_both(register.text)
    _assert_links_to_both((await client.get("/login")).text)
    await _sign_in(client)
    _assert_links_to_both((await client.get("/")).text)


async def test_deleting_the_user_row_removes_the_account_data(
    client: httpx.AsyncClient, test_app: FastAPI
) -> None:
    """DEPLOY.md deletes an account this way, and the privacy policy promises the data goes with it."""
    headers = await register_contributor(client, email=EMAIL, username="reader", password=PASSWORD)
    await client.post("/api/v1/auth/login", json={"identifier": EMAIL, "password": PASSWORD})
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    models = (await client.get("/api/v1/config/public", headers=headers)).json()["models"]
    model_id = next(m["id"] for m in models if m["platform"] and m["tier"] == "flash")
    batch = await client.post(
        "/api/v1/batches",
        headers=headers,
        json={"input_mode": "text", "model_row_id": model_id, "text_input": SAMPLE_TEXT_CONCEPT},
    )
    assert batch.is_success, batch.text
    preset = await client.post(
        "/api/v1/context-presets", headers=headers, json={"name": "Mine", "content": "Autumn"}
    )
    assert preset.is_success, preset.text
    provider = await client.post(
        "/api/v1/byok/providers",
        headers=headers,
        json={"slug": "openai", "name": "Mine", "protocol": "openai_compatible", "base_url": "https://93.184.216.34/v1"},
    )
    assert provider.is_success, provider.text
    key = await client.post(
        f"/api/v1/byok/providers/{provider.json()['id']}/keys",
        headers=headers,
        json={"label": "Mine", "raw_key": "byok-secret-test-key-123456"},
    )
    assert key.is_success, key.text

    user_id = uuid.UUID(me["id"])
    keys = Base.metadata.tables["provider_api_keys"]
    mine = {
        table.name: select(func.count()).select_from(table).where(column == user_id)
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if any(fk.column.table.name == "users" for fk in column.foreign_keys)
    }
    own_keys = keys.c.provider_id == uuid.UUID(provider.json()["id"])
    mine[keys.name] = select(func.count()).select_from(keys).where(own_keys)
    sessions = test_app.state.container.session_factory
    async with sessions() as session:
        had = {name for name, query in mine.items() if await session.scalar(query)}
        assert had >= {
            "ai_providers",
            "context_presets",
            "credit_transactions",
            "generation_batches",
            "generation_items",
            "provider_api_keys",
            "user_sessions",
        }
        await session.execute(text("DELETE FROM users WHERE lower(email) = lower(:email)"), {"email": EMAIL})
        await session.commit()

    async with sessions() as session:
        for name, query in mine.items():
            assert await session.scalar(query) == 0, name
