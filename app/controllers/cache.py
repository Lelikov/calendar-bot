import uuid
from typing import Any

from redis.asyncio import Redis

from app.interfaces.cache import ICacheController


# Delete only while the key still holds our token: after the TTL expires someone else may own it.
RELEASE_LOCK_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then return redis.call("del", KEYS[1]) end
return 0
"""
EXTEND_LOCK_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then return redis.call("expire", KEYS[1], ARGV[2]) end
return 0
"""


class CacheController(ICacheController):
    def __init__(self, client: Redis) -> None:
        self.client = client

    async def get(self, key: str) -> Any | None:
        return await self.client.get(key)

    async def set(self, key: str, value: Any, ttl_seconds: int | None = None) -> None:
        await self.client.set(key, value, ex=ttl_seconds)

    async def delete(self, key: str) -> None:
        await self.client.delete(key)

    async def set_if_absent(self, key: str, value: Any, ttl_seconds: int | None = None) -> bool:
        return bool(await self.client.set(key, value, nx=True, ex=ttl_seconds))

    async def acquire_lock(self, *, key: str, ttl_seconds: int) -> str | None:
        token = uuid.uuid4().hex
        acquired = await self.client.set(key, token, nx=True, ex=ttl_seconds)
        return token if acquired else None

    async def extend_lock(self, *, key: str, token: str, ttl_seconds: int) -> bool:
        return bool(await self.client.eval(EXTEND_LOCK_SCRIPT, 1, key, token, ttl_seconds))

    async def release_lock(self, *, key: str, token: str) -> None:
        await self.client.eval(RELEASE_LOCK_SCRIPT, 1, key, token)
