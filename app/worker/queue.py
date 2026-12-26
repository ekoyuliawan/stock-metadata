"""Task queue abstraction: Taskiq (Redis Streams) in production, in-process asyncio in dev/tests."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol

from app.core.logging import get_logger

if TYPE_CHECKING:
    from app.worker.processor import BatchProcessor

log = get_logger("queue")


class TaskQueue(Protocol):
    async def enqueue_batch(self, batch_id: uuid.UUID) -> None: ...

    async def close(self) -> None: ...


class InProcessTaskQueue:
    def __init__(self) -> None:
        self.processor: BatchProcessor | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def _on_task_done(self, task: asyncio.Task[None], batch_id: uuid.UUID) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error(
                "inprocess_batch_task_failed",
                batch_id=str(batch_id),
                error=f"{type(exc).__name__}: {exc}",
                exc_info=exc,
            )

    async def enqueue_batch(self, batch_id: uuid.UUID) -> None:
        if self.processor is None:
            raise RuntimeError("InProcessTaskQueue has no processor attached.")
        task = asyncio.create_task(self.processor.process_batch(batch_id))
        self._tasks.add(task)
        task.add_done_callback(lambda t: self._on_task_done(t, batch_id))

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await self.drain()


class TaskiqTaskQueue:
    def __init__(
        self,
        enqueue: Callable[[str], Awaitable[Any]],
        close: Callable[[], Awaitable[None]],
    ) -> None:
        self._enqueue = enqueue
        self._close = close

    async def enqueue_batch(self, batch_id: uuid.UUID) -> None:
        await self._enqueue(str(batch_id))

    async def close(self) -> None:
        await self._close()
