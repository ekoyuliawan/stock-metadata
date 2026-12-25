"""Taskiq worker & scheduler entrypoint (`taskiq worker app.worker.main:broker`)."""

import uuid
from typing import Annotated

from taskiq import Context, TaskiqDepends, TaskiqEvents, TaskiqScheduler, TaskiqState
from taskiq.schedule_sources import LabelScheduleSource
from taskiq_redis import RedisStreamBroker

from app.container import Container, build_container
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.services.periodic_sweeps import SWEEPS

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
    await container.periodic_sweeps.run_worker_startup()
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


def _register_sweep(task_name: str, cron: str) -> None:
    async def run_sweep(context: TaskiqContext = _TASKIQ_CONTEXT) -> int:
        container: Container = context.state.container
        return await container.periodic_sweeps.run(task_name)

    run_sweep.__name__ = task_name
    broker.register_task(run_sweep, task_name=task_name, schedule=[{"cron": cron}])


for _sweep in SWEEPS:
    _register_sweep(_sweep.task_name, _sweep.cron)


scheduler = TaskiqScheduler(broker=broker, sources=[LabelScheduleSource(broker)])
