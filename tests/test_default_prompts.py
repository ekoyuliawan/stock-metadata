"""The private prompts file: seeding, "Reset prompts", and what happens without it or with a broken one."""

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.core.config import Settings
from app.core.constants import BUILTIN_BASE_PROMPT, BUILTIN_PROMPT_MODULES
from app.core.default_prompts import load_default_prompts
from app.core.exceptions import ConflictError
from app.db.seed import seed_database
from app.main import create_app
from app.models import AppSettings, PromptModule
from app.services import admin_service
from tests.conftest import build_test_settings

PRIVATE_BASE = "Private base prompt used only by this test."
PRIVATE_MODULES = [
    {"slug": "people", "title": "Private people", "trigger_condition": "Private trigger", "content": "Private rule"},
    {"slug": "extra", "title": "Extra", "trigger_condition": "", "content": "Extra rule"},
]


def _with_file(tmp_path: Path, settings: Settings) -> Settings:
    path = tmp_path / "prompts.json"
    path.write_text(json.dumps({"base_prompt": PRIVATE_BASE, "modules": PRIVATE_MODULES}), encoding="utf-8")
    return settings.model_copy(update={"prompts_file": str(path)})


async def _stored(app: FastAPI) -> tuple[str, dict[str, str]]:
    async with app.state.container.session_factory() as session:
        cfg = await session.get(AppSettings, 1)
        assert cfg is not None
        return cfg.base_prompt, {m.slug: m.content for m in await session.scalars(select(PromptModule))}


async def _seed(app: FastAPI, settings: Settings) -> None:
    async with app.state.container.session_factory() as session:
        await seed_database(session, settings)


async def test_without_a_file_a_new_database_gets_the_builtin_prompts(test_app: FastAPI) -> None:
    base, modules = await _stored(test_app)
    assert base == BUILTIN_BASE_PROMPT
    assert modules == {m["slug"]: m["content"] for m in BUILTIN_PROMPT_MODULES}


async def test_a_file_added_later_replaces_only_untouched_builtin_prompts(test_app: FastAPI, tmp_path: Path) -> None:
    await _seed(test_app, _with_file(tmp_path, test_app.state.container.settings))
    base, modules = await _stored(test_app)
    assert base == PRIVATE_BASE
    assert modules["people"] == "Private rule"
    assert modules["extra"] == "Extra rule"


@pytest.mark.parametrize("with_file", [True, False])
async def test_seeding_keeps_prompts_an_admin_changed(test_app: FastAPI, tmp_path: Path, with_file: bool) -> None:
    container = test_app.state.container
    async with container.session_factory() as session:
        cfg = await session.get(AppSettings, 1)
        people = await session.scalar(select(PromptModule).where(PromptModule.slug == "people"))
        assert cfg is not None and people is not None
        cfg.base_prompt = "An Admin's own base prompt."
        people.content = "An Admin's own rule"
        await session.commit()

    await _seed(test_app, _with_file(tmp_path, container.settings) if with_file else container.settings)

    base, modules = await _stored(test_app)
    assert base == "An Admin's own base prompt."
    assert modules["people"] == "An Admin's own rule"


async def test_reset_without_the_file_changes_nothing(test_app: FastAPI) -> None:
    container = test_app.state.container
    async with container.session_factory() as session:
        cfg = await session.get(AppSettings, 1)
        assert cfg is not None
        cfg.base_prompt = "The only copy of the real prompt."
        await session.commit()
    async with container.session_factory() as session:
        with pytest.raises(ConflictError, match="Nothing was changed"):
            await admin_service.reset_prompts_to_default(session, container.settings)
        await session.commit()
    assert (await _stored(test_app))[0] == "The only copy of the real prompt."


async def test_reset_restores_the_private_prompts(test_app: FastAPI, tmp_path: Path) -> None:
    container = test_app.state.container
    async with container.session_factory() as session:
        await admin_service.reset_prompts_to_default(session, _with_file(tmp_path, container.settings))
        await session.commit()
    base, modules = await _stored(test_app)
    assert base == PRIVATE_BASE
    assert modules["people"] == "Private rule"


@pytest.mark.parametrize(
    "text",
    [
        "{not json SECRET",
        '{"base_prompt": "SECRET"}',
        '{"base_prompt": "SECRET long enough text", "SECRET key": []}',
        json.dumps({"base_prompt": PRIVATE_BASE, "modules": [{"slug": "SECRET", "title": "T", "content": "C"}] * 2}),
    ],
)
def test_a_broken_file_stops_the_start_without_showing_its_text(tmp_path: Path, text: str) -> None:
    path = tmp_path / "prompts.json"
    path.write_text(text, encoding="utf-8")
    settings = build_test_settings().model_copy(update={"prompts_file": str(path)})
    with pytest.raises(RuntimeError, match="is not valid") as caught:
        create_app(settings)
    assert "SECRET" not in str(caught.value)


def test_a_file_saved_by_notepad_with_a_bom_is_read(tmp_path: Path) -> None:
    settings = _with_file(tmp_path, build_test_settings())
    path = Path(settings.prompts_file)
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    prompts = load_default_prompts(settings)
    assert prompts.private
    assert prompts.base_prompt == PRIVATE_BASE
