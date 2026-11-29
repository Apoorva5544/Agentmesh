"""Provider failover and circuit-breaker behaviour."""

import asyncio

import httpx
import pytest

from app.adapters.base import ProviderResponse
from app.resilience import CircuitBreaker, ProviderFailover, ProviderUnavailable


class ScriptedProvider:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = 0

    async def complete(self, prompt, model, temperature, max_tokens):
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def make_failover(providers, breakers=None, max_attempts=2):
    return ProviderFailover(
        providers,
        breakers or {name: CircuitBreaker(failure_threshold=99) for name in providers},
        max_attempts=max_attempts,
    )


async def call(failover, preferred="openai", allow_fallback=True):
    return await failover.complete(
        prompt="hello",
        model="gpt-4o-mini",
        temperature=0.2,
        max_tokens=16,
        preferred=preferred,
        allow_fallback=allow_fallback,
    )


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("connection refused"),
        httpx.ReadTimeout("read timeout"),
        asyncio.TimeoutError(),
    ],
)
async def test_transport_error_retries_next_provider(error) -> None:
    primary = ScriptedProvider(error)
    fallback = ScriptedProvider(ProviderResponse("from fallback", 3))
    failover = make_failover({"openai": primary, "anthropic": fallback})

    provider, response, attempted, used_fallback = await call(failover)

    assert provider == "anthropic"
    assert response.content == "from fallback"
    assert attempted == ["openai"]
    assert used_fallback is True
    assert primary.calls == 1
    assert fallback.calls == 1


async def test_all_providers_exhausted_raises_structured_error() -> None:
    providers = {
        "openai": ScriptedProvider(httpx.ConnectError("down")),
        "anthropic": ScriptedProvider(httpx.ReadTimeout("slow")),
    }
    failover = make_failover(providers)

    with pytest.raises(ProviderUnavailable) as exc:
        await call(failover)

    assert exc.value.attempted == ["openai", "anthropic"]
    assert all(provider.calls == 1 for provider in providers.values())


async def test_non_retryable_error_is_not_replayed() -> None:
    primary = ScriptedProvider(ValueError("invalid API key"))
    fallback = ScriptedProvider(ProviderResponse("should not be called", 1))
    failover = make_failover({"openai": primary, "anthropic": fallback})

    with pytest.raises(ValueError, match="invalid API key"):
        await call(failover)

    assert primary.calls == 1
    assert fallback.calls == 0


async def test_explicit_provider_pin_disables_fallback() -> None:
    primary = ScriptedProvider(httpx.ConnectError("down"))
    fallback = ScriptedProvider(ProviderResponse("should not be called", 1))
    failover = make_failover({"openai": primary, "anthropic": fallback})

    assert failover.candidates("openai", allow_fallback=False) == ["openai"]
    with pytest.raises(ProviderUnavailable) as exc:
        await call(failover, allow_fallback=False)

    assert exc.value.attempted == ["openai"]
    assert fallback.calls == 0


async def test_breaker_opens_after_threshold_and_skips_provider() -> None:
    provider = ScriptedProvider(httpx.ConnectError("down"))
    breaker = CircuitBreaker(failure_threshold=2, recovery_seconds=30)
    failover = make_failover({"openai": provider}, {"openai": breaker}, max_attempts=1)

    with pytest.raises(ProviderUnavailable):
        await call(failover, allow_fallback=False)
    with pytest.raises(ProviderUnavailable):
        await call(failover, allow_fallback=False)

    assert breaker.state == "open"
    with pytest.raises(ProviderUnavailable) as exc:
        await call(failover, allow_fallback=False)

    assert provider.calls == 2  # the third call was skipped
    assert exc.value.attempted == []


async def test_breaker_half_open_allows_one_probe_then_recovers() -> None:
    class Clock:
        now = 0.0

        def __call__(self):
            return self.now

    clock = Clock()
    breaker = CircuitBreaker(failure_threshold=1, recovery_seconds=5, clock=clock)

    assert breaker.allow() is True
    breaker.record_failure()
    assert breaker.state == "open"
    assert breaker.allow() is False

    clock.now = 5.0
    assert breaker.allow() is True  # half-open probe
    assert breaker.allow() is False  # only one probe at a time
    breaker.record_success()

    assert breaker.state == "closed"
    assert breaker.failures == 0
