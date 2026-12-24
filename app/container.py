"""Dependency container shared by the web app and the Taskiq worker."""

import asyncio
import contextlib
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.rate_limit import RateLimiter, RedisSlidingWindowLimiter, SlidingWindowLimiter
from app.db.session import commit_with_retry, create_engine, create_session_factory
from app.services import billing_service
from app.services.batch_lifecycle import BatchLifecycle
from app.services.events import EventBus, InMemoryEventBus, RedisEventBus
from app.services.model_dispatcher import ModelDispatcher
from app.services.rpm_pacer import InMemoryRpmPacer, RedisRpmPacer, RpmPacer
from app.services.temporary_previews import TemporaryPreviews
from app.services.transit_storage import TransitStorage, build_storage
from app.services.turnstile_service import TurnstileService
from app.services.url_guard import install_ssrf_network_guard
from app.worker.processor import BatchProcessor
from app.worker.queue import InProcessTaskQueue, TaskiqTaskQueue, TaskQueue

log = get_logger("container")


@dataclass
class Container:
    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    http: httpx.AsyncClient
    storage: TransitStorage
    previews: TemporaryPreviews
    pacer: RpmPacer
    events: EventBus
    queue: TaskQueue
    model_dispatcher: ModelDispatcher
    batches: BatchLifecycle
    processor: BatchProcessor
    turnstile: TurnstileService
    limiter: RateLimiter
    redis: Any = None
    watchdog_task: asyncio.Task[None] | None = None

    async def expire_temporary_previews(self) -> int:
        if self.settings.task_queue_backend == "taskiq":
            return 0
        async with self.session_factory() as session:
            count = await self.previews.gc_expired(session)
            await commit_with_retry(session)
        if count:
            log.info("temporary_previews_expired", count=count)
        return count

    async def renew_due_subscriptions(self) -> int:
        if self.settings.task_queue_backend == "taskiq":
            return 0
        return await billing_service.renew_due_subscriptions(self.session_factory)

    def start_watchdog(self, interval_seconds: float = 60.0) -> None:
        if self.watchdog_task is not None and not self.watchdog_task.done():
            return

        async def _loop() -> None:
            while True:
                await asyncio.sleep(interval_seconds)
                if self.settings.task_queue_backend != "taskiq":
                    try:
                        await self.expire_temporary_previews()
                    except Exception as exc:
                        log.warning("watchdog_expiry_error", error=type(exc).__name__)
                    try:
                        await self.renew_due_subscriptions()
                    except Exception as exc:
                        log.warning("watchdog_renewal_error", error=type(exc).__name__)
                try:
                    await self.batches.recover_stale()
                except Exception as exc:
                    log.warning("watchdog_recovery_error", error=type(exc).__name__)

        self.watchdog_task = asyncio.create_task(_loop())

    async def close(self) -> None:
        if self.watchdog_task is not None:
            self.watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.watchdog_task
            self.watchdog_task = None
        await self.queue.close()
        await self.http.aclose()
        if self.redis is not None:
            await self.redis.aclose()
        await self.engine.dispose()


def build_http_client() -> httpx.AsyncClient:
    transport = httpx.AsyncHTTPTransport(
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        trust_env=False,
    )
    install_ssrf_network_guard(transport)
    return httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(95.0, connect=10.0),
        follow_redirects=False,
    )


async def build_container(settings: Settings, *, enqueue_via_taskiq: bool | None = None) -> Container:
    """Create all shared services. The web app enqueues via Taskiq in production; tests run in-process."""
    engine = create_engine(settings)
    factory = create_session_factory(engine)
    http = build_http_client()
    storage = build_storage(settings)
    use_redis = settings.task_queue_backend == "taskiq"
    redis: Any = None
    pacer: RpmPacer
    events: EventBus
    limiter: RateLimiter
    if use_redis:
        from redis.asyncio import Redis

        redis = Redis.from_url(settings.redis_url, protocol=2)
        pacer, events, limiter = RedisRpmPacer(redis), RedisEventBus(redis), RedisSlidingWindowLimiter(redis)
    else:
        pacer, events, limiter = InMemoryRpmPacer(), InMemoryEventBus(), SlidingWindowLimiter()
    model_dispatcher = ModelDispatcher(factory, http, pacer, settings)
    previews = TemporaryPreviews(storage)
    turnstile = TurnstileService(http, settings)
    queue: TaskQueue
    inproc: InProcessTaskQueue | None = None
    if use_redis and (enqueue_via_taskiq is None or enqueue_via_taskiq):
        from app.worker.main import broker, process_batch_job

        await broker.startup()

        async def _enqueue_batch(batch_id_str: str) -> Any:
            return await process_batch_job.kiq(batch_id_str)

        queue = TaskiqTaskQueue(enqueue=_enqueue_batch, close=broker.shutdown)
    else:
        inproc = InProcessTaskQueue()
        queue = inproc
    batches = BatchLifecycle(factory, previews, events, queue, turnstile)
    processor = BatchProcessor(batches, storage, model_dispatcher)
    if inproc is not None:
        inproc.processor = processor
    return Container(
        settings=settings,
        engine=engine,
        session_factory=factory,
        http=http,
        storage=storage,
        previews=previews,
        pacer=pacer,
        events=events,
        queue=queue,
        model_dispatcher=model_dispatcher,
        batches=batches,
        processor=processor,
        turnstile=turnstile,
        limiter=limiter,
        redis=redis,
    )
