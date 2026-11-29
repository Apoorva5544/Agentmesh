import hashlib
import logging
import math
import time

from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

# Atomic token-bucket update: read, refill, charge and write happen inside one
# Redis script, so concurrent gateway instances cannot both spend the same token.
TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local burst = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local ttl = tonumber(ARGV[5])

local state = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil or ts == nil then
  tokens = burst
  ts = now
end

tokens = math.min(burst, tokens + math.max(0, now - ts) * rate)
local allowed = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
end

redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, ttl)
return {allowed, tokens}
"""


class RateLimitExceeded(Exception):
    def __init__(self, identity: str, retry_after: float) -> None:
        self.identity = identity
        self.retry_after = retry_after
        super().__init__(f"rate limit exceeded for {identity}")


class TokenBucketLimiter:
    def __init__(
        self,
        redis: Redis,
        requests_per_minute: int,
        burst: int | None = None,
        fail_open: bool = True,
        clock=time.monotonic,
    ) -> None:
        if requests_per_minute <= 0:
            raise ValueError("requests_per_minute must be positive")
        self.redis = redis
        self.rate = requests_per_minute / 60.0
        self.burst = float(burst if burst is not None else requests_per_minute)
        self.fail_open = fail_open
        self.clock = clock
        self.ttl = int(math.ceil(self.burst / self.rate)) + 10

    def bucket_key(self, identity: str) -> str:
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
        return f"ratelimit:{digest}"

    async def check(self, identity: str, cost: float = 1.0) -> bool:
        """Charge one request. Returns False when the bucket is exhausted."""
        try:
            result = await self.redis.eval(
                TOKEN_BUCKET_LUA,
                1,
                self.bucket_key(identity),
                self.clock(),
                self.rate,
                self.burst,
                cost,
                self.ttl,
            )
        except RedisError as exc:
            # Deliberate policy: an unavailable rate-limit store must not take
            # the whole gateway down. Rate limiting is best-effort.
            logger.warning("rate-limit store unavailable, fail_open=%s: %s", self.fail_open, exc)
            return self.fail_open
        return bool(int(result[0]))

    async def enforce(self, identity: str, cost: float = 1.0) -> None:
        if not await self.check(identity, cost):
            raise RateLimitExceeded(identity, retry_after=1.0 / self.rate)
