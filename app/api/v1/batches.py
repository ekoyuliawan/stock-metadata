"""Generation batch lifecycle, SSE progress stream and CSV export endpoints."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse

from app.api.deps import (
    SESSION_COOKIE,
    ContainerDep,
    CurrentUser,
    DbSession,
    client_ip,
    rate_limit,
    require_csrf,
)
from app.schemas.generation import BatchCreate, BatchOut, RegenerateRequest, RetryRequest
from app.services import batch_events, batch_service

router = APIRouter(prefix="/batches", tags=["batches"], dependencies=[Depends(require_csrf)])
SSE_HEARTBEAT_SECONDS = batch_events.SSE_HEARTBEAT_SECONDS


@router.post(
    "",
    response_model=BatchOut,
    status_code=201,
    dependencies=[Depends(rate_limit("batches_create", 30, 60))],
)
async def create_batch(
    payload: BatchCreate,
    request: Request,
    user: CurrentUser,
    session: DbSession,
    container: ContainerDep,
) -> BatchOut:
    batch = await batch_service.create_batch(
        session, container.queue, container.turnstile, user, payload, client_ip(request)
    )
    return await batch_service.batch_detail(session, user, batch.id)


@router.get("", response_model=list[BatchOut])
async def list_batches(
    user: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[BatchOut]:
    return await batch_service.list_batches_out(session, user.id, limit=limit, offset=offset)


@router.get("/{batch_id}", response_model=BatchOut)
async def get_batch(
    batch_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
) -> BatchOut:
    return await batch_service.batch_detail(session, user, batch_id)


@router.get("/{batch_id}/events")
async def stream_events(
    batch_id: uuid.UUID,
    request: Request,
    container: ContainerDep,
) -> StreamingResponse:
    auth_header = request.headers.get("authorization", "")
    bearer = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    stream = await batch_events.open_batch_event_stream(
        container.session_factory,
        container.settings,
        container.events,
        batch_id=batch_id,
        bearer=bearer,
        cookie_token=request.cookies.get(SESSION_COOKIE),
        heartbeat_seconds=SSE_HEARTBEAT_SECONDS,
    )
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/{batch_id}/cancel", response_model=BatchOut)
async def cancel_batch(
    batch_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
    container: ContainerDep,
) -> BatchOut:
    return await batch_service.cancel_batch(session, container.events, user, batch_id)


@router.post("/{batch_id}/retry-failed", response_model=BatchOut)
async def retry_failed(
    batch_id: uuid.UUID,
    payload: RetryRequest,
    user: CurrentUser,
    session: DbSession,
    container: ContainerDep,
) -> BatchOut:
    await batch_service.retry_failed(session, container.queue, user, batch_id, payload.model_row_id)
    return await batch_service.batch_detail(session, user, batch_id)


@router.post("/{batch_id}/regenerate", response_model=BatchOut)
async def regenerate_batch(
    batch_id: uuid.UUID,
    payload: RegenerateRequest,
    user: CurrentUser,
    session: DbSession,
    container: ContainerDep,
) -> BatchOut:
    await batch_service.regenerate_batch(
        session, container.queue, user, batch_id, payload.model_row_id
    )
    return await batch_service.batch_detail(session, user, batch_id)


@router.get("/{batch_id}/export.csv")
async def export_csv(
    batch_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
    format: Annotated[str, Query()] = "adobe_stock",
) -> Response:
    filename, csv_text = await batch_service.export_batch_csv(session, user, batch_id, format)
    return Response(
        content=csv_text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
