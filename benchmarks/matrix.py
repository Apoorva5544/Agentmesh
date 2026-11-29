"""Reproducible local control-plane benchmark for AgentMesh.

This measures gateway overhead with an in-process fake provider and fakeredis.
It does NOT measure real model latency, network latency or production
throughput. Use it to catch gateway regressions, not to claim provider speed.

    .venv/bin/python benchmarks/matrix.py --iterations 200 --concurrency 50
"""

import argparse
import asyncio
import csv
import logging
import statistics
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fakeredis.aioredis as fakeaioredis
import httpx

from app.adapters.base import ProviderResponse
from app.budgets import BudgetVerdict
from app.cache import SemanticCache
from app.compression import PromptCompressor
from app.embeddings import HashEmbeddingProvider
from app.gateway import ChatGateway
from app.resilience import CircuitBreaker, ProviderFailover
from app.router import ModelRouter
from app.schemas import ChatCompletionRequest, ChatMessage

RESULTS_PATH = Path(__file__).with_name("results.csv")
PROMPT = "Summarize this support ticket in one sentence."


class BenchBudget:
    async def evaluate(self, agent_id):
        return BudgetVerdict(status="ok")

    async def reserve(self, agent_id, estimated_cost_inr, reservation_id):
        return True


class BenchDB:
    def __init__(self):
        self.steps = 0
        self.usage = 0

    async def create_run(self, run_id, agent_id):
        pass

    async def add_trace_step(self, run_id, step):
        self.steps += 1

    async def record_usage(self, event, reservation_id=None):
        self.usage += 1

    async def release_reservation(self, reservation_id):
        pass

    async def update_run_totals(self, run_id):
        pass


class BenchProvider:
    def __init__(self, content="Short summary.", error=None):
        self.content = content
        self.error = error
        self.calls = 0

    async def complete(self, prompt, model, temperature, max_tokens):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return ProviderResponse(content=self.content, completion_tokens=8)


def make_container(primary_error=None):
    providers = {
        "ollama": BenchProvider(error=primary_error),
        "openai": BenchProvider(content="Fallback summary."),
    }
    breakers = {name: CircuitBreaker(failure_threshold=999) for name in providers}
    redis = fakeaioredis.FakeRedis()
    return SimpleNamespace(
        budgets=BenchBudget(),
        db=BenchDB(),
        router=ModelRouter("ollama", "llama3.1"),
        compressor=PromptCompressor(token_budget=4000),
        embeddings=HashEmbeddingProvider(dimensions=64),
        providers=providers,
        cache=SemanticCache(redis, threshold=0.88, ttl_seconds=3600),
        failover=ProviderFailover(providers, breakers, max_attempts=2),
    )


def make_payload(use_cache: bool, stream: bool = False) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        messages=[ChatMessage(role="user", content=PROMPT)],
        use_cache=use_cache,
        compress_prompt=False,
        stream=stream,
    )


async def timed_complete(gateway, identity, payload, scenario, rows):
    started = time.perf_counter_ns()
    result = await gateway.complete(payload, identity)
    latency_ms = (time.perf_counter_ns() - started) / 1_000_000
    rows.append(
        {
            "scenario": scenario,
            "latency_ms": round(latency_ms, 4),
            "cache_hit": result["cache_hit"],
            "provider": result["provider"],
            "completion_tokens": result["completion_tokens"],
            "estimated_cost_inr": round(result["estimated_cost_inr"], 6),
            "estimated_cost_saved_inr": round(result["estimated_cost_saved_inr"], 6),
        }
    )
    return result


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = min(len(ordered) - 1, max(0, int(len(ordered) * fraction)))
    return ordered[index]


async def run(args) -> list[dict]:
    rows: list[dict] = []

    # Cache disabled: every request reaches the fake provider.
    container = make_container()
    gateway = ChatGateway(container)
    for index in range(args.iterations):
        await timed_complete(
            gateway, f"cache-off-{index}", make_payload(False), "cache_off", rows
        )

    # Cache enabled but unique identity: lookup miss, provider call, store.
    container = make_container()
    gateway = ChatGateway(container)
    for index in range(args.iterations):
        await timed_complete(
            gateway, f"cache-miss-{index}", make_payload(True), "cache_miss", rows
        )

    # Seed one entry, then measure repeated hits from the same identity.
    container = make_container()
    gateway = ChatGateway(container)
    await gateway.complete(make_payload(True), "cache-hit-seed")
    for index in range(args.iterations):
        await timed_complete(gateway, "cache-hit-seed", make_payload(True), "cache_hit", rows)

    # Transport failure on the primary provider triggers one fallback.
    container = make_container(primary_error=httpx.ConnectError("fake provider down"))
    gateway = ChatGateway(container)
    for index in range(args.iterations):
        await timed_complete(
            gateway, f"failover-{index}", make_payload(False), "provider_failure", rows
        )

    # Concurrent cache hits from one identity.
    container = make_container()
    gateway = ChatGateway(container)
    await gateway.complete(make_payload(True), "concurrent-seed")
    await asyncio.gather(
        *(
            timed_complete(
                gateway, "concurrent-seed", make_payload(True), "concurrent_hit", rows
            )
            for _ in range(args.concurrency)
        )
    )
    return rows


def write_csv(rows: list[dict]) -> None:
    fieldnames = [
        "scenario",
        "latency_ms",
        "cache_hit",
        "provider",
        "completion_tokens",
        "estimated_cost_inr",
        "estimated_cost_saved_inr",
    ]
    with RESULTS_PATH.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def print_summary(rows: list[dict]) -> None:
    scenarios: dict[str, list[float]] = {}
    for row in rows:
        scenarios.setdefault(row["scenario"], []).append(float(row["latency_ms"]))
    print(f"{'scenario':<18} {'n':>5} {'mean ms':>9} {'p50 ms':>9} {'p95 ms':>9}")
    for name, values in scenarios.items():
        print(
            f"{name:<18} {len(values):>5} {statistics.fmean(values):>9.3f} "
            f"{percentile(values, 0.50):>9.3f} {percentile(values, 0.95):>9.3f}"
        )
    print(f"\nRaw samples: {RESULTS_PATH}")


def main() -> None:
    logging.disable(logging.WARNING)  # expected failover warnings would swamp output
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=50)
    args = parser.parse_args()
    rows = asyncio.run(run(args))
    write_csv(rows)
    print_summary(rows)


if __name__ == "__main__":
    main()
