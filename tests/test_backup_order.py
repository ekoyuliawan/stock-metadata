"""The backup order on Providers & Models is the order the server uses."""

import asyncio
import json
import shutil
from pathlib import Path

import demo_data
import pytest

from app.db.base import Base
from app.db.session import create_engine, create_session_factory
from app.domain.catalog_scope import PLATFORM_SCOPE
from app.domain.model_dispatcher import select_auto_fallbacks
from app.repositories import provider_repo
from app.services.catalog_service import ScopedCatalog
from tests.conftest import build_test_settings

ROOT = Path(__file__).resolve().parents[1]

# The page's own numbering, run on the data the page boots with.
NUMBERED = """
const fs = require('node:fs');
const vm = require('node:vm');
const window = { Metadata: {} };
vm.runInNewContext(fs.readFileSync('app/static/js/pages/admin-providers.js', 'utf8'), { window });
const { providers, models } = JSON.parse(fs.readFileSync(0, 'utf8'));
const columns = window.Metadata.backupColumns(providers, models);
process.stdout.write(JSON.stringify(Object.fromEntries(
  columns.map((c) => [c.tier, c.ranked.filter((r) => r.rank !== null).map((r) => r.model.id)]),
)));
"""


async def test_the_page_numbers_models_in_the_order_the_server_tries_them() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is not installed")
    settings = build_test_settings().model_copy(update={"bootstrap_admin_password": "demo-password-1234"})
    engine = create_engine(settings)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        async with create_session_factory(engine)() as session:
            await demo_data.load(session, settings, worst=False)
            # One Model that only runs when chosen, and one switched off, so both rules are compared.
            rows = await provider_repo.list_models(session, PLATFORM_SCOPE)
            flash = [model for model, _ in rows if model.tier == "flash"]
            flash[0].allow_auto_fallback = False
            flash[1].is_active = False
            await session.commit()

            boot = (await ScopedCatalog(session, PLATFORM_SCOPE).boot_context())["boot_data"]
            shown = await asyncio.create_subprocess_exec(
                node, "-e", NUMBERED, cwd=ROOT, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
            )
            out, _ = await shown.communicate(json.dumps(boot).encode())
            assert shown.returncode == 0
            numbered: dict[str, list[str]] = json.loads(out)

            usable = await provider_repo.list_models(session, PLATFORM_SCOPE, active_only=True)
            keys = await provider_repo.list_keys(session, [provider.id for _, provider in usable])
    finally:
        await engine.dispose()

    # A Provider without an API key is tried and passed over at once, so it does not count as a backup.
    keyed = {provider_id for provider_id, rows_ in keys.items() if any(k.is_active for k in rows_)}
    assert numbered["flash"], "the demo data has Flash Models that take over"
    for tier, ids in numbered.items():
        if not ids:
            continue
        chosen = next(pair for pair in usable if str(pair[0].id) == ids[0])
        backups = select_auto_fallbacks(usable, chosen, needs_vision=False)
        assert ids[1:] == [str(model.id) for model, provider in backups if provider.id in keyed], tier
