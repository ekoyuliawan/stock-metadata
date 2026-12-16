"""FastAPI application factory, lifespan, middleware and routing."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import RequestResponseEndpoint

from app.api.v1.health import router as health_router
from app.api.v1.router import router as api_v1_router
from app.container import build_container
from app.core.config import Settings, get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging, get_logger, request_id_ctx
from app.db.base import Base
from app.db.seed import seed_database
from app.web.router import router as web_router

APP_DIR = Path(__file__).resolve().parent
log = get_logger("main")


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()
    cfg.validate_production_security()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(cfg.log_level)
        container = await build_container(cfg)
        app.state.container = container
        if cfg.is_sqlite and ":memory:" in cfg.database_url:
            async with container.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        if cfg.seed_on_startup:
            try:
                async with container.session_factory() as session:
                    await seed_database(session, cfg)
            except Exception as exc:
                log.warning("startup_seed_skipped", reason=type(exc).__name__)
        try:
            await container.processor.recover_stale_batches(
                fail_all_inflight=(cfg.task_queue_backend == "inprocess")
            )
        except Exception as exc:
            log.warning("startup_recovery_skipped", reason=type(exc).__name__)
        if cfg.task_queue_backend != "taskiq":
            try:
                await container.expire_inspection_proxies()
            except Exception as exc:
                log.warning("startup_expiry_skipped", reason=type(exc).__name__)
            try:
                await container.renew_due_subscriptions()
            except Exception as exc:
                log.warning("startup_renewal_skipped", reason=type(exc).__name__)
        container.start_watchdog()
        yield
        await container.close()

    app = FastAPI(
        title=cfg.app_name,
        version="3.0.0",
        lifespan=lifespan,
        docs_url="/api/docs" if cfg.app_env != "production" else None,
        redoc_url=None,
    )

    if cfg.cors_origin_list:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.cors_origin_list,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-CSRF-Token", "X-Request-ID"],
        )

    @app.middleware("http")
    async def request_context_and_security(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        req_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        request.state.request_id = req_id
        token = request_id_ctx.set(req_id)
        try:
            response = await call_next(request)
        finally:
            request_id_ctx.reset(token)
        response.headers["X-Request-ID"] = req_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return response

    register_exception_handlers(app)
    app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
    app.include_router(health_router)
    app.include_router(api_v1_router)
    app.include_router(web_router)
    return app


app = create_app()
