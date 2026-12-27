"""Per-key request pacing (peak RPM) — in-memory for dev/tests, Redis for production.

A slot is taken only by a caller that uses it: whoever finds none free books nothing and asks again later.
"""

import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Any, Protocol

_MAX_PACED_KEYS = 4096


class RpmPacer(Protocol):
    async def try_acquire(self, key: str, rpm: int) -> float:
        """Take a slot and return 0, or take none and return the seconds until the next one is free."""
        ...


type StillWanted = Callable[[], Awaitable[None]]
"""Awaited before asking for a slot again. It does not return if the caller no longer wants one."""


class SlotWaits(Protocol):
    """Told while a caller waits for a slot, so that the wait is not taken for work."""

    def waiting(self) -> AbstractAsyncContextManager[StillWanted]: ...


async def _always_wanted() -> None:
    return None


class UntimedSlotWaits:
    """For a caller with no time limit of its own."""

    def waiting(self) -> AbstractAsyncContextManager[StillWanted]:
        return nullcontext(_always_wanted)


class InMemoryRpmPacer:
    def __init__(self, max_keys: int = _MAX_PACED_KEYS) -> None:
        self._free_at: dict[str, float] = {}  # in the order the slots were taken
        self._max_keys = max_keys

    async def try_acquire(self, key: str, rpm: int) -> float:
        now = time.monotonic()
        wait = self._free_at.get(key, 0.0) - now
        if wait > 0:
            return wait
        self._free_at.pop(key, None)
        if len(self._free_at) >= self._max_keys:
            self._make_room(now)
        self._free_at[key] = now + 60.0 / max(rpm, 1)
        return 0.0

    def _make_room(self, now: float) -> None:
        for key in [k for k, free_at in self._free_at.items() if free_at <= now]:
            del self._free_at[key]
        while len(self._free_at) >= self._max_keys:
            del self._free_at[next(iter(self._free_at))]


_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local interval = tonumber(ARGV[1])
local free_at = tonumber(redis.call('GET', KEYS[1]) or '0')
if free_at > now then
    return string.format('%.6f', free_at - now)
end
redis.call('SET', KEYS[1], string.format('%.6f', now + interval), 'PX', math.ceil(interval * 1000) + 1000)
return '0'
"""


class RedisRpmPacer:
    def __init__(self, redis: Any) -> None:
        self._redis = redis
        self._script = redis.register_script(_LUA)

    async def try_acquire(self, key: str, rpm: int) -> float:
        return float(await self._script(keys=[f"rpm:{key}"], args=[60.0 / max(rpm, 1)]))
