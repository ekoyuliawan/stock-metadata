"""Async sliding-window rate limiters (bounded in-memory for dev, atomic Redis Lua for production)."""

import asyncio
import secrets
import time
from collections import deque
from typing import Any, Protocol

_REDIS_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local cutoff = tonumber(ARGV[1])
local now_ms = tonumber(ARGV[2])
local max_calls = tonumber(ARGV[3])
local window_ms = tonumber(ARGV[4])
local member = ARGV[5]

redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
local count = redis.call('ZCARD', key)
if count >= max_calls then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_sec = 1
    if #oldest >= 2 then
        local diff_ms = tonumber(oldest[2]) + window_ms - now_ms
        if diff_ms > 0 then
            retry_sec = math.floor(diff_ms / 1000) + 1
        end
    end
    return {0, retry_sec}
end
redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, window_ms)
return {1, 0}
"""


class RateLimiter(Protocol):
    async def check(self, key: str, max_calls: int, window_seconds: int) -> tuple[bool, int]: ...


class SlidingWindowLimiter:
    """Bounded in-memory sliding-window rate limiter safe for single-process execution."""

    def __init__(self, max_keys: int = 4096) -> None:
        self._max_keys = max(1, max_keys)
        self._hits: dict[str, deque[float]] = {}
        self._windows: dict[str, int] = {}
        self._lock = asyncio.Lock()

    def _prune_stale_or_evict(self, now: float) -> None:
        # Buckets have different windows, so each one goes stale by its own.
        stale = [k for k, dq in self._hits.items() if not dq or dq[-1] <= now - self._windows[k]]
        for k in stale:
            self._hits.pop(k, None)
        while len(self._hits) >= self._max_keys:
            oldest_key = next(iter(self._hits))
            self._hits.pop(oldest_key, None)
        for k in self._windows.keys() - self._hits.keys():
            self._windows.pop(k)

    async def check(self, key: str, max_calls: int, window_seconds: int) -> tuple[bool, int]:
        """Record a call if allowed; return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - window_seconds
        async with self._lock:
            bucket = self._hits.get(key)
            if bucket is None:
                if len(self._hits) >= self._max_keys:
                    self._prune_stale_or_evict(now)
                bucket = deque()
                self._hits[key] = bucket
            self._windows[key] = window_seconds
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket and len(self._hits) >= self._max_keys:
                self._hits.pop(key, None)
                bucket = deque()
                self._hits[key] = bucket
            if len(bucket) >= max_calls:
                retry_after = max(1, int(bucket[0] + window_seconds - now) + 1)
                return False, retry_after
            bucket.append(now)
            return True, 0


class RedisSlidingWindowLimiter:
    """Distributed atomic sliding-window rate limiter backed by Redis ZSET + Lua."""

    def __init__(self, redis: Any) -> None:
        self._redis = redis
        self._script = redis.register_script(_REDIS_SLIDING_WINDOW_LUA)

    async def check(self, key: str, max_calls: int, window_seconds: int) -> tuple[bool, int]:
        now_ms = int(time.time() * 1000)
        window_ms = max(1, window_seconds) * 1000
        cutoff_ms = now_ms - window_ms
        member = f"{now_ms}:{secrets.token_hex(4)}"
        res = await self._script(
            keys=[f"ratelimit:{key}"],
            args=[cutoff_ms, now_ms, max_calls, window_ms, member],
        )
        allowed = bool(int(res[0]))
        retry_after = int(res[1]) if not allowed else 0
        return allowed, retry_after
