import hashlib
import json
import time
import uuid
from dataclasses import asdict, dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.embeddings import cosine_similarity

# Higher-risk domains require a nearer match before a cached answer is reused.
# These are local policy choices inspired by category-aware semantic caching in
# arXiv:2603.21354; they are not numbers copied from that paper.
CATEGORY_THRESHOLDS: dict[str, float] = {
    "code": 0.94,
    "medical": 0.95,
    "legal": 0.95,
    "finance": 0.94,
    "general": 0.88,
}

_CATEGORY_MARKERS: dict[str, tuple[str, ...]] = {
    "code": ("def ", "class ", "import ", "function", "bug", "debug", "python", "sql", "api endpoint"),
    "medical": ("diagnosis", "symptom", "medicine", "patient", "clinical", "doctor", "disease"),
    "legal": ("contract", "clause", "liability", "court", "statute", "legal", "compliance"),
    "finance": ("invoice", "revenue", "tax", "budget", "ledger", "payment", "投资", "₹"),
}


def detect_category(text: str) -> str:
    lowered = text.lower()
    for category, markers in _CATEGORY_MARKERS.items():
        if any(marker in lowered for marker in markers):
            return category
    return "general"


@dataclass(frozen=True)
class CacheScope:
    """The full identity of a cached answer.

    A hit is only legal when every field matches: a response generated for one
    tenant, model, system prompt or generation config must never be served to
    another. ``category`` additionally selects a stricter similarity threshold.
    """

    tenant: str = "local"
    provider: str = ""
    model: str = ""
    system_hash: str = ""
    temperature: float = 0.2
    max_tokens: int = 512
    schema_hash: str = ""
    category: str = "general"

    @property
    def digest(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


@dataclass
class CacheLookupResult:
    key: str
    response: str
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    similarity: float


class SemanticCache:
    def __init__(self, redis: Redis, threshold: float, ttl_seconds: int) -> None:
        self.redis = redis
        self.threshold = threshold
        self.ttl_seconds = ttl_seconds

    def _index_key(self, scope: CacheScope) -> str:
        return f"semantic-cache:index:{scope.digest}"

    def threshold_for(self, scope: CacheScope) -> float:
        return max(self.threshold, CATEGORY_THRESHOLDS.get(scope.category, self.threshold))

    async def lookup(
        self, embedding: list[float], scope: CacheScope | None = None
    ) -> CacheLookupResult | None:
        scope = scope or CacheScope()
        index_key = self._index_key(scope)
        threshold = self.threshold_for(scope)
        try:
            keys = await self.redis.smembers(index_key)
        except RedisError:
            return None

        best: CacheLookupResult | None = None
        for raw_key in keys:
            key = raw_key.decode("utf-8") if isinstance(raw_key, bytes) else raw_key
            try:
                data = await self.redis.hgetall(key)
            except RedisError:
                continue
            if not data:
                try:
                    await self.redis.srem(index_key, key)
                except RedisError:
                    pass
                continue
            decoded = self._decode_hash(data)
            # Defence in depth: the hash must agree with the index it lives in.
            if decoded.get("scope") != scope.digest:
                continue
            try:
                similarity = cosine_similarity(embedding, json.loads(decoded["embedding"]))
            except (KeyError, ValueError, TypeError):
                continue
            if similarity < threshold:
                continue
            candidate = CacheLookupResult(
                key=key,
                response=decoded["response"],
                provider=decoded["provider"],
                model=decoded["model"],
                prompt_tokens=int(decoded["prompt_tokens"]),
                completion_tokens=int(decoded["completion_tokens"]),
                similarity=similarity,
            )
            if best is None or candidate.similarity > best.similarity:
                best = candidate
        return best

    async def store(
        self,
        embedding: list[float],
        response: str,
        provider: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        scope: CacheScope | None = None,
    ) -> str:
        scope = scope or CacheScope()
        key = f"semantic-cache:{scope.digest}:{uuid.uuid4().hex}"
        try:
            await self.redis.hset(
                key,
                mapping={
                    "scope": scope.digest,
                    "embedding": json.dumps(embedding),
                    "response": response,
                    "provider": provider,
                    "model": model,
                    "prompt_tokens": str(prompt_tokens),
                    "completion_tokens": str(completion_tokens),
                    "category": scope.category,
                    "created_at": str(int(time.time())),
                },
            )
            await self.redis.expire(key, self.ttl_seconds)
            await self.redis.sadd(self._index_key(scope), key)
        except RedisError:
            return ""
        return key

    def _decode_hash(self, data: dict[bytes, bytes]) -> dict[str, str]:
        return {
            key.decode("utf-8") if isinstance(key, bytes) else key: value.decode("utf-8")
            if isinstance(value, bytes)
            else value
            for key, value in data.items()
        }
