"""What the API Connections page is told when it loads."""

import json
import re
from pathlib import Path

import httpx
import pytest

from app.main import create_app
from tests.conftest import build_test_settings, database_url_for, register_contributor, reset_schema


@pytest.mark.parametrize("allow_private", [False, True])
async def test_the_page_says_whether_addresses_on_this_computer_are_accepted(
    tmp_path: Path, allow_private: bool
) -> None:
    settings = build_test_settings().model_copy(
        update={
            "database_url": database_url_for(tmp_path / "connections.db"),
            "allow_private_byok_urls": allow_private,
        }
    )
    await reset_schema(settings)
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client,
    ):
        await register_contributor(client, email="owner@test.example", username="owner")
        login = await client.post("/api/v1/auth/login", json={"identifier": "owner", "password": "StrongPassword123!"})
        assert login.status_code == 200, login.text
        page = await client.get("/connections")

    boot = re.search(r'<script id="providers-boot-data" type="application/json">(.*?)</script>', page.text, re.S)
    assert boot is not None
    assert json.loads(boot.group(1))["allow_private_urls"] is allow_private
