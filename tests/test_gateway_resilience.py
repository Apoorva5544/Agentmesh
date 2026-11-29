"""Gateway wiring tests for scoped cache, failover and budget reservations."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from app.adapters.base import ProviderResponse
from app.budgets import BudgetVerdict
from app.compression import PromptCompressor
from app.embeddings import HashEmbeddingProvider
from app.gateway import BudgetBlocked, ChatGateway
from app.resilience import CircuitBreaker, ProviderFailover
from app.router import ModelRouter
from app.schemas import ChatCompletionRequest, ChatMessage
from app.sse import GatewayStreamError


class FakeBudget:
    def __init__(self, reserve_allowed=True):
        self.reserve_allowed = reserve_allowed
        self.reservations = []

    async def evaluate(self, agent_id, key_id=None):
        return BudgetVerdict(status="ok")

    async def reserve(self, agent_id, estimated_cost_inr, reservation_id, key_id=None):
        self.reservations.append((agent_id, estimated_cost_inr, reservation_id, key_id))
        return self.reserve_allowed


class FakeDB:
    def __init__(self):
        self.steps = []
        self.usage = []
        self.released = []
        self.totals_updated = 0

    async def create_run(self, run_id, agent_id):
        pass

    async def add_trace_step(self, run_id, step):
        self.steps.append(step)

    async def record_usage(self, event, reservation_id=None):
        self.usage.append((event, reservation_id))

    async def release_reservation(self, reservation_id):
        self.released.append(reservation_id)

    async def update_run_totals(self, run_id):
        self.totals_updated += 1


class FakeProvider:
    def __init__(self, content="answer", error=None, chunks=None):
        self.content = content
        self.error = error
        self.chunks = chunks or []
        self.calls = 0

    async def complete(self, prompt, model, temperature, max_tokens):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return ProviderResponse(content=self.content, completion_tokens=3)

    async def stream(self, prompt, model, temperature, max_tokens):
        self.calls += 1
        if self.error is not None:
            raise self.error
        for chunk in self.chunks:
            yield chunk


class FakeCache:
    def __init__(self):
        self.lookups = []
        self.stores = []

    async def lookup(self, embedding, scope=None):
        self.lookups.append(scope)
        return None

    async def store(self, **kwargs):
        self.stores.append(kwargs)


def make_container(providers, reserve_allowed=True):
    breakers = {name: CircuitBreaker(failure_threshold=99) for name in providers}
    return SimpleNamespace(
        budgets=FakeBudget(reserve_allowed=reserve_allowed),
        db=FakeDB(),
        router=ModelRouter("ollama", "llama3.1"),
        compressor=PromptCompressor(token_budget=4000),
        embeddings=HashEmbeddingProvider(dimensions=64),
        providers=providers,
        cache=FakeCache(),
        failover=ProviderFailover(providers, breakers, max_attempts=2),
    )


def request(content="hello", **kwargs):
    return ChatCompletionRequest(
        messages=[ChatMessage(role="user", content=content)], **kwargs
    )


async def test_auto_route_fails_over_and_records_scoped_cache() -> None:
    primary = FakeProvider(error=httpx.ConnectError("down"))
    fallback = FakeProvider("from fallback")
    container = make_container({"ollama": primary, "openai": fallback})

    result = await ChatGateway(container).complete(request(), identity="tenant-a")

    assert result["provider"] == "openai"
    assert result["model"] == "gpt-4o-mini"
    assert result["content"] == "from fallback"
    assert primary.calls == 1
    assert fallback.calls == 1
    assert container.db.steps[0]["retried"] is True
    assert container.cache.lookups[0].tenant == "tenant-a"
    assert container.cache.stores[0]["scope"].tenant == "tenant-a"
    assert container.cache.stores[0]["scope"].provider == "openai"
    assert container.db.usage[0][1] is not None


async def test_virtual_key_identity_propagates_to_budget_and_ledger() -> None:
    container = make_container({"ollama": FakeProvider()})

    await ChatGateway(container).complete(request(), identity="key-42")

    assert container.budgets.reservations[0][3] == 42
    assert container.db.usage[0][0]["key_id"] == 42
    assert container.cache.stores[0]["scope"].tenant == "key-42"


async def test_all_providers_unavailable_returns_structured_503_and_releases() -> None:
    providers = {
        "ollama": FakeProvider(error=httpx.ConnectError("down")),
        "openai": FakeProvider(error=httpx.ReadTimeout("slow")),
    }
    container = make_container(providers)

    with pytest.raises(HTTPException) as exc:
        await ChatGateway(container).complete(request())

    assert exc.value.status_code == 503
    assert exc.value.detail == {
        "error": "all_providers_unavailable",
        "attempted": ["ollama", "openai"],
    }
    assert container.db.released == [container.budgets.reservations[0][2]]
    assert container.db.usage == []


async def test_reservation_failure_blocks_before_provider_call() -> None:
    provider = FakeProvider()
    container = make_container({"ollama": provider}, reserve_allowed=False)

    with pytest.raises(BudgetBlocked):
        await ChatGateway(container).complete(request())

    assert provider.calls == 0
    assert container.db.released == []
    assert container.db.usage == []


async def test_explicit_provider_pin_does_not_fail_over() -> None:
    pinned = FakeProvider(error=httpx.ConnectError("down"))
    fallback = FakeProvider("should not be called")
    container = make_container({"ollama": pinned, "openai": fallback})

    with pytest.raises(HTTPException) as exc:
        await ChatGateway(container).complete(request(provider="ollama"))

    assert exc.value.detail["error"] == "all_providers_unavailable"
    assert exc.value.detail["attempted"] == ["ollama"]
    assert fallback.calls == 0


async def test_cache_scope_includes_identity_and_generation_config() -> None:
    payload = request()
    scope = ChatGateway._cache_scope(payload, "openai", "gpt-4o-mini", "tenant-a", "hello")
    other_tenant = ChatGateway._cache_scope(
        payload, "openai", "gpt-4o-mini", "tenant-b", "hello"
    )
    other_temp = ChatGateway._cache_scope(
        payload.model_copy(update={"temperature": 0.9}),
        "openai",
        "gpt-4o-mini",
        "tenant-a",
        "hello",
    )

    assert scope.digest != other_tenant.digest
    assert scope.digest != other_temp.digest


async def test_stream_virtual_key_identity_propagates_to_reservation() -> None:
    container = make_container({"ollama": FakeProvider(chunks=["a", "b"])})

    chunks = [
        chunk
        async for chunk in ChatGateway(container).stream(
            request(stream=True), identity="key-7"
        )
    ]

    assert chunks == ["a", "b"]
    assert container.budgets.reservations[0][3] == 7
    assert container.db.usage[0][0]["key_id"] == 7


async def test_stream_fails_over_and_releases_reservation_on_completion() -> None:
    primary = FakeProvider(error=httpx.ConnectError("down"))
    fallback = FakeProvider(chunks=["hel", "lo"])
    container = make_container({"ollama": primary, "openai": fallback})

    chunks = [
        chunk
        async for chunk in ChatGateway(container).stream(
            request(stream=True), identity="tenant-b"
        )
    ]

    assert chunks == ["hel", "lo"]
    assert container.db.steps[0]["provider"] == "openai"
    assert container.db.steps[0]["retried"] is True
    assert container.db.usage[0][1] is not None
    assert container.cache.stores[0]["scope"].tenant == "tenant-b"


async def test_stream_all_providers_unavailable_releases_reservation() -> None:
    providers = {
        "ollama": FakeProvider(error=httpx.ConnectError("down")),
        "openai": FakeProvider(error=httpx.ReadTimeout("slow")),
    }
    container = make_container(providers)

    with pytest.raises(GatewayStreamError, match="all providers unavailable"):
        async for _ in ChatGateway(container).stream(request(stream=True)):
            pass

    assert len(container.db.released) == 1
    assert container.db.usage == []


async def test_stream_client_disconnect_releases_reservation() -> None:
    class HangingProvider:
        async def stream(self, prompt, model, temperature, max_tokens):
            yield "partial"
            await asyncio.Event().wait()

    container = make_container({"ollama": HangingProvider()})
    stream = ChatGateway(container).stream(request(stream=True, provider="ollama"))

    assert await stream.__anext__() == "partial"
    pending = asyncio.create_task(stream.__anext__())
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    assert len(container.db.released) == 1
    assert container.db.usage == []
