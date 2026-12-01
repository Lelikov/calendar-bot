import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.controllers.cache import CacheController
from app.controllers.locks import LockTimeoutError, hold_booking_locks, hold_lock
from tests.fakes import FakeCache


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def test_acquire_lock_uses_nx_ex_and_returns_token() -> None:
    client = MagicMock()
    client.set = AsyncMock(return_value=True)

    token = await CacheController(client).acquire_lock(key="k", ttl_seconds=30)

    assert token
    client.set.assert_awaited_once_with("k", token, nx=True, ex=30)


async def test_acquire_lock_returns_none_when_held() -> None:
    client = MagicMock()
    client.set = AsyncMock(return_value=None)

    assert await CacheController(client).acquire_lock(key="k", ttl_seconds=30) is None


async def test_release_lock_runs_compare_and_delete_script() -> None:
    client = MagicMock()
    client.eval = AsyncMock(return_value=1)

    await CacheController(client).release_lock(key="k", token="t")  # noqa: S106

    args = client.eval.await_args.args
    assert 'redis.call("get", KEYS[1]) == ARGV[1]' in args[0]
    assert args[1:] == (1, "k", "t")


async def test_release_lock_keeps_foreign_lock() -> None:
    clock = Clock()
    cache = FakeCache(clock=clock)

    token_a = await cache.acquire_lock(key="k", ttl_seconds=10)
    clock.now = 11
    token_b = await cache.acquire_lock(key="k", ttl_seconds=10)
    await cache.release_lock(key="k", token=token_a)

    assert token_b
    assert await cache.get("k") == token_b


async def test_hold_lock_waits_then_times_out() -> None:
    cache = FakeCache()
    await cache.acquire_lock(key="k", ttl_seconds=100)

    with pytest.raises(LockTimeoutError):
        async with hold_lock(cache, key="k", ttl_seconds=1):
            pytest.fail("lock must not be acquired")


async def test_hold_lock_releases_on_exit() -> None:
    cache = FakeCache()

    async with hold_lock(cache, key="k", ttl_seconds=5):
        assert await cache.get("k")

    assert await cache.get("k") is None


async def test_hold_booking_locks_orders_keys() -> None:
    cache = FakeCache()

    async with hold_booking_locks(cache, booking_uids=["b", "a", "b"]):
        assert cache.acquired == ["zoom:booking:a", "zoom:booking:b"]

    assert sorted(cache.released) == ["zoom:booking:a", "zoom:booking:b"]
    assert await cache.get("zoom:booking:a") is None
    assert await cache.get("zoom:booking:b") is None


async def test_extend_lock_runs_compare_and_expire_script() -> None:
    client = MagicMock()
    client.eval = AsyncMock(return_value=1)

    assert await CacheController(client).extend_lock(key="k", token="t", ttl_seconds=30)  # noqa: S106

    args = client.eval.await_args.args
    assert 'redis.call("expire", KEYS[1], ARGV[2])' in args[0]
    assert args[1:] == (1, "k", "t", 30)


async def test_extend_lock_keeps_foreign_lock() -> None:
    clock = Clock()
    cache = FakeCache(clock=clock)
    token_a = await cache.acquire_lock(key="k", ttl_seconds=10)
    clock.now = 11
    token_b = await cache.acquire_lock(key="k", ttl_seconds=10)

    assert token_a
    assert not await cache.extend_lock(key="k", token=token_a, ttl_seconds=10)
    clock.now = 20
    assert await cache.get("k") == token_b


async def test_hold_lock_prolongs_lock_while_held() -> None:
    clock = Clock()
    cache = FakeCache(clock=clock)

    async with hold_lock(cache, key="k", ttl_seconds=1):
        clock.now = 0.9
        await asyncio.sleep(0.5)
        # Without the keep-alive the lock would have expired at 1.0.
        clock.now = 1.5
        assert await cache.get("k")

    assert await cache.get("k") is None
