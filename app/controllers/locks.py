import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress

import structlog

from app.interfaces.cache import ICacheController


logger = structlog.get_logger(__name__)

POLL_INTERVAL_SECONDS = 0.2
BOOKING_LOCK_TTL_SECONDS = 120
# The lock is prolonged this many times per TTL, so one missed prolongation does not lose it.
KEEP_ALIVE_PER_TTL = 3


class LockTimeoutError(Exception):
    pass


@asynccontextmanager
async def hold_lock(cache: ICacheController, *, key: str, ttl_seconds: int) -> AsyncIterator[None]:
    """Hold a Redis lock, polling for it up to ttl_seconds; release only with our own token.

    The lock is prolonged while held: Zoom and Shortify calls may together outlast the TTL, and a lock that
    expires mid-work lets a second handler act on the same booking.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ttl_seconds
    token = await cache.acquire_lock(key=key, ttl_seconds=ttl_seconds)
    while token is None:
        if loop.time() >= deadline:
            msg = f"Timed out waiting for lock {key}"
            raise LockTimeoutError(msg)
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
        token = await cache.acquire_lock(key=key, ttl_seconds=ttl_seconds)
    keep_alive = asyncio.create_task(_keep_alive(cache, key=key, token=token, ttl_seconds=ttl_seconds))
    try:
        yield
    finally:
        keep_alive.cancel()
        with suppress(asyncio.CancelledError):
            await keep_alive
        await cache.release_lock(key=key, token=token)


async def _keep_alive(cache: ICacheController, *, key: str, token: str, ttl_seconds: int) -> None:
    while True:
        await asyncio.sleep(ttl_seconds / KEEP_ALIVE_PER_TTL)
        try:
            extended = await cache.extend_lock(key=key, token=token, ttl_seconds=ttl_seconds)
        except Exception:
            logger.exception(f"Could not prolong lock {key}, trying again")
            continue
        if not extended:
            # Writes after this point are stopped by the row version checks, not by the lock.
            logger.error(f"Lock {key} expired while held")
            return


@asynccontextmanager
async def hold_booking_locks(cache: ICacheController, *, booking_uids: list[str]) -> AsyncIterator[None]:
    """Lock several bookings in sorted order, so concurrent callers cannot deadlock."""
    async with AsyncExitStack() as stack:
        for uid in sorted(set(booking_uids)):
            await stack.enter_async_context(
                hold_lock(cache, key=f"zoom:booking:{uid}", ttl_seconds=BOOKING_LOCK_TTL_SECONDS),
            )
        yield
