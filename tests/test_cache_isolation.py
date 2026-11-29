"""Cache isolation and category-aware threshold tests."""

import asyncio
import math

import fakeredis.aioredis as fakeaioredis
import pytest
from redis.exceptions import RedisError

from app.cache import CacheScope, SemanticCache, detect_category


def make_cache(threshold=0.88, ttl=60, redis=None):
    return SemanticCache(redis or fakeaioredis.FakeRedis(), threshold=threshold, ttl_seconds=ttl)


async def round_trip(cache, scope, embedding, response="secret answer"):
    key = await cache.store(
        embedding=embedding,
        response=response,
        provider="openai",
        model="gpt-4o-mini",
        prompt_tokens=10,
        completion_tokens=5,
        scope=scope,
    )
    assert key, "cache store failed"
    return await cache.lookup(embedding, scope)


async def test_same_scope_hits() -> None:
    cache = make_cache()
    scope = CacheScope(tenant="tenant-a", provider="openai", model="gpt-4o-mini")
    assert await round_trip(cache, scope, [1.0, 0.0]) is not None


@pytest.mark.parametrize(
    "changed",
    [
        {"tenant": "tenant-b"},
        {"model": "gpt-4o"},
        {"provider": "anthropic"},
        {"system_hash": "other-system"},
        {"temperature": 0.9},
        {"max_tokens": 2048},
        {"schema_hash": "other-schema"},
        {"category": "medical"},
    ],
)
async def test_different_scope_never_hits(changed: dict) -> None:
    cache = make_cache()
    stored_scope = CacheScope(
        tenant="tenant-a", provider="openai", model="gpt-4o-mini", category="general"
    )
    await cache.store(
        embedding=[1.0, 0.0],
        response="tenant-a secret",
        provider="openai",
        model="gpt-4o-mini",
        prompt_tokens=10,
        completion_tokens=5,
        scope=stored_scope,
    )
    lookup_scope = CacheScope(**{**stored_scope.__dict__, **changed})
    assert await cache.lookup([1.0, 0.0], lookup_scope) is None


async def test_domain_specific_threshold_rejects_borderline_match() -> None:
    cache = make_cache(threshold=0.88)
    angle = math.radians(25)  # cosine ~= 0.906
    query = [math.cos(angle), math.sin(angle)]

    general = CacheScope(tenant="a", category="general")
    medical = CacheScope(tenant="a", category="medical")
    assert cache.threshold_for(general) == 0.88
    assert cache.threshold_for(medical) == 0.95

    for scope in (general, medical):
        await cache.store(
            embedding=[1.0, 0.0],
            response="answer",
            provider="ollama",
            model="llama3.1",
            prompt_tokens=5,
            completion_tokens=5,
            scope=scope,
        )
    assert await cache.lookup(query, general) is not None
    assert await cache.lookup(query, medical) is None


async def test_category_detection() -> None:
    assert detect_category("Patient symptoms and clinical diagnosis") == "medical"
    assert detect_category("debug this python function") == "code"
    assert detect_category("review the contract liability clause") == "legal"
    assert detect_category("what is the weather") == "general"


async def test_expired_entry_is_not_returned() -> None:
    redis = fakeaioredis.FakeRedis()
    cache = make_cache(ttl=60, redis=redis)
    scope = CacheScope(tenant="a")
    key = await cache.store([1.0, 0.0], "answer", "openai", "gpt-4o-mini", 1, 1, scope)
    assert await redis.ttl(key) > 0
    await redis.expire(key, 0)  # simulate elapsed TTL
    assert await cache.lookup([1.0, 0.0], scope) is None


async def test_concurrent_misses_then_hits() -> None:
    cache = make_cache()
    scope = CacheScope(tenant="a")
    results = await asyncio.gather(*(cache.lookup([1.0, 0.0], scope) for _ in range(20)))
    assert all(result is None for result in results)
    await cache.store([1.0, 0.0], "answer", "openai", "gpt-4o-mini", 1, 1, scope)
    results = await asyncio.gather(*(cache.lookup([1.0, 0.0], scope) for _ in range(20)))
    assert all(result is not None for result in results)


class BrokenRedis:
    async def smembers(self, key):
        raise RedisError("connection refused")

    async def hgetall(self, key):
        raise RedisError("connection refused")

    async def hset(self, key, mapping=None):
        raise RedisError("connection refused")

    async def expire(self, key, ttl):
        raise RedisError("connection refused")

    async def sadd(self, key, value):
        raise RedisError("connection refused")


async def test_redis_unavailable_degrades_to_no_cache() -> None:
    cache = make_cache(redis=BrokenRedis())
    assert await cache.lookup([1.0, 0.0], CacheScope()) is None
    assert await cache.store([1.0, 0.0], "a", "openai", "gpt-4o", 1, 1) == ""
