# AgentMesh — LLM Gateway & Agent Control Plane

One OpenAI-compatible endpoint, four provider adapters, and a database-backed
control plane for keys, budgets, traces, and MCP tools.

This README documents **what is actually implemented**, with code and test
evidence recorded in [`docs/CLAIM_AUDIT.md`](docs/CLAIM_AUDIT.md). Anything that
could not be verified locally is labelled as such rather than presented as a
finished feature.

---

## Contents

- [Live demo](#live-demo)
- [Verified status](#verified-status)
- [Architecture and request lifecycle](#architecture-and-request-lifecycle)
- [What it does](#what-it-does)
- [HTTP API](#http-api)
- [Python SDK](#python-sdk)
- [Quick start](#quick-start)
- [Docker and distribution](#docker-and-distribution)
- [Configuration](#configuration)
- [Error semantics](#error-semantics)
- [Testing and CI](#testing-and-ci)
- [Benchmarks](#benchmarks)
- [Project structure](#project-structure)
- [Limitations and scope](#limitations-and-scope)
- [Claim audit](#claim-audit)
- [License](#license)

---

## Live demo

**https://agentmesh-ykug.onrender.com/**

Verified reachable on **2026-11-29** with these unauthenticated responses:

| Request | Result |
|---|---|
| `GET /health` | `200` — `{"status":"ok","database":"ok"}` |
| `GET /` | `200` — landing page |
| `GET /dashboard` | `200` — cost/trace dashboard |
| `GET /docs` | `200` — FastAPI Swagger UI |
| `GET /openapi.json` | `200` — 29 paths / 32 operations |
| `GET /v1/models` | `200` — 5-model catalog |
| `GET /metrics` | `200` — usage summary (204 seeded requests at check time) |
| `GET /demo/status` | `200` — `seeded: true`, 10 runs, 3 agents, 1 MCP server |
| `GET /v1/mcp/health` | `200` — `local_tools` healthy, 2 tools |

Notes you should read before using it:

- Requests without an `Authorization` header returned data, so treat this as an
  **open, shared demo**. Do not send secrets, customer data, or anything you
  would not want another visitor to see.
- The checks above are read-only. **Provider-backed chat was not exercised**, so
  don't assume OpenAI/Anthropic/Sarvam credentials are configured on the host.
- The deployed git commit cannot be determined from outside the service. Startup
  working means the schema migrations ran successfully on that instance.
- A Render instance may need to wake up after inactivity; the first request can
  be slower than subsequent ones.

---

## Verified status

| Area | Status |
|---|---|
| OpenAI-compatible chat, models, embeddings | implemented and tested |
| Anthropic `/v1/messages` | implemented for non-streaming only |
| Virtual keys, per-agent and per-key budgets, hard caps | implemented and tested with real Postgres |
| Atomic Redis rate limiting | implemented and tested |
| Semantic cache with tenant/config isolation | implemented and tested |
| Provider failover + circuit breakers (sync and pre-first-chunk stream) | implemented and tested |
| PII redaction, JSON schema enforcement | implemented and tested |
| MCP registry/invoke/health with endpoint validation | implemented and tested |
| Agent runs with costed traces, dashboard, OTel spans | implemented and tested |
| Four providers (OpenAI, Anthropic, Sarvam, Ollama) | code present; **not** live-verified (needs keys/Ollama) |
| Public demo | live and verified as listed above |
| Docker image | published and pull-verified as [`apoorva010/agentmesh:0.1.0` / `:latest`](https://hub.docker.com/r/apoorva010/agentmesh) (2026-11-29) |
| Performance headlines ("97% faster", "11,842 requests, 0 failures") | withdrawn — see [`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) |
| Acme Insurance case study | hypothetical scenario, not a real customer |

---

## Architecture and request lifecycle

```mermaid
flowchart TB
    subgraph Clients["Clients"]
        SDK["agentmesh Python SDK"]
        OpenAI["OpenAI-compatible clients"]
        Anthropic["Anthropic-compatible clients"]
        Browser["Browser / dashboard"]
    end

    subgraph Gateway["FastAPI gateway (app/)"]
        Auth["Virtual-key auth + Redis token bucket"]
        Budget["Budget evaluate + atomic reservation"]
        Schema["JSON schema prompt + output validation"]
        Route["Language / complexity / explicit routing"]
        Compress["Token-budget prompt compression"]
        PII["PII redaction + local embeddings"]
        Cache["Tenant-isolated semantic cache"]
        Failover["Failover + circuit breakers"]
        Ledger["Trace steps + usage ledger"]
    end

    subgraph Providers["Provider adapters"]
        Adapters["Ollama · OpenAI · Anthropic · Sarvam"]
    end

    subgraph Infra["Dependencies"]
        PG[("PostgreSQL: keys, agents, runs, traces, reservations, alerts")]
        Redis[("Redis: cache, rate limits, MCP limits")]
        OTel[("OpenTelemetry OTLP exporter")]
        MCP["MCP servers (JSON-RPC)"]
    end

    SDK --> Auth
    OpenAI --> Auth
    Anthropic --> Auth
    Auth --> Budget --> Schema --> Route --> Compress --> PII --> Cache --> Failover --> Adapters
    Failover --> Ledger --> PG
    Cache --> Redis
    Auth --> Redis
    Failover --> MCP
    Ledger --> OTel
    Browser --> Auth
```

The non-streaming `/v1/chat/completions` pipeline, in execution order, is:

1. **Authorize** (`app/auth.py`, `app/ratelimit.py`) — admin/local/`key-<id>`
   identity, then one atomic Redis token-bucket charge.
2. **Evaluate budget** (`app/budgets.py`) — agent budget first, then the optional
   per-key hard cap; a blocked key verdict wins and reports `scope: key`.
3. **Create run** and, if requested, enrich the system prompt with the JSON
   schema (`app/json_schema.py`).
4. **Route** (`app/router.py`, `app/language.py`) — Indic language, explicit
   provider/model, or a complexity score.
5. **Compress** the prompt to a token budget if `compress_prompt` is true
   (`app/compression.py`, `app/tokenizer.py`).
6. **Redact PII** and compute deterministic 384-dimension local embeddings
   (`app/guardrails.py`, `app/embeddings.py`).
7. **Look up the semantic cache** with a fully scoped key (`app/cache.py`). A hit
   records a zero-cost usage event and returns immediately.
8. **Reserve estimated spend** in Postgres (`app/db.py`) before the billable
   provider call.
9. **Call the provider** with failover (`app/resilience.py`); on failure release
   the reservation and record an error trace.
10. **Validate JSON output**, store the cache entry, write a trace step, then
    write the usage event and release the reservation in one Postgres
    transaction, and update run totals.

Streaming follows the same setup, but failover is only attempted **before the
first chunk**; replaying after content has been sent would duplicate output.
Reservations are released on success, error, and client cancellation; stale
reservations older than 300 seconds are swept at startup.

---

## What it does

### API compatibility

- OpenAI-style: `/v1/chat/completions`, `/v1/models`, `/v1/embeddings`.
- Anthropic-style: `/v1/messages` (text blocks, `system`, `max_tokens`).
  `stream=true` returns **400** pointing at `/v1/chat/completions`.
- SSE streaming on `/v1/chat/completions` with `chat.completion.chunk` events and
  a `[DONE]` terminator.
- No `/v1/completions`, no Anthropic SSE event mapping, no tool-calling or
  multimodal content parts.

### Routing and reliability

- Request fields `provider` and `model` are honoured; an explicit `provider`
  **pins** that provider and disables failover for that request.
- Without an explicit choice: Indic scripts route to Sarvam-1 when
  `SARVAM_API_KEY` is set; otherwise a token/keyword complexity score selects
  Claude Sonnet, GPT-4o-mini, or the configured default.
- A budget warning switches to the agent's configured `fallback_model`.
  `app/router.py` also defines a `DOWNGRADE_PATHS` table (for example
  `gpt-4o → gpt-4o-mini`), but it is **not wired into the gateway** today.
- `ProviderFailover` tries the preferred provider, then up to
  `PROVIDER_MAX_ATTEMPTS` candidates in order
  `openai → anthropic → sarvam → ollama`.
- Circuit breakers are per-provider with closed/open/half-open states, a failure
  threshold of 3 and a 30-second recovery probe by default.
- **Only transport-level errors are retried** (timeouts, connection errors).
  Auth errors, bad requests, and provider 4xx responses surface immediately.

### Cost intelligence

- Prices are estimates from a static INR table in `app/costs.py` (per 1M tokens),
  with USD derived using `USD_TO_INR_RATE`. Unknown models price at zero — they
  are **not invoices**.
- Every call writes a `usage_events` row with `agent_id`, `key_id`, provider,
  model, route, tokens, compression savings, cache-hit flag, PII redaction
  count, and schema result.
- Monthly caps are enforced for agents and virtual keys. Hard limits use
  `SELECT … FOR UPDATE` reservations so concurrent requests cannot overspend;
  releases happen in the same transaction as the final usage event.
- Alerts at 50% / 80% / 95% are recorded per **agent**. Key-level caps return
  HTTP 402 with `scope: key` and `key_id`.
- Dashboard views break spend down by model, agent, MCP tool, and time period.

### Guardrails and security

| Control | Implementation | Caveat |
|---|---|---|
| Auth | SHA-256 hashed virtual keys with prefix lookup; admin key separate | `ALLOW_NO_AUTH=true` makes everything local/open — set false in production |
| Rate limit | Atomic Lua token bucket per `key-<id>`; 429 + `Retry-After` | Fails open by default when Redis is down (`RATE_LIMIT_FAIL_OPEN=false` to fail closed) |
| PII | Regex masking for Aadhaar, PAN, Indian phone, email, credit card | Regexes only; not a full PII/NER system |
| Structured output | Schema injected into the system prompt, output parsed and validated; 422 on failure | Simple prompt enforcement, not constrained decoding |
| MCP endpoints | Rejects non-http(s), userinfo, loopback/private/link-local/resolved addresses | DNS is resolved once; rebinding after validation is not prevented (`MCP_ALLOW_PRIVATE_ENDPOINTS=true` opts in) |

### Semantic cache

- Scope: unique virtual-key ID, provider, model, system-prompt hash,
  temperature, `max_tokens`, JSON-schema hash, and detected category.
- Category-aware similarity thresholds: code 0.94, medical 0.95, legal 0.95,
  finance 0.94, general 0.88 (the general value is configurable).
- Redis hashes plus a per-scope index set, with TTL (default 24 h). Redis errors
  degrade to a lookup miss rather than failing the request.
- Embeddings are deterministic local token hashes, not an embedding API.
- The published matrix did **not** show a single-client cache-hit speedup; see
  [Benchmarks](#benchmarks).

### MCP gateway

- Admin registration: `POST /v1/mcp/registry` with endpoint, optional
  `auth_type` (`none`/`bearer`/`basic`), `auth_token`, `rate_limit_rpm`,
  `cost_per_call_inr`, `timeout_ms`, `enabled`.
- `POST /v1/mcp/invoke` speaks JSON-RPC 2.0 `tools/list` and `tools/call` over
  Streamable HTTP; one retry on transport failure; per-server Redis minute
  window; cost and latency written to the trace.
- `builtin://local` provides zero-infra `echo` and `now` tools.
- `GET /v1/mcp/health` and `GET /v1/mcp/health/{name}` actively list tools.
- MCP calls are separate from LLM tool calling — models cannot emit tool calls
  through this gateway.

### Agent runs and traces

- `POST /v1/agents/{agent_id}/run` executes up to 50 scripted `llm` and `mcp`
  actions. A later prompt can reference an earlier output with
  `{{ step.N.output }}`.
- Each run gets a `run_id`, status (`completed`/`failed`), step timings, token
  counts, costs, cache hits, and retries.
- `GET /v1/runs/{run_id}` and `GET /v1/agents/{agent_id}/traces` expose the JSON
  trace; `/dashboard/runs/{run_id}` renders it as a timeline.

### Dashboard and telemetry

- Pages: `/` landing, `/dashboard` overview, `/dashboard/agents`,
  `/dashboard/budgets`, `/dashboard/keys`, `/dashboard/mcp`,
  `/dashboard/runs/{run_id}`, `/sandbox` (recipe console).
- `GET /metrics` returns the database summary as JSON.
- OpenTelemetry is optional (`OTEL_ENABLED=true`); it instruments FastAPI and
  asyncpg and exports OTLP HTTP spans such as `cache.lookup`, `llm.complete`,
  `llm.stream`, `llm.stream.content`, and `mcp.invoke`. A no-op fallback is used
  when the packages are absent.

---

## HTTP API

All paths below are from the running deployment's `/openapi.json`.

### Inference and compatibility

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/chat/completions` | Chat completion; `stream=true` for SSE |
| `GET` | `/v1/models` | Static discovery catalog |
| `POST` | `/v1/embeddings` | Local hash embeddings with OpenAI-shaped response |
| `POST` | `/v1/messages` | Anthropic-style non-streaming message |

### Control plane

| Method | Path | Purpose |
|---|---|---|
| `POST` / `GET` | `/v1/admin/keys` | Issue / list virtual keys (admin) |
| `POST` / `GET` | `/v1/admin/agents` | Upsert / list agents (admin) |
| `GET` | `/v1/admin/budgets` | Agent budget status (admin) |
| `POST` | `/v1/agents` | Upsert an agent config and budget |
| `POST` | `/v1/agents/{agent_id}/run` | Execute a scripted run |
| `GET` | `/v1/agents/{agent_id}/traces` | Recent runs for an agent |
| `GET` | `/v1/runs/{run_id}` | Full run trace and usage events |

### MCP

| Method | Path | Purpose |
|---|---|---|
| `POST` / `GET` | `/v1/mcp/registry` | Register / list MCP servers |
| `DELETE` | `/v1/mcp/registry/{name}` | Remove a server |
| `POST` | `/v1/mcp/invoke` | Call a tool |
| `GET` | `/v1/mcp/health` | Health of all servers |
| `GET` | `/v1/mcp/health/{name}` | Health of one server |

### Operations and UI

`GET /health`, `GET /metrics`, `GET /docs`, `GET /openapi.json`, `GET /`,
`GET /dashboard` (plus its sub-pages), `GET /sandbox`,
`POST /sandbox/run` (`chat`, `mcp`, `agent`, `issue_key` recipes),
`GET /demo/status`, `POST /demo/seed`.

### Examples

```bash
BASE=https://agentmesh-ykug.onrender.com   # or http://localhost:8000

# Chat (sync)
curl -sS -X POST "$BASE/v1/chat/completions" \
  -H 'Content-Type: application/json' \
  -d '{"model":"gpt-4o-mini","messages":[{"role":"user","content":"नमस्ते"}]}'

# Chat (SSE stream)
curl -sS -N -X POST "$BASE/v1/chat/completions" \
  -H 'Content-Type: application/json' \
  -d '{"model":"ollama/qwen2:7b","stream":true,"messages":[{"role":"user","content":"Count to three"}]}'

# Anthropic-compatible shape (non-streaming)
curl -sS -X POST "$BASE/v1/messages" -H 'Content-Type: application/json' \
  -d '{"model":"claude-3-5-haiku-latest","max_tokens":128,"messages":[{"role":"user","content":"Hi"}]}'

# Issue a key with a hard monthly cap, then use it
curl -sS -X POST "$BASE/v1/admin/keys" -H "Authorization: Bearer $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"name":"finance-bot","monthly_budget_inr":500,"hard_limit":true}'

# Register a zero-infra MCP server and invoke it
curl -sS -X POST "$BASE/v1/mcp/registry" -H "Authorization: Bearer $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"name":"local_tools","endpoint":"builtin://local","cost_per_call_inr":0.25}'
curl -sS -X POST "$BASE/v1/mcp/invoke" -H 'Content-Type: application/json' \
  -d '{"server":"local_tools","tool":"echo","arguments":{"text":"hello"},"agent_id":"support_bot"}'

# Scripted traced run (no LLM key needed for MCP-only actions)
curl -sS -X POST "$BASE/v1/agents/support_bot/run" -H 'Content-Type: application/json' \
  -d '{"actions":[{"type":"mcp","server":"local_tools","tool":"now","arguments":{}}]}'
```

`scripts/demo.sh` runs the equivalent local sequence; `scripts/demo_live.py`
shows a full SDK workflow against a deployed gateway and requires an admin key
plus a configured provider. Neither is part of the automated test suite.

---

## Python SDK

Install from `sdk/`:

```bash
pip install -e ./sdk
```

`AgentMeshClient` methods:

| Method | Calls |
|---|---|
| `chat(...)`, `stream_chat(...)` | `/v1/chat/completions` |
| `invoke_tool(...)`, `register_server(...)` | `/v1/mcp/invoke`, `/v1/mcp/registry` |
| `create_agent(...)`, `run_agent(...)`, `get_run(...)` | agent + run endpoints |
| `run(agent_id)` context | attaches one `run_id` to calls made inside the block |

```python
import asyncio
from agentmesh import AgentMeshClient

async def main():
    async with AgentMeshClient("https://agentmesh-ykug.onrender.com", api_key="sk-...") as client:
        with client.run("support_bot") as run:
            reply = await run.chat([{"role": "user", "content": "Hello"}])
            print(reply["content"], reply["routing_reason"])
            trace = await run.summary()
            print(trace["total_cost_inr"])

asyncio.run(main())
```

This is a thin HTTP client for the gateway, not a multi-provider SDK.

---

## Quick start

### Local, zero API keys

```bash
git clone https://github.com/Apoorva5544/Agentmesh.git && cd Agentmesh
cp .env.example .env
docker compose --profile local-llm up -d
docker compose exec ollama ollama pull qwen2:7b

curl -sS http://localhost:8000/health
curl -sS -X POST http://localhost:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"ollama/qwen2:7b","messages":[{"role":"user","content":"Hello"}]}'
```

The `ollama` service is behind the `local-llm` Compose profile, so it only
starts when that profile is requested.

### With hosted providers

```bash
docker compose up -d api postgres redis
```

Set `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `SARVAM_API_KEY` in `.env`. Use a
**direct** Postgres connection string: the app holds a persistent `asyncpg`
pool and runs DDL on boot, so a PgBouncer/pooled URL is not suitable. `DATABASE_URL_POOLED`
in `.env.example` is documentation only; the application does not read it.

### Production checklist

- `ALLOW_NO_AUTH=false` and a strong `ADMIN_API_KEY`.
- TLS Redis (`rediss://`) and a direct Postgres URL with migration rights.
- `MCP_ALLOW_PRIVATE_ENDPOINTS=false` unless you deliberately want internal MCP
  endpoints.
- Set `RATE_LIMIT_FAIL_OPEN=false` if losing Redis must fail closed.
- Provider keys are stored as environment variables; there is no secret-manager
  integration.

---

## Docker and distribution

The root `Dockerfile` is MIT-licensed and designed for forks to build and
publish themselves. It uses `python:3.12-slim`, runs as a non-root `appuser`,
ships the dashboard templates/static files, exposes `8000`, and has a
`/health`-based `HEALTHCHECK`. No credentials are baked into the image.

```bash
docker build -t agentmesh:local .
docker compose --profile local-llm up -d   # gateway + Postgres + Redis + Ollama
curl -fsS http://localhost:8000/health
```

A published convenience image is available on Docker Hub at
**[`apoorva010/agentmesh`](https://hub.docker.com/r/apoorva010/agentmesh)**;
both `0.1.0` and `latest` were pushed and pull-verified on 2026-11-29. The OCI
`org.opencontainers.image.revision` label shows the source revision used for
that published build. Build from this repository, or publish from your own fork
with the workflow below, when you need the image to match a specific commit.

```bash
docker pull apoorva010/agentmesh:0.1.0
```

To publish under your own Docker Hub namespace instead:

```bash
docker login
docker tag agentmesh:local <your-user>/agentmesh:0.1.0
docker push <your-user>/agentmesh:0.1.0
```

Alternatively, add `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` secrets to your
fork: `.github/workflows/docker.yml` builds and smoke-tests every pull request,
and pushes `latest` / tag / commit-SHA images on `main`, `v*` tags and releases.
Without those secrets it still builds and tests but does not push. Full
instructions, runtime caveats and tag rules are in
[`docs/DOCKER.md`](docs/DOCKER.md).

---

## Configuration

All settings are read by `app/config.py` (Pydantic) from environment variables
or `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `APP_NAME` | `AgentMesh` | FastAPI title |
| `DATABASE_URL` | `postgresql://agentmesh:agentmesh@localhost:5432/agentmesh` | Direct asyncpg DSN |
| `DATABASE_URL_POOLED` | — | Reference only; **not read** by the app |
| `REDIS_URL` | `redis://localhost:6379/0` | Cache, rate limits, MCP limits |
| `CACHE_SIMILARITY_THRESHOLD` | `0.88` | Minimum cosine similarity for a hit |
| `CACHE_TTL_SECONDS` | `86400` | Cache entry TTL |
| `PROMPT_TOKEN_BUDGET` | `1800` | Compression target |
| `DEFAULT_PROVIDER` | `ollama` | Default route |
| `DEFAULT_MODEL` | `llama3.1` | Default model |
| `OPENAI_API_KEY` | unset | OpenAI adapter |
| `ANTHROPIC_API_KEY` | unset | Anthropic adapter |
| `SARVAM_API_KEY` | unset | Enables Indic routing |
| `SARVAM_BASE_URL` | `https://api.sarvam.ai/v1` | Sarvam endpoint |
| `SARVAM_DEFAULT_MODEL` | `Sarvam 1` | Sarvam model id |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Local provider |
| `ADMIN_API_KEY` | unset | Admin control-plane key |
| `ALLOW_NO_AUTH` | `true` | Disable all auth checks when true |
| `RATE_LIMIT_RPM` | `60` | Requests/minute per virtual key |
| `RATE_LIMIT_BURST` | `RATE_LIMIT_RPM` | Token bucket capacity |
| `RATE_LIMIT_FAIL_OPEN` | `true` | Allow traffic if Redis is down |
| `PROVIDER_MAX_ATTEMPTS` | `2` | Providers tried per auto-routed call (1–4) |
| `PROVIDER_BACKOFF_SECONDS` | `0.1` | Delay between attempts |
| `BREAKER_FAILURE_THRESHOLD` | `3` | Failures before a provider is skipped |
| `BREAKER_RECOVERY_SECONDS` | `30` | Half-open probe delay |
| `MCP_ALLOW_PRIVATE_ENDPOINTS` | `false` | Permit private/loopback MCP URLs |
| `SEED_DEMO_DATA` | `false` | Seed sample data on an empty DB at boot |
| `DEMO_MODE` | `false` | Allow reseeding non-empty demo data |
| `OTEL_ENABLED` | `false` | Enable OTLP tracing |
| `OTEL_ENDPOINT` | `http://localhost:4318/v1/traces` | OTLP HTTP endpoint |
| `USD_TO_INR_RATE` | `83.0` | Cost conversion rate |
| `DB_POOL_MIN_SIZE` / `DB_POOL_MAX_SIZE` | `1` / `5` | asyncpg pool bounds |
| `PORT` | `8000` | Uvicorn port inside the container |

---

## Error semantics

| Status | When |
|---|---|
| `400` | Empty embedding input; schema + streaming conflict; `stream=true` on `/v1/messages`; rejected MCP endpoint |
| `401` / `403` | Missing/invalid key; non-admin calling an admin route |
| `402` | Budget exhausted; `detail.scope` is `agent` or `key` |
| `422` | Output failed JSON schema validation |
| `429` | Token bucket exhausted; includes `Retry-After` |
| `502` | MCP tool call failed after retries |
| `503` | All providers unavailable or a provider call failed |

---

## Testing and CI

```bash
# Hermetic suite (Postgres concurrency tests skipped)
pytest -q                              # 175 passed, 10 skipped

# Full suite with disposable Postgres
docker run --rm -d --name agentmesh-test-pg \
  -e POSTGRES_PASSWORD=agentmesh -e POSTGRES_USER=agentmesh -e POSTGRES_DB=agentmesh \
  -p 55432:5432 postgres:16-alpine
AGENTMESH_TEST_DATABASE_URL=postgresql://agentmesh:agentmesh@localhost:55432/agentmesh \
  pytest -q --cov=app --cov-report=term --cov-fail-under=70   # 185 passed, ~78% coverage
```

`.github/workflows/ci.yml` runs that coverage gate on every push/PR and a
separate e2e job that boots the gateway and exercises `/health`, MCP
registration/invocation, an agent run, and the dashboard. The DB suite also
rehearses upgrading a legacy schema (it drops the `key_id` columns and reruns
`Database.init()`).

Test files: `test_gateway.py`, `test_gateway_units.py`,
`test_gateway_resilience.py`, `test_resilience.py`, `test_cache_isolation.py`,
`test_ratelimit.py`, `test_budget_concurrency.py`, `test_api_contracts.py`,
`test_guardrails_schema_sse.py`, `test_auth_schemas.py`, `test_mcp.py`,
`test_telemetry.py`, `test_demo.py`, `test_sandbox.py`.

---

## Benchmarks

`benchmarks/matrix.py` measures in-process control-plane overhead with a fake
provider and `fakeredis` (Python 3.11.5, macOS, 200 iterations unless noted):

| Scenario | n | Mean ms | p50 ms | p95 ms |
|---|---:|---:|---:|---:|
| `cache_off` | 200 | 1.510 | 0.707 | 0.998 |
| `cache_miss` | 200 | 0.873 | 0.850 | 0.993 |
| `cache_hit` | 200 | 1.808 | 1.050 | 3.188 |
| `provider_failure` | 200 | 1.121 | 0.982 | 1.875 |
| `concurrent_hit` | 50 | 25.643 | 26.116 | 31.102 |

These numbers are **not** provider latency, deployed throughput, or a SLA. The
single-client hit path was not faster than a miss; `concurrent_hit` reflects
serialised `fakeredis`, not a Redis server. Raw samples are in
[`benchmarks/results.csv`](benchmarks/results.csv), scope in
[`benchmarks/METHODOLOGY.md`](benchmarks/METHODOLOGY.md), and older indicative
Locust numbers are quarantined in [`benchmarks/RESULTS.md`](benchmarks/RESULTS.md).

---

## Project structure

```text
Agentmesh/
├── app/
│   ├── main.py                 # FastAPI app, health, metrics, dashboard routes
│   ├── config.py               # environment settings
│   ├── dependencies.py         # container / wiring
│   ├── gateway.py              # chat pipeline (sync + SSE)
│   ├── agents.py               # scripted run executor
│   ├── auth.py                 # virtual-key and admin identity
│   ├── budgets.py              # budget verdicts and reservations
│   ├── cache.py                # tenant-scoped semantic cache
│   ├── compression.py          # local token-budget compressor
│   ├── costs.py                # static INR price table
│   ├── db.py                   # asyncpg schema, migrations, ledger, reservations
│   ├── embeddings.py           # deterministic hash embeddings
│   ├── guardrails.py           # PII regex redaction
│   ├── json_schema.py          # schema prompt + output validation
│   ├── language.py             # Indic script/language detection
│   ├── mcp/                    # registry, JSON-RPC client, endpoint validation
│   ├── ratelimit.py            # atomic Lua token bucket
│   ├── resilience.py           # circuit breakers and failover
│   ├── router.py               # complexity/language routing
│   ├── schemas.py              # request/response models
│   ├── sse.py / telemetry.py / tokenizer.py / metrics.py
│   ├── adapters/               # openai, anthropic, sarvam, ollama
│   ├── routers/                # chat, admin, agents, mcp, runs, demo, sandbox
│   ├── templates/ static/      # server-rendered dashboard
│   └── demo.py                 # sample data seeder
├── sdk/agentmesh/              # Python client
├── scripts/                    # demo.sh, demo_live.py, deploy helpers
├── benchmarks/                 # matrix.py, results.csv, docs, locustfile
├── tests/                      # 185 tests with Postgres
├── docs/CLAIM_AUDIT.md         # claim → code → test evidence
├── docs/DOCKER.md              # build, run, publish under your own namespace
├── docker-compose.yml / Dockerfile / .dockerignore
├── .github/workflows/          # CI + optional Docker Hub publish
├── LICENSE                     # MIT
├── pyproject.toml / requirements*.txt
└── README.md
```

---

## Limitations and scope

Implemented but narrow:

- Four provider adapters versus LiteLLM's 140+; adapter coverage is 32–44% and
  there are **no live-provider contract tests**.
- Agent runs are scripted `llm`/`mcp` steps, not autonomous reasoning loops or
  the A2A protocol.
- Compression is a local sentence-ranking heuristic, not LLMLingua-2.
- Caching is Redis-only (no S3/GCS), and embeddings are hash-based.

Not implemented:

- Teams, organisations, users, SSO/JWT/RBAC/SCIM, audit logs, spend export to
  Langfuse/Datadog/CloudZero, per-model/tag budgets, TPM limits, or load
  balancing across deployments.
- Model tool calling, multimodal input, `logprobs`, `top_p`, `stop`, and other
  sampling parameters.
- Anthropic-style SSE events, `/v1/completions`, or a request-shaping config
  file / management API comparable to LiteLLM's `config.yaml`.
- Helm charts, Terraform modules, Kubernetes autoscaling, or a Rust gateway.
  No multi-architecture, scanned or signed image is claimed; the published
  `apoorva010/agentmesh` build is a single-platform convenience image. Forks can
  publish their own as described in [`docs/DOCKER.md`](docs/DOCKER.md). No
  performance comparison to LiteLLM's published benchmark has been run.

Other caveats:

- The arXiv paper referenced during design (arXiv:2603.21354) was a **blueprint
  only**; no result from it is reproduced or claimed here.
- The case study in `CASE_STUDY.md` is a hypothetical scenario, not a customer.
- The public demo is unauthenticated and shared, as noted above.

---

## Claim audit

Every externally visible claim should map to a row in
[`docs/CLAIM_AUDIT.md`](docs/CLAIM_AUDIT.md). Statuses are `implemented` (code
plus test), `partial` (code exists but the claim overstates it), or `absent`.
Do not promote a row without a test or reproducible evidence.

---

## License

MIT — see [`LICENSE`](LICENSE). The copyright line names "AgentMesh
contributors"; fork authors may replace it with their own attribution while
retaining the MIT terms.
