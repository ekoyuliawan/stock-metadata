"""Batch progress event bus (in-memory for dev, Redis pub/sub for production)."""

import asyncio
import contextlib
import json
import time
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Protocol


class EventSubscription(Protocol):
    async def get(self, wait_seconds: float | None = None) -> dict[str, Any] | None: ...


class EventBus(Protocol):
    async def publish(self, channel: str, event: dict[str, Any]) -> None: ...

    def subscribe(self, channel: str) -> AbstractAsyncContextManager[EventSubscription]: ...


class InMemorySubscription:
    def __init__(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._queue = queue

    async def get(self, wait_seconds: float | None = None) -> dict[str, Any] | None:
        try:
            if wait_seconds is None:
                return await self._queue.get()
            async with asyncio.timeout(wait_seconds):
                return await self._queue.get()
        except TimeoutError:
            return None


class InMemoryEventBus:
    def __init__(self) -> None:
        self._subs: dict[str, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)

    async def publish(self, channel: str, event: dict[str, Any]) -> None:
        for queue in list(self._subs.get(channel, ())):
            queue.put_nowait(event)

    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncIterator[EventSubscription]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subs[channel].add(queue)
        try:
            yield InMemorySubscription(queue)
        finally:
            subs = self._subs.get(channel)
            if subs is not None:
                subs.discard(queue)
                if not subs:
                    self._subs.pop(channel, None)


class RedisSubscription:
    def __init__(self, pubsub: Any) -> None:
        self._pubsub = pubsub

    async def get(self, wait_seconds: float | None = None) -> dict[str, Any] | None:
        deadline = None if wait_seconds is None else time.monotonic() + wait_seconds
        while True:
            timeout: float | None = None
            if deadline is not None:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    return None
            msg = await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=timeout)
            if msg is not None and msg.get("type", "message") == "message":
                data = msg["data"]
                return dict(json.loads(data.decode() if isinstance(data, bytes) else data))
            if deadline is not None and (msg is None or time.monotonic() >= deadline):
                return None


class RedisEventBus:
    def __init__(self, redis: Any) -> None:
        self._redis = redis

    async def publish(self, channel: str, event: dict[str, Any]) -> None:
        await self._redis.publish(f"events:{channel}", json.dumps(event))

    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncIterator[EventSubscription]:
        pubsub = self._redis.pubsub()
        await pubsub.subscribe(f"events:{channel}")
        try:
            yield RedisSubscription(pubsub)
        finally:
            with contextlib.suppress(Exception):
                await pubsub.unsubscribe(f"events:{channel}")
            with contextlib.suppress(Exception):
                await pubsub.aclose()
