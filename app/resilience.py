import asyncio
import logging
import time
from dataclasses import dataclass
from typing import AsyncIterator

import httpx

from app.adapters.base import LLMProvider, ProviderResponse

logger = logging.getLogger(__name__)

# Only transport-level failures are retried. Auth errors, bad requests, schema
# errors and provider 4xx responses may be non-idempotent or billable, so they
# are surfaced immediately instead of being replayed against another provider.
RETRYABLE_ERRORS = (
    httpx.TimeoutException,
    httpx.TransportError,
    asyncio.TimeoutError,
    ConnectionError,
    OSError,
)


class CircuitOpen(Exception):
    """Raised when a provider is skipped because its breaker is open."""


class ProviderUnavailable(Exception):
    def __init__(self, attempted: list[str]) -> None:
        self.attempted = attempted
        super().__init__(f"all providers unavailable: {', '.join(attempted) or 'none attempted'}")


@dataclass
class StreamSelection:
    """A streaming provider choice after the first chunk has been received."""

    provider: str
    chunks: AsyncIterator[str]
    retried: list[str]
    used_fallback: bool


async def _prepend(first: str, rest: AsyncIterator[str]) -> AsyncIterator[str]:
    yield first
    async for chunk in rest:
        yield chunk


async def _empty_stream() -> AsyncIterator[str]:
    if False:  # pragma: no cover - makes this an async generator
        yield ""


async def _close_stream(stream: AsyncIterator[str] | None) -> None:
    closer = getattr(stream, "aclose", None)
    if closer is None:
        return
    try:
        await closer()
    except Exception:  # best-effort cleanup on a failed first chunk
        pass


class CircuitBreaker:
    """Per-provider breaker with closed / open / half-open states."""

    def __init__(
        self,
        failure_threshold: int = 3,
        recovery_seconds: float = 30.0,
        clock=time.monotonic,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.recovery_seconds = recovery_seconds
        self.clock = clock
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self._half_open_inflight = 0

    def allow(self) -> bool:
        now = self.clock()
        if self.state == "open":
            if now - self.opened_at < self.recovery_seconds:
                return False
            self.state = "half_open"
            self._half_open_inflight = 0
        if self.state == "half_open":
            if self._half_open_inflight >= 1:
                return False
            self._half_open_inflight += 1
        return True

    def record_success(self) -> None:
        self.state = "closed"
        self.failures = 0
        self._half_open_inflight = 0

    def record_failure(self) -> None:
        self.failures += 1
        if self._half_open_inflight:
            self._half_open_inflight -= 1
        if self.state == "half_open" or self.failures >= self.failure_threshold:
            self.state = "open"
            self.opened_at = self.clock()

    def release(self) -> None:
        if self.state == "half_open" and self._half_open_inflight:
            self._half_open_inflight -= 1


class ProviderFailover:
    """Try the selected provider, then eligible fallbacks, with a breaker."""

    def __init__(
        self,
        providers: dict[str, LLMProvider],
        breakers: dict[str, CircuitBreaker],
        order: tuple[str, ...] = ("openai", "anthropic", "sarvam", "ollama"),
        max_attempts: int = 2,
        backoff_seconds: float = 0.0,
        sleep=asyncio.sleep,
    ) -> None:
        self.providers = providers
        self.breakers = breakers
        self.order = order
        self.max_attempts = max_attempts
        self.backoff_seconds = backoff_seconds
        self.sleep = sleep

    def candidates(self, preferred: str, allow_fallback: bool = True) -> list[str]:
        if not allow_fallback:
            return [preferred] if preferred in self.providers else []
        ordered = [preferred] + [p for p in self.order if p != preferred]
        return [p for p in ordered if p in self.providers][: self.max_attempts]

    async def complete(
        self,
        prompt: str,
        model: str,
        temperature: float,
        max_tokens: int,
        preferred: str,
        allow_fallback: bool = True,
    ) -> tuple[str, ProviderResponse, list[str], bool]:
        """Return (provider, response, retried_providers, used_fallback)."""
        attempted: list[str] = []
        last_error: Exception | None = None
        candidates = self.candidates(preferred, allow_fallback)

        for index, provider in enumerate(candidates):
            breaker = self.breakers.get(provider)
            if breaker is not None and not breaker.allow():
                logger.info("circuit open for %s; skipping", provider)
                continue
            try:
                response = await self.providers[provider].complete(
                    prompt=prompt,
                    model=model,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
            except RETRYABLE_ERRORS as exc:
                attempted.append(provider)
                last_error = exc
                if breaker is not None:
                    breaker.record_failure()
                logger.warning("provider %s failed transport-level: %s", provider, exc)
                if index + 1 < len(candidates) and self.backoff_seconds:
                    await self.sleep(self.backoff_seconds)
                continue
            except BaseException:
                if breaker is not None:
                    breaker.release()
                raise
            else:
                if breaker is not None:
                    breaker.record_success()
                return provider, response, attempted, index > 0

        raise ProviderUnavailable(attempted) from last_error

    async def stream(
        self,
        prompt: str,
        model: str,
        temperature: float,
        max_tokens: int,
        preferred: str,
        allow_fallback: bool = True,
    ) -> StreamSelection:
        """Choose a streaming provider after successfully pulling one chunk.

        Failover is only possible before the first chunk: once content has been
        emitted to the client, replaying it from another provider would
        duplicate output.
        """
        attempted: list[str] = []
        last_error: Exception | None = None
        candidates = self.candidates(preferred, allow_fallback)

        for index, provider in enumerate(candidates):
            breaker = self.breakers.get(provider)
            if breaker is not None and not breaker.allow():
                logger.info("circuit open for %s; skipping stream", provider)
                continue
            stream: AsyncIterator[str] | None = None
            try:
                stream = self.providers[provider].stream(
                    prompt=prompt,
                    model=model,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
                first = await stream.__anext__()
            except StopAsyncIteration:
                if breaker is not None:
                    breaker.record_success()
                return StreamSelection(provider, _empty_stream(), attempted, index > 0)
            except RETRYABLE_ERRORS as exc:
                attempted.append(provider)
                last_error = exc
                if breaker is not None:
                    breaker.record_failure()
                logger.warning("provider %s failed stream transport: %s", provider, exc)
                await _close_stream(stream)
                if index + 1 < len(candidates) and self.backoff_seconds:
                    await self.sleep(self.backoff_seconds)
                continue
            except BaseException:
                if breaker is not None:
                    breaker.release()
                await _close_stream(stream)
                raise
            else:
                if breaker is not None:
                    breaker.record_success()
                return StreamSelection(
                    provider, _prepend(first, stream), attempted, index > 0
                )

        raise ProviderUnavailable(attempted) from last_error
