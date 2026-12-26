"""Domain exceptions and global FastAPI error handlers (zero-500 leak safety net)."""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from app.core.logging import get_logger, request_id_ctx

log = get_logger("exceptions")


class AppError(Exception):
    status_code = 400
    code = "app_error"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class AuthError(AppError):
    status_code = 401
    code = "unauthorized"


class ForbiddenError(AppError):
    status_code = 403
    code = "forbidden"


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"


class DomainValidationError(AppError):
    status_code = 422
    code = "validation_error"


class ConflictError(AppError):
    status_code = 409
    code = "conflict"


class InsufficientCreditsError(AppError):
    status_code = 402
    code = "insufficient_credits"


class RateLimitError(AppError):
    status_code = 429
    code = "rate_limited"


class StorageError(AppError):
    status_code = 503
    code = "storage_error"


class TurnstileError(AppError):
    status_code = 403
    code = "turnstile_failed"


def _request_id(request: Request) -> str:
    return str(getattr(request.state, "request_id", None) or request_id_ctx.get() or "-")


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    @app.exception_handler(IntegrityError)
    async def _integrity_error(request: Request, exc: IntegrityError) -> JSONResponse:
        req_id = _request_id(request)
        log.warning(
            "unhandled_integrity_error",
            request_id=req_id,
            method=request.method,
            path=request.url.path,
            error_type=type(exc).__name__,
            exc_info=exc,
        )
        return JSONResponse(
            status_code=409,
            headers={"X-Request-ID": req_id},
            content={
                "error": {
                    "code": "conflict",
                    "message": "A conflicting record already exists or a referenced resource is invalid.",
                    "details": {"request_id": req_id},
                }
            },
        )

    @app.exception_handler(Exception)
    async def _unhandled_error(request: Request, exc: Exception) -> JSONResponse:
        req_id = _request_id(request)
        log.exception(
            "unhandled_server_error",
            request_id=req_id,
            method=request.method,
            path=request.url.path,
            error_type=type(exc).__name__,
        )
        return JSONResponse(
            status_code=500,
            headers={"X-Request-ID": req_id},
            content={
                "error": {
                    "code": "internal_error",
                    "message": "An unexpected internal error occurred. Please try again.",
                    "details": {"request_id": req_id},
                }
            },
        )
