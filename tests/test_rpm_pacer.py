"""Peak RPM slots. The in-memory pacer and the Redis one must behave the same (RT-1)."""

import asyncio
import itertools
import os
import time
import uuid
from collections.abc import AsyncIterator

import pytest
from redis.asyncio import Redis

from app.services.rpm_pacer import InMemoryRpmPacer, RedisRpmPacer, RpmPacer


@pytest.fixture(params=["memory", "redis"])
async def pacer(request: pytest.FixtureRequest) -> AsyncIterator[RpmPacer]:
    if request.param == "memory":
        yield InMemoryRpmPacer()
        return
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("needs Redis: scripts/check.py redis tests/test_rpm_pacer.py")
    redis = Redis.from_url(url)
    try:
        yield RedisRpmPacer(redis)
    finally:
        await redis.aclose()


def _key() -> str:
    return f"test:{uuid.uuid4().hex}"


async def test_a_taken_slot_says_how_long_until_the_next_one(pacer: RpmPacer) -> None:
    key = _key()
    assert await pacer.try_acquire(key, 60) == 0
    assert 0.9 < await pacer.try_acquire(key, 60) <= 1.0
    assert await pacer.try_acquire(_key(), 60) == 0  # every key has its own slots


async def test_an_attempt_that_gives_up_costs_no_slot(pacer: RpmPacer) -> None:
    key = _key()
    assert await pacer.try_acquire(key, 600) == 0
    for _ in range(20):
        assert await pacer.try_acquire(key, 600) <= 0.1
    await asyncio.sleep(0.11)
    assert await pacer.try_acquire(key, 600) == 0


async def test_slots_never_exceed_the_peak_rpm(pacer: RpmPacer) -> None:
    key = _key()
    taken: list[float] = []
    started = time.monotonic()
    while time.monotonic() - started < 0.45:
        if await pacer.try_acquire(key, 600) == 0:
            taken.append(time.monotonic())
        await asyncio.sleep(0.005)
    assert 3 <= len(taken) <= 5  # one every 0.1 s
    assert all(later - earlier >= 0.095 for earlier, later in itertools.pairwise(taken))


async def test_the_in_memory_pacer_keeps_a_limited_number_of_keys() -> None:
    pacer = InMemoryRpmPacer(max_keys=2)
    for key in ("a", "b", "c"):
        assert await pacer.try_acquire(key, 1) == 0
    assert await pacer.try_acquire("c", 1) > 0
    assert await pacer.try_acquire("a", 1) == 0  # the oldest one made room
