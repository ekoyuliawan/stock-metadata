"""The server log says where an unexpected error happened, and never carries a secret."""

import asyncio
import io
import json
import logging
import logging.config
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
import structlog
from fastapi import FastAPI
from uvicorn.config import LOGGING_CONFIG

from app.core.logging import configure_logging, get_logger
from app.domain.batch_lifecycle import ClaimedItem, CompleteItem
from app.domain.catalog_scope import PLATFORM_SCOPE
from app.models import User
from app.models.enums import InputMode
from app.schemas.generation import BatchCreate
from app.services.catalog_service import ScopedCatalog
from app.services.rpm_pacer import SlotWaits
from app.worker.queue import InProcessTaskQueue
from tests.conftest import (
    SAMPLE_TEXT_CONCEPT,
    FakeProviderAdapter,
    install_fake_adapter,
    register_contributor,
)
from tests.test_batch_lifecycle import _create_contributor, _lifecycle_harness

LogLines = list[dict[str, Any]]


class _Log:
    """What the configured logger writes, one JSON object per line."""

    def __init__(self) -> None:
        self.buffer = io.StringIO()

    def capture(self) -> None:
        configure_logging("INFO")
        structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=self.buffer))

    @property
    def text(self) -> str:
        return self.buffer.getvalue()

    def events(self, name: str) -> LogLines:
        lines = [json.loads(line) for line in self.text.splitlines()]
        return [line for line in lines if line["event"] == name]


@pytest.fixture
def server_log() -> Iterator[_Log]:
    saved = structlog.get_config()
    names = ("", "httpx", "httpcore", "uvicorn", "uvicorn.error", "uvicorn.access")
    named = [logging.getLogger(n) for n in names]
    state = [(lg, lg.level, list(lg.filters), list(lg.handlers), lg.propagate) for lg in named]
    handler_filters = [(h, list(h.filters)) for h in logging.getLogger().handlers]
    yield _Log()
    structlog.configure(**saved)
    for logger, level, filters, handlers, propagate in state:
        logger.setLevel(level)
        logger.filters[:] = filters
        logger.handlers[:] = handlers
        logger.propagate = propagate
    for handler, filters in handler_filters:
        handler.filters[:] = filters


@pytest.fixture
async def client(test_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=test_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        yield http


def _explode(message: str) -> None:
    local_secret = "local-variable-value"
    raise RuntimeError(message if local_secret else "")


async def test_unexpected_request_error_is_located_from_the_log_alone(
    test_app: FastAPI, client: httpx.AsyncClient, server_log: _Log
) -> None:
    @test_app.get("/boom")
    async def _boom_route() -> None:
        _explode("kaboom")

    server_log.capture()
    res = await client.get("/boom", headers={"X-Request-ID": "req-boom"})

    [line] = server_log.events("unhandled_server_error")
    assert line["request_id"] == "req-boom"
    assert "test_logging.py" in line["exception"]
    assert "_explode" in line["exception"]
    assert "local-variable-value" not in server_log.text
    assert res.status_code == 500
    assert "_explode" not in res.text
    assert "test_logging.py" not in res.text


def test_secrets_in_a_traceback_are_masked(server_log: _Log) -> None:
    server_log.capture()
    gemini = "AIza" + "S" * 30
    openai = "sk-" + "a1" * 12
    bearer = "Bearer " + "tok" * 6
    try:
        _explode(f"GET https://x.example/v1?key={gemini} with {openai} and {bearer}")
    except RuntimeError:
        get_logger("t").error("leaky", exc_info=True)

    [line] = server_log.events("leaky")
    assert "_explode" in line["exception"]
    for secret in (gemini, openai, bearer):
        assert secret not in server_log.text


def test_database_row_values_in_a_driver_message_are_masked(server_log: _Log) -> None:
    server_log.capture()
    try:
        _explode(
            'null value violates not-null constraint\nDETAIL:  Failing row contains (who@x.example, first\nhash$abc).'
            "\n[SQL: INSERT INTO users VALUES ($1, $2)]"
        )
    except RuntimeError:
        get_logger("t").error("db", exc_info=True)

    [line] = server_log.events("db")
    assert "[SQL: INSERT INTO users" in line["exception"]
    assert "who@x.example" not in server_log.text
    assert "hash$abc" not in server_log.text


@pytest.mark.parametrize(
    "message",
    [
        'invalid input syntax for type uuid: "who@x.example"',
        "1 validation error\n  Input should be a number [type=float, input_value='who@x.example', input_type=str]",
        "1 validation errors:\n  {'type': 'string_type', 'msg': 'bad', 'input': 'who@x.example'}",
    ],
)
def test_rejected_values_in_a_traceback_are_masked(server_log: _Log, message: str) -> None:
    server_log.capture()
    try:
        _explode(message)
    except RuntimeError:
        get_logger("t").error("rejected", exc_info=True)

    assert server_log.events("rejected")
    assert "who@x.example" not in server_log.text


def test_masked_detail_keeps_the_rest_of_an_exception_group(server_log: _Log) -> None:
    server_log.capture()
    try:
        raise ExceptionGroup("two", [RuntimeError("DETAIL: who@x.example"), ValueError("second-error")])
    except* (RuntimeError, ValueError):
        get_logger("t").error("group", exc_info=True)

    assert "who@x.example" not in server_log.text
    assert "second-error" in server_log.text


def test_preformatted_traceback_message_is_masked(server_log: _Log, caplog: pytest.LogCaptureFixture) -> None:
    server_log.capture()
    secret = "sk-" + "q7" * 12
    logging.getLogger("uvicorn.error").error(f"Traceback ...\nRuntimeError: {secret}\nDETAIL:  Key (who@x.example)")

    assert secret not in caplog.text
    assert "who@x.example" not in caplog.text


async def test_database_error_does_not_log_its_parameters(
    test_app: FastAPI, client: httpx.AsyncClient, server_log: _Log
) -> None:
    @test_app.get("/duplicate")
    async def _duplicate_route() -> None:
        async with test_app.state.container.session_factory() as session:
            for _ in range(2):
                session.add(
                    User(email="row@secret.example", username="row_u", password_hash="pbkdf2-row-hash")
                )
            await session.flush()

    server_log.capture()
    res = await client.get("/duplicate")

    assert res.status_code == 409
    [line] = server_log.events("unhandled_integrity_error")
    assert "IntegrityError" in line["exception"]
    assert "row@secret.example" not in server_log.text
    assert "pbkdf2-row-hash" not in server_log.text


def test_stdlib_server_logger_masks_secrets_in_tracebacks(server_log: _Log) -> None:
    """Uvicorn logs an unexpected request error again, through its own handler."""
    server_log.capture()
    logger = logging.getLogger("uvicorn.error")
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    logger.addHandler(handler)
    try:
        secret = "sk-" + "z9" * 12
        try:
            _explode(f"call failed with {secret}")
        except RuntimeError:
            logger.exception("Exception in ASGI application")
    finally:
        logger.removeHandler(handler)

    assert "_explode" in out.getvalue()
    assert secret not in out.getvalue()


async def test_item_failure_logs_the_traceback_but_stores_only_the_class_name(server_log: _Log) -> None:
    async with _lifecycle_harness() as (sf, _storage, _events, _queue, _clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="log@example.com", username="log_u")
        batch = await lifecycle.submit(
            user_id, BatchCreate(input_mode=InputMode.TEXT, model_row_id=model_id, text_input=SAMPLE_TEXT_CONCEPT)
        )

        async def _exec(_item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            _explode("executor-detail")
            raise AssertionError

        server_log.capture()
        await lifecycle.run_batch(batch.id, _exec)
        detail = await lifecycle.detail(user_id, batch.id)

    [line] = server_log.events("item_failed")
    assert "_explode" in line["exception"]
    assert "RuntimeError: executor-detail" in line["exception"]
    [item] = detail.items
    assert "RuntimeError" in item.error_message
    assert "executor-detail" not in item.error_message
    assert "_explode" not in item.error_message


async def test_item_error_that_escapes_the_item_is_logged_with_its_traceback(
    server_log: _Log, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _lifecycle_harness() as (sf, _storage, _events, _queue, _clock, lifecycle):
        user_id, model_id = await _create_contributor(sf, email="esc@example.com", username="esc_u")
        batch = await lifecycle.submit(
            user_id, BatchCreate(input_mode=InputMode.TEXT, model_row_id=model_id, text_input=SAMPLE_TEXT_CONCEPT)
        )

        async def _broken_item(*_args: object, **_kwargs: object) -> None:
            _explode("escaped")

        async def _unused(_item: ClaimedItem, _waits: SlotWaits) -> CompleteItem:
            raise AssertionError

        monkeypatch.setattr(lifecycle, "_process_single_item", _broken_item)
        server_log.capture()
        await lifecycle.run_batch(batch.id, _unused)

    [line] = server_log.events("batch_item_unhandled")
    assert "_explode" in line["exception"]


async def test_failed_in_process_batch_task_is_logged_with_its_traceback(server_log: _Log) -> None:
    class _BrokenProcessor:
        async def process_batch(self, _batch_id: uuid.UUID) -> None:
            _explode("queue")

    queue = InProcessTaskQueue()
    queue.processor = _BrokenProcessor()  # type: ignore[assignment]
    server_log.capture()
    await queue.enqueue_batch(uuid.uuid4())
    await queue.drain()
    await asyncio.sleep(0)

    [line] = server_log.events("inprocess_batch_task_failed")
    assert "_explode" in line["exception"]


async def test_provider_error_and_time_limit_write_no_traceback(
    test_app: FastAPI, client: httpx.AsyncClient, server_log: _Log
) -> None:
    container = test_app.state.container
    install_fake_adapter(test_app, FakeProviderAdapter(fail=True))
    async with container.session_factory() as session:
        models = await ScopedCatalog(session, PLATFORM_SCOPE, container.settings).list_models()
        model_id = str(next(m.id for m in models if m.tier == "flash" and m.is_active))
    headers = await register_contributor(client, email="quiet@test.example", username="quiet_u")
    body = {"input_mode": "text", "model_row_id": model_id, "text_input": SAMPLE_TEXT_CONCEPT}

    server_log.capture()
    assert (await client.post("/api/v1/batches", headers=headers, json=body)).status_code == 201
    await container.queue.drain()

    hanging = FakeProviderAdapter()
    hanging.release = asyncio.Event()
    install_fake_adapter(test_app, hanging)
    test_app.state.container.processor._item_timeout_seconds = 0.05
    assert (await client.post("/api/v1/batches", headers=headers, json=body)).status_code == 201
    await container.queue.drain()

    assert server_log.events("item_timeout")
    batches = (await client.get("/api/v1/batches", headers=headers)).json()
    assert [b["status"] for b in batches] == ["failed", "failed"]
    assert '"exception"' not in server_log.text
    assert "Traceback" not in server_log.text


def test_uvicorn_access_log_masks_a_token_in_the_address(server_log: _Log) -> None:
    logging.config.dictConfig(LOGGING_CONFIG)
    server_log.capture()
    logger = logging.getLogger("uvicorn.access")
    [handler] = logger.handlers
    assert isinstance(handler, logging.StreamHandler)
    out = io.StringIO()
    handler.setStream(out)
    # The record Uvicorn's protocol classes write; its formatter unpacks these five arguments.
    logger.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5000", "GET", "/x?token=SECRETTOKEN123", "1.1", 200)

    assert "GET /x?token=***REDACTED*** HTTP/1.1" in out.getvalue()
    assert "200" in out.getvalue()
    assert "SECRETTOKEN123" not in out.getvalue()
