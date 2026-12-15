"""Per-key request pacing (peak RPM) — in-memory for dev/tests, Redis for production."""

import asyncio
import time
from typing import Any, Protocol


class RpmPacer(Protocol):
    async def acquire(self, key: str, rpm: int) -> None: ...


class InMemoryRpmPacer:
    def __init__(self) -> None:
        self._next: dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def acquire(self, key: str, rpm: int) -> None:
        interval = 60.0 / max(rpm, 1)
        async with self._lock:
            now = time.monotonic()
            slot = max(now, self._next.get(key, 0.0))
            self._next[key] = slot + interval
        delay = slot - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)


_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local interval = tonumber(ARGV[1])
local nxt = tonumber(redis.call('GET', KEYS[1]) or '0')
local slot = math.max(now, nxt)
redis.call('SET', KEYS[1], tostring(slot + interval), 'PX', math.ceil(interval * 2000 + 60000))
return tostring(slot - now)
"""


class RedisRpmPacer:
    def __init__(self, redis: Any) -> None:
        self._redis = redis
        self._script = redis.register_script(_LUA)

    async def acquire(self, key: str, rpm: int) -> None:
        interval = 60.0 / max(rpm, 1)
        delay = float(await self._script(keys=[f"rpm:{key}"], args=[interval]))
        if delay > 0:
            await asyncio.sleep(delay)
