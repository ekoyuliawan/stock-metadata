"""Ephemeral Temporary Preview upload and delete endpoints."""

import uuid
from typing import Annotated
from urllib.parse import unquote

from fastapi import APIRouter, Depends, Header, Request, status

from app.api.deps import ContainerDep, CurrentUser, DbSession, rate_limit, require_csrf
from app.core.exceptions import DomainValidationError
from app.schemas.common import MessageResponse
from app.schemas.generation import AssetOut

router = APIRouter(prefix="/assets", tags=["assets"], dependencies=[Depends(require_csrf)])


async def _read_bounded_body(request: Request, max_mb: int) -> bytes:
    """Stream request body chunks and abort immediately if size exceeds max_mb."""
    max_bytes = max(1, max_mb) * 1024 * 1024
    raw_len = request.headers.get("content-length")
    if raw_len is not None:
        try:
            if int(raw_len) > max_bytes:
                raise DomainValidationError(f"The temporary preview exceeds the {max_mb} MB limit.")
        except ValueError:
            pass
    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            raise DomainValidationError(f"The temporary preview exceeds the {max_mb} MB limit.")
        buf.extend(chunk)
    return bytes(buf)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=AssetOut,
    dependencies=[Depends(rate_limit("assets_upload", 120, 60))],
)
async def upload_temporary_preview(
    request: Request,
    user: CurrentUser,
    session: DbSession,
    container: ContainerDep,
    x_original_filename: Annotated[str | None, Header(alias="X-Original-Filename")] = None,
) -> AssetOut:
    max_mb = await container.previews.max_preview_mb(session)
    data = await _read_bounded_body(request, max_mb)
    filename = unquote(x_original_filename) if x_original_filename else "preview.jpg"
    preview = await container.previews.store(session, user, filename=filename, data=data)
    return AssetOut.model_validate(preview)


@router.delete("/{asset_id}", response_model=MessageResponse)
async def delete_asset(
    asset_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
    container: ContainerDep,
) -> MessageResponse:
    await container.previews.delete_owned(session, user, asset_id)
    return MessageResponse(message="Temporary preview deleted.")
