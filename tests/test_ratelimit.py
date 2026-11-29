"""Atomic Redis token-bucket rate-limit tests (real Lua on fakeredis)."""

import asyncio

import fakeredis.aioredis as fakeaioredis
import pytest
from redis.exceptions import RedisError

from app.ratelimit import RateLimitExceeded, TokenBucketLimiter


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def make_limiter(redis=None, rpm=60, burst=3, fail_open=True, clock=None):
    return TokenBucketLimiter(
        redis or fakeaioredis.FakeRedis(),
        requests_per_minute=rpm,
        burst=burst,
        fail_open=fail_open,
        clock=clock or Clock(),
    )


async def test_bucket_enforces_capacity() -> None:
    limiter = make_limiter(burst=3)
    assert [await limiter.check("key-a") for _ in range(4)] == [True, True, True, False]


async def test_bucket_refills_with_time() -> None:
    clock = Clock()
    limiter = make_limiter(rpm=60, burst=1, clock=clock)  # 1 token/second
    assert await limiter.check("key") is True
    assert await limiter.check("key") is False
    clock.now += 1.5
    assert await limiter.check("key") is True


async def test_concurrent_requests_cannot_double_spend() -> None:
    redis = fakeaioredis.FakeRedis()
    limiter = make_limiter(redis=redis, rpm=60, burst=10)
    results = await asyncio.gather(*(limiter.check("tenant") for _ in range(100)))
    assert sum(results) == 10


async def test_two_gateway_instances_share_the_bucket() -> None:
    redis = fakeaioredis.FakeRedis()
    first = make_limiter(redis=redis, burst=2)
    second = make_limiter(redis=redis, burst=2)
    assert await first.check("tenant") is True
    assert await second.check("tenant") is True
    assert await first.check("tenant") is False


async def test_keys_are_isolated() -> None:
    limiter = make_limiter(burst=1)
    assert await limiter.check("tenant-a") is True
    assert await limiter.check("tenant-b") is True
    assert await limiter.check("tenant-a") is False


async def test_enforce_raises_structured_error() -> None:
    limiter = make_limiter(burst=1)
    await limiter.enforce("tenant")
    with pytest.raises(RateLimitExceeded) as exc:
        await limiter.enforce("tenant")
    assert exc.value.retry_after == pytest.approx(1.0)


class BrokenRedis:
    async def eval(self, *args, **kwargs):
        raise RedisError("redis down")


async def test_redis_failure_fail_open() -> None:
    limiter = make_limiter(redis=BrokenRedis(), fail_open=True)
    assert await limiter.check("tenant") is True


async def test_redis_failure_fail_closed() -> None:
    limiter = make_limiter(redis=BrokenRedis(), fail_open=False)
    assert await limiter.check("tenant") is False


def _client_and_router():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import app.routers.chat as chat_router

    app = FastAPI()
    app.include_router(chat_router.router)
    return TestClient(app), chat_router


def test_chat_route_returns_429_when_limiter_rejects(monkeypatch) -> None:
    client, chat_router = _client_and_router()

    async def require_tenant(request):
        return "tenant-a"

    async def reject(identity):
        raise RateLimitExceeded(identity, retry_after=1.25)

    monkeypatch.setattr(chat_router.container.auth, "require_tenant", require_tenant)
    monkeypatch.setattr(chat_router.container.limiter, "enforce", reject)

    response = client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "hello"}]},
    )

    assert response.status_code == 429
    assert response.json()["detail"] == {
        "error": "rate_limited",
        "retry_after_seconds": 1.25,
    }
    assert response.headers["Retry-After"] == "1.25"


def test_chat_route_passes_authenticated_identity_to_gateway(monkeypatch) -> None:
    client, chat_router = _client_and_router()
    seen = {}

    async def require_tenant(request):
        return "tenant-a"

    async def allow(identity):
        seen["limited"] = identity

    async def complete(payload, identity):
        seen["gateway"] = identity
        return {
            "id": "chatcmpl-test",
            "provider": "ollama",
            "model": "llama3.1",
            "content": "ok",
            "cache_hit": False,
            "prompt_tokens": 1,
            "compressed_prompt_tokens": 1,
            "completion_tokens": 1,
            "tokens_saved": 0,
            "routing_reason": "complexity",
            "run_id": "run-test",
            "agent_id": "default",
            "estimated_cost_inr": 0.0,
            "estimated_cost_usd": 0.0,
            "estimated_cost_saved_inr": 0.0,
        }

    monkeypatch.setattr(chat_router.container.auth, "require_tenant", require_tenant)
    monkeypatch.setattr(chat_router.container.limiter, "enforce", allow)
    monkeypatch.setattr(chat_router.gateway, "complete", complete)

    response = client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "hello"}]},
    )

    assert response.status_code == 200
    assert seen == {"limited": "tenant-a", "gateway": "tenant-a"}
