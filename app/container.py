"""Dependency container shared by the web app and the Taskiq worker."""

import asyncio
import contextlib
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.rate_limit import RateLimiter, RedisSlidingWindowLimiter, SlidingWindowLimiter
from app.db.session import create_engine, create_session_factory
from app.services.batch_lifecycle import BatchLifecycle
from app.services.events import EventBus, InMemoryEventBus, RedisEventBus
from app.services.google_login import GoogleLoginService
from app.services.mail import MailSender, SmtpMailSender
from app.services.model_dispatcher import ModelDispatcher
from app.services.periodic_sweeps import PeriodicSweeps
from app.services.rpm_pacer import InMemoryRpmPacer, RedisRpmPacer, RpmPacer
from app.services.temporary_previews import TemporaryPreviews
from app.services.transit_storage import TransitStorage, build_storage
from app.services.turnstile_service import TurnstileService
from app.services.url_guard import install_ssrf_network_guard
from app.services.worker_watch import (
    InMemoryWorkerHeartbeat,
    RedisWorkerHeartbeat,
    WorkerHeartbeat,
    WorkerWatch,
)
from app.worker.processor import BatchProcessor
from app.worker.queue import InProcessTaskQueue, TaskiqTaskQueue, TaskQueue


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
    google_login: GoogleLoginService
    limiter: RateLimiter
    mail: MailSender
    heartbeat: WorkerHeartbeat
    periodic_sweeps: PeriodicSweeps
    redis: Any = None
    watchdog_task: asyncio.Task[None] | None = None

    def start_watchdog(self, interval_seconds: float = 60.0) -> None:
        if self.watchdog_task is not None and not self.watchdog_task.done():
            return

        async def _loop() -> None:
            while True:
                await asyncio.sleep(interval_seconds)
                await self.periodic_sweeps.run_due()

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
    heartbeat: WorkerHeartbeat
    if use_redis:
        from redis.asyncio import Redis

        redis = Redis.from_url(settings.redis_url, protocol=2)
        pacer, events, limiter = RedisRpmPacer(redis), RedisEventBus(redis), RedisSlidingWindowLimiter(redis)
        heartbeat = RedisWorkerHeartbeat(redis)
    else:
        pacer, events, limiter = InMemoryRpmPacer(), InMemoryEventBus(), SlidingWindowLimiter()
        heartbeat = InMemoryWorkerHeartbeat()
    model_dispatcher = ModelDispatcher(factory, http, pacer, settings)
    previews = TemporaryPreviews(storage)
    turnstile = TurnstileService(factory, http, settings)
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
    processor = BatchProcessor(batches, previews, model_dispatcher)
    if inproc is not None:
        inproc.processor = processor
    mail = SmtpMailSender(settings)
    watch = WorkerWatch(heartbeat, factory, settings, mail)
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
        google_login=GoogleLoginService(factory, http, settings),
        limiter=limiter,
        mail=mail,
        heartbeat=heartbeat,
        periodic_sweeps=PeriodicSweeps(settings, factory, previews, batches, watch),
        redis=redis,
    )
