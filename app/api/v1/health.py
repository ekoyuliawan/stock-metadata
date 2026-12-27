"""Liveness and readiness probes."""

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api.deps import ContainerDep

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(container: ContainerDep) -> JSONResponse:
    db_ok = False
    try:
        # Not DbSession: committing after a dropped connection would replace the 503 with a 500.
        async with container.session_factory() as session:
            await session.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False
    storage_ok = await container.storage.ping()
    redis_ok = True
    if container.redis is not None:
        try:
            redis_ok = bool(await container.redis.ping())
        except Exception:
            redis_ok = False
    try:
        worker_ok = await container.heartbeat.is_alive()
    except Exception:
        worker_ok = False
    ok = db_ok and storage_ok and redis_ok and worker_ok
    return JSONResponse(
        status_code=200 if ok else 503,
        content={
            "status": "ready" if ok else "degraded",
            "db": db_ok,
            "storage": storage_ok,
            "redis": redis_ok,
            "worker": worker_ok,
        },
    )
