# Benchmark methodology

## What this measures

`benchmarks/matrix.py` measures the **AgentMesh control plane only**, in
process:

- routing and budget preflight
- PII redaction and embedding
- semantic-cache lookup/store with `fakeredis`
- JSON-schema/usage bookkeeping against in-memory fakes
- provider failover logic with a fake provider

It does **not** measure real OpenAI/Anthropic/Sarvam/Ollama latency, network
round trips, Postgres I/O, or a deployed gateway's throughput. Do not use these
numbers for provider comparisons or customer SLAs.

## How to reproduce

From the repository root:

```bash
.venv/bin/python benchmarks/matrix.py --iterations 200 --concurrency 50
```

The script writes one row per request to `benchmarks/results.csv` and prints
mean, p50 and p95 latency by scenario. Every row records whether it was a cache
hit, which provider answered, token counts and estimated cost.

## Scenarios

| Scenario | What happens |
|---|---|
| `cache_off` | `use_cache=false`; every call reaches the fake provider |
| `cache_miss` | unique identity per call; lookup misses, provider called, result stored |
| `cache_hit` | one seeded entry, then 200 lookups from the same identity |
| `provider_failure` | primary throws `httpx.ConnectError`; one fallback succeeds |
| `concurrent_hit` | 50 simultaneous cache-hit requests from one identity |

## Interpretation

- Differences between `cache_off` and `cache_hit` are gateway/cache overhead,
  not model speed.
- `fakeredis` serialises access in-process, so `concurrent_hit` is a lower
  bound on contention and is not comparable to a Redis server.
- Cost columns use the same `app.costs` estimators as the gateway; they are
  estimates, not invoices.
- The historical Locust numbers in `RESULTS.md` remain labelled indicative and
  are not comparable to this matrix.
