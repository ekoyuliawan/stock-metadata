"""Taskiq worker & scheduler entrypoint (`taskiq worker app.worker.main:broker`)."""

import uuid
from typing import Annotated

from taskiq import Context, TaskiqDepends, TaskiqEvents, TaskiqScheduler, TaskiqState
from taskiq.schedule_sources import LabelScheduleSource
from taskiq_redis import RedisStreamBroker

from app.container import Container, build_container
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.services import admin_service, billing_service

log = get_logger("worker")

broker = RedisStreamBroker(url=get_settings().redis_url)
_TASKIQ_CONTEXT: Context = TaskiqDepends()
type TaskiqContext = Annotated[Context, TaskiqDepends()]


@broker.on_event(TaskiqEvents.WORKER_STARTUP)
async def startup(state: TaskiqState) -> None:
    settings = get_settings()
    settings.validate_production_security()
    configure_logging(settings.log_level)
    container = await build_container(settings, enqueue_via_taskiq=False)
    state.container = container
    await container.processor.recover_stale_batches()
    log.info("worker_started")


@broker.on_event(TaskiqEvents.WORKER_SHUTDOWN)
async def shutdown(state: TaskiqState) -> None:
    container: Container | None = getattr(state, "container", None)
    if container is not None:
        await container.close()


@broker.task(task_name="process_batch_job")
async def process_batch_job(batch_id: str, context: TaskiqContext = _TASKIQ_CONTEXT) -> None:
    container: Container = context.state.container
    await container.processor.process_batch(uuid.UUID(batch_id))


@broker.task(task_name="cleanup_expired_assets", schedule=[{"cron": "*/15 * * * *"}])
async def cleanup_expired_assets(context: TaskiqContext = _TASKIQ_CONTEXT) -> int:
    container: Container = context.state.container
    async with container.session_factory() as session:
        count: int = await container.assets.gc_expired(session)
        await session.commit()
    if count:
        log.info("expired_assets_purged", count=count)
    return count


@broker.task(task_name="recover_stale_jobs", schedule=[{"cron": "*/5 * * * *"}])
async def recover_stale_jobs(context: TaskiqContext = _TASKIQ_CONTEXT) -> int:
    container: Container = context.state.container
    count: int = await container.processor.recover_stale_batches()
    return count


@broker.task(task_name="prune_expired_records", schedule=[{"cron": "15 3 * * *"}])
async def prune_expired_records(context: TaskiqContext = _TASKIQ_CONTEXT) -> int:
    container: Container = context.state.container
    async with container.session_factory() as session:
        counts = await admin_service.housekeep_records(session)
        await session.commit()
    total = counts["auth_records"] + counts["logs"]
    if total:
        log.info("db_housekeeping_completed", **counts)
    return total


@broker.task(task_name="renew_due_subscriptions", schedule=[{"cron": "0 * * * *"}])
async def renew_due_subscriptions_job(context: TaskiqContext = _TASKIQ_CONTEXT) -> int:
    container: Container = context.state.container
    count = await billing_service.renew_due_subscriptions(container.session_factory)
    if count:
        log.info("subscriptions_renewed", count=count)
    return count


scheduler = TaskiqScheduler(broker=broker, sources=[LabelScheduleSource(broker)])
