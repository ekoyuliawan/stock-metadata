"""Unified SSE event payload builders and race-free batch stream generator."""

import json
import uuid
from collections.abc import AsyncIterator, Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.exceptions import AuthError, NotFoundError
from app.core.logging import get_logger
from app.models import GenerationBatch
from app.models.enums import TERMINAL_BATCH_STATUSES, ItemStatus
from app.repositories import generation_repo
from app.services import auth_service
from app.services.events import EventBus

log = get_logger("batch_events")
SSE_HEARTBEAT_SECONDS = 15.0


async def safe_publish(events: EventBus, channel: str, payload: dict[str, Any]) -> None:
    try:
        await events.publish(channel, payload)
    except Exception as exc:
        log.warning("event_publish_failed", channel=channel, error=type(exc).__name__)


def item_event(
    batch_id: uuid.UUID, item_id: uuid.UUID, status: str, filename: str, error: str, *, waiting: bool = False
) -> dict[str, Any]:
    """`waiting` says that the Item is waiting for a Peak RPM slot; it is not a stored status."""
    return {
        "type": "item",
        "batch_id": str(batch_id),
        "item_id": str(item_id),
        "status": status,
        "filename": filename,
        "error": error,
        "waiting": waiting,
    }


def progress_event(batch_id: uuid.UUID, counts: Mapping[str, int]) -> dict[str, Any]:
    return {
        "type": "progress",
        "batch_id": str(batch_id),
        "completed": counts.get(ItemStatus.COMPLETED, 0),
        "failed": counts.get(ItemStatus.FAILED, 0),
        "canceled": counts.get(ItemStatus.CANCELED, 0),
    }


def snapshot_event(batch: GenerationBatch) -> dict[str, Any]:
    return {
        "type": "progress",
        "batch_id": str(batch.id),
        "status": batch.status,
        "total": batch.total_items,
        "completed": batch.completed_items,
        "failed": batch.failed_items,
        "canceled": batch.canceled_items,
    }


def terminal_event(batch: GenerationBatch, counts: Mapping[str, int] | None = None) -> dict[str, Any]:
    return {
        "type": "batch",
        "batch_id": str(batch.id),
        "status": batch.status,
        "total": batch.total_items,
        "completed": counts.get(ItemStatus.COMPLETED, batch.completed_items) if counts else batch.completed_items,
        "failed": counts.get(ItemStatus.FAILED, batch.failed_items) if counts else batch.failed_items,
        "canceled": counts.get(ItemStatus.CANCELED, batch.canceled_items) if counts else batch.canceled_items,
    }


async def open_batch_event_stream(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    events: EventBus,
    *,
    batch_id: uuid.UUID,
    bearer: str,
    cookie_token: str | None,
    heartbeat_seconds: float | None = None,
) -> AsyncIterator[str]:
    """Authorize eagerly before returning SSE async iterator; subscribes before reading snapshot."""
    wait_s = SSE_HEARTBEAT_SECONDS if heartbeat_seconds is None else heartbeat_seconds
    async with session_factory() as session:
        if bearer:
            user = await auth_service.user_from_access_token(session, settings, bearer)
        elif cookie_token:
            user = await auth_service.user_from_session_token(session, cookie_token)
        else:
            raise AuthError("Authentication required.")
        batch = await generation_repo.get_batch_for_user(session, batch_id, user.id)
        if batch is None:
            raise NotFoundError("Batch not found.")
        user_id = user.id

    async def _stream() -> AsyncIterator[str]:
        async with events.subscribe(str(batch_id)) as sub:
            async with session_factory() as session:
                current = await generation_repo.get_batch_for_user(session, batch_id, user_id)
            if current is None:
                return
            if current.status in TERMINAL_BATCH_STATUSES:
                yield f"data: {json.dumps(terminal_event(current))}\n\n"
                return
            yield f"data: {json.dumps(snapshot_event(current))}\n\n"

            while True:
                ev = await sub.get(wait_seconds=wait_s)
                if ev is None:
                    async with session_factory() as session:
                        latest = await generation_repo.get_batch_for_user(session, batch_id, user_id)
                    if latest is None:
                        break
                    if latest.status in TERMINAL_BATCH_STATUSES:
                        yield f"data: {json.dumps(terminal_event(latest))}\n\n"
                        break
                    yield ": ping\n\n"
                    continue
                yield f"data: {json.dumps(ev)}\n\n"
                if ev.get("type") == "batch" and ev.get("status") in TERMINAL_BATCH_STATUSES:
                    break

    return _stream()
