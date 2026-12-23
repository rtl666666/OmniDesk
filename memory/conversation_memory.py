"""Bounded recent turns. Optional Redis, no auto-profiling."""

import json
import os
import time
from collections import OrderedDict

import redis.asyncio as redis
from redis.exceptions import RedisError


class History:
    def __init__(self):
        self.client = (
            redis.from_url(os.environ["REDIS_URL"], socket_timeout=0.5, socket_connect_timeout=0.5)
            if os.getenv("REDIS_URL")
            else None
        )
        if os.getenv("SHOP_REDIS"):
            self.client = redis.Redis(
                host=os.environ["SHOP_REDIS"],
                password=os.environ["REDIS_PASSWORD"],
                socket_timeout=1,
                socket_connect_timeout=1,
            )
        self.local = OrderedDict()

    async def load(self, actor, conv):
        key = "shop:" + actor.namespace + ":" + conv
        if self.client:
            try:
                return json.loads(await self.client.get(key) or "[]")
            except (RedisError, ValueError):
                from core.runtime import event
                event("redis_fallback")
        expiry, value = self.local.get(key, (0, []))
        return value if expiry > time.time() else []

    async def save(self, actor, conv, turns):
        key = "shop:" + actor.namespace + ":" + conv
        turns = turns[-12:]
        if self.client:
            try:
                await self.client.set(key, json.dumps(turns), ex=86400)
            except (RedisError, ValueError):
                from core.runtime import event
                event("redis_fallback")
        self.local[key] = (time.time() + 86400, turns)
        if len(self.local) > 1024:
            self.local.popitem(last=False)

    async def close(self):
        if self.client:
            await self.client.aclose()
