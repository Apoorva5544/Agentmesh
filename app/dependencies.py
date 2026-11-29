from redis.asyncio import Redis

from app.adapters.anthropic_provider import AnthropicProvider
from app.adapters.base import LLMProvider
from app.adapters.ollama_provider import OllamaProvider
from app.adapters.openai_provider import OpenAIProvider
from app.adapters.sarvam_provider import SarvamProvider
from app.auth import AuthService
from app.budgets import CostGuard
from app.cache import SemanticCache
from app.compression import PromptCompressor
from app.config import Settings, get_settings
from app.db import Database
from app.embeddings import HashEmbeddingProvider
from app.mcp.registry import MCPRegistry
from app.ratelimit import TokenBucketLimiter
from app.resilience import CircuitBreaker, ProviderFailover
from app.router import ModelRouter


class Container:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.redis = Redis.from_url(settings.redis_url, decode_responses=False)
        self.db = Database(
            settings.database_url,
            min_size=settings.db_pool_min_size,
            max_size=settings.db_pool_max_size,
        )
        self.cache = SemanticCache(
            self.redis,
            threshold=settings.cache_similarity_threshold,
            ttl_seconds=settings.cache_ttl_seconds,
        )
        self.compressor = PromptCompressor(settings.prompt_token_budget)
        self.embeddings = HashEmbeddingProvider()
        self.router = ModelRouter(
            settings.default_provider,
            settings.default_model,
            sarvam_enabled=bool(settings.sarvam_api_key),
        )
        self.auth = AuthService(self.db, settings)
        self.budgets = CostGuard(self.db)
        self.mcp = MCPRegistry(
            self.db, self.redis, allow_private_endpoints=settings.mcp_allow_private_endpoints
        )
        self.limiter = TokenBucketLimiter(
            self.redis,
            requests_per_minute=settings.rate_limit_rpm,
            burst=settings.rate_limit_burst,
            fail_open=settings.rate_limit_fail_open,
        )
        self.providers: dict[str, LLMProvider] = {
            "openai": OpenAIProvider(settings.openai_api_key),
            "anthropic": AnthropicProvider(settings.anthropic_api_key),
            "sarvam": SarvamProvider(
                settings.sarvam_api_key,
                settings.sarvam_base_url,
                settings.sarvam_default_model,
            ),
            "ollama": OllamaProvider(settings.ollama_base_url),
        }
        self.breakers = {
            name: CircuitBreaker(
                failure_threshold=settings.breaker_failure_threshold,
                recovery_seconds=settings.breaker_recovery_seconds,
            )
            for name in self.providers
        }
        self.failover = ProviderFailover(
            self.providers,
            self.breakers,
            max_attempts=settings.provider_max_attempts,
            backoff_seconds=settings.provider_backoff_seconds,
        )

    async def startup(self) -> None:
        await self.db.init()

    async def shutdown(self) -> None:
        await self.db.close()
        await self.mcp.close()
        await self.redis.aclose()


container = Container(get_settings())