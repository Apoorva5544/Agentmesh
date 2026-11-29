<p align="center">
  <img src="https://img.shields.io/badge/FastAPI-009688?style=for-the-badge&logo=fastapi&logoColor=white" />
  <img src="https://img.shields.io/badge/PostgreSQL-4169E1?style=for-the-badge&logo=postgresql&logoColor=white" />
  <img src="https://img.shields.io/badge/Redis-DC382D?style=for-the-badge&logo=redis&logoColor=white" />
  <img src="https://img.shields.io/badge/OpenTelemetry-FF6F00?style=for-the-badge&logo=opentelemetry&logoColor=white" />
  <img src="https://img.shields.io/badge/Docker-2496ED?style=for-the-badge&logo=docker&logoColor=white" />
</p>

<h1 align="center">AgentMesh — AI Agent Control Plane</h1>

<p align="center">
  <b>One endpoint. Every model. Every rupee tracked.</b><br/>
  An LLM gateway with semantic caching, MCP orchestration, cost intelligence, and agent execution tracing.
</p>

<p align="center">
  <a href="#-verified-status">✅ Verified Status</a> •
  <a href="#-local-demo">🌐 Local Demo</a> •
  <a href="#-architecture">🏗️ Architecture</a> •
  <a href="#-features">✨ Features</a> •
  <a href="#-quick-start">🚀 Quick Start</a> •
  <a href="#-api-reference">📡 API</a>
</p>

---

##  Verified Status

No public deployment is currently advertised: the previously listed Render and
Fly.io URLs both returned HTTP 404 on 2026-11-29. What is implemented, what is
still planned, and the measured evidence are recorded in
[`docs/CLAIM_AUDIT.md`](docs/CLAIM_AUDIT.md). Provider failover, per-key rate
limiting, tenant-isolated semantic caching, transactional agent/per-key budget
reservations, MCP endpoint validation, OTel propagation and the compatibility
endpoints are implemented and covered by tests. The reproducible control-plane
benchmark matrix is published; provider-latency and deployed-throughput
headlines remain withdrawn.

##  Local Demo

Run the stack with `docker compose up -d` (see Quick Start).

| Endpoint | Description |
|----------|-------------|
| `http://localhost:8000/dashboard` | Cost analytics, agent traces, MCP health |
| `http://localhost:8000/docs` | Interactive OpenAPI/Swagger documentation |
| `http://localhost:8000/health` | Service health + dependency status |

---

##  Architecture

```mermaid
flowchart TB
    subgraph Clients["🔌 Clients"]
        Cursor["Cursor IDE"]
        Claude["Claude Desktop"]
        OpenCode["OpenCode"]
        Custom["Custom Apps / Agents"]
    end

    subgraph Gateway["🛡️ AgentMesh Gateway"]
        direction TB
        Auth["Virtual Key Auth<br/>+ Rate Limiting"]
        Cache["Semantic Cache<br/>Redis"]
        Compress["Prompt Compression<br/>local token-budget heuristic"]
        Guardrails["Guardrails<br/>PII Redaction + JSON Schema"]
        Router["Intelligent Router<br/>Complexity + Language"]
        Budget["CostGuard<br/>Budget Enforcement"]
        Trace["OpenTelemetry Tracing"]
    end

    subgraph Providers["🧠 LLM Providers"]
        OpenAI["OpenAI"]
        Anthropic["Anthropic"]
        Sarvam["Sarvam-1<br/>(Indic Languages)"]
        Ollama["Ollama<br/>(Local / Private)"]
    end

    subgraph Tools["🔧 MCP Tool Ecosystem"]
        Brave["Brave Search"]
        GitHub["GitHub"]
        Postgres["PostgreSQL"]
        Browser["Browser Automation"]
    end

    subgraph Storage["💾 Storage & Observability"]
        Neon[("PostgreSQL<br/>Runs + Traces + Ledger")]
        Redis[("Redis<br/>Cache + Rate Limits")]
        OTel[("OpenTelemetry<br/>Jaeger / Tempo")]
    end

    Clients --> Auth
    Auth --> Cache
    Cache --> Compress
    Compress --> Guardrails
    Guardrails --> Router
    Router --> Budget
    Budget --> Trace
    Trace --> Providers
    Trace --> Tools
    Trace --> Neon
    Neon --> Redis
    Trace --> OTel
```

---

##  Features

###  Unified API Surface
| Protocol | Endpoints | Supported By |
|----------|-----------|--------------|
| OpenAI-compatible | `/v1/chat/completions` (sync + SSE), `/v1/models`, `/v1/embeddings` | Cursor, OpenCode, Kiro |
| Anthropic-compatible | `/v1/messages` (non-streaming), `/v1/models` | Claude Desktop |
| MCP Gateway | `/v1/mcp/registry`, `/v1/mcp/invoke`, `/v1/mcp/health` | Any MCP client |

`/v1/messages` deliberately rejects `stream=true` with HTTP 400 and points to
`/v1/chat/completions`; Anthropic-style SSE events are not implemented.

###  Intelligent Routing
- **Language-aware:** Hindi / Marathi / Tamil / Telugu → auto-routes to **Sarvam-1**
- **Complexity-aware:** Simple queries → cheaper models. Hard reasoning → GPT-4o / Claude
- **Fallback chain:** OpenAI → Anthropic → Sarvam → Ollama with per-provider circuit breakers; retries transport-level failures on auto-routed requests. An explicit `provider` pins that provider and disables fallback.

###  Cost Intelligence
- **Per-run cost tracing:** Every LLM call + MCP tool call tracked with INR pricing
- **Budget enforcement:** Monthly caps per agent and per virtual key. Auto-downgrade at 80%. Hard block at 100%, reported as HTTP 402 with `scope: agent|key`. Hard-limited scopes use atomic reservations released when the call finishes, fails or is cancelled; reservations older than 300 seconds are swept so a crashed process cannot permanently consume the budget. Alert rows remain agent-level.
- **Savings engine:** Tenant/config-isolated semantic cache + prompt compression + smart routing. Published savings figures were withdrawn pending a like-for-like benchmark.

###  Production Guardrails
| Guard | What It Does |
|-------|-------------|
| **PII Redaction** | Masks Aadhaar, PAN, phone, email, credit cards before leaving the network |
| **JSON Schema Enforcement** | Validates structured output at the gateway layer (422 on violation) |
| **Rate Limiting** | Atomic Redis token bucket per authenticated virtual-key ID; HTTP 429 with `Retry-After`. Fails open by default if Redis is unavailable (`RATE_LIMIT_FAIL_OPEN=false` to fail closed) |
| **MCP Endpoint Validation** | Rejects non-http(s) schemes, userinfo, loopback/private/link-local/resolved addresses by default (`MCP_ALLOW_PRIVATE_ENDPOINTS=true` to opt in). DNS rebinding after validation is not prevented |
| **Budget Alerts** | Threshold alerts at 50% / 80% / 95% (agent scope) |

###  Dashboard & Observability
- **Agent Run Timeline:** Gantt-style trace of every step (LLM + MCP) with latency and cost
- **Cost Breakdown:** Per model / per agent / per MCP tool / per time period
- **Cache Analytics:** Hit rate, savings, compression ratio
- **MCP Health:** Catalog of registered servers with uptime and latency

---

##  Quick Start

### Option A: Local Development (₹0, Zero API Keys)
Uses **Ollama** as the default provider — test the full pipeline without spending a rupee.

```bash
git clone https://github.com/Apoorva5544/Agentmesh.git && cd Agentmesh
cp .env.example .env
docker compose up -d

# Pull a local model
docker compose exec ollama ollama pull qwen2:7b

# Test it
curl http://localhost:8000/v1/chat/completions   -H "Content-Type: application/json"   -d '{"model":"ollama/qwen2:7b","messages":[{"role":"user","content":"Hello"}]}'
```

### Option B: Cloud Deploy (Production Quality)
```bash
# Requires: OPENAI_API_KEY, ANTHROPIC_API_KEY, SARVAM_API_KEY
docker compose up -d api postgres redis
```

### Environment Variables
| Variable | Required | Description |
|----------|----------|-------------|
| `DATABASE_URL` | ✅ | PostgreSQL connection string |
| `REDIS_URL` | ✅ | Redis connection string |
| `OPENAI_API_KEY` | ❌ | OpenAI API key |
| `ANTHROPIC_API_KEY` | ❌ | Anthropic API key |
| `SARVAM_API_KEY` | ❌ | Sarvam-1 API key (Indic languages) |
| `ADMIN_API_KEY` | ✅ | Master key for virtual key management |
| `ALLOW_NO_AUTH` | ✅ | `false` in production |
| `OTEL_ENABLED` | ❌ | Enable OpenTelemetry tracing |
| `RATE_LIMIT_RPM` | ❌ | Requests/minute per virtual key (default 60) |
| `RATE_LIMIT_BURST` | ❌ | Bucket capacity; defaults to `RATE_LIMIT_RPM` |
| `RATE_LIMIT_FAIL_OPEN` | ❌ | Allow traffic if Redis is down (default `true`) |
| `PROVIDER_MAX_ATTEMPTS` | ❌ | Providers tried per auto-routed call (default 2) |
| `PROVIDER_BACKOFF_SECONDS` | ❌ | Delay between provider attempts (default 0.1) |
| `BREAKER_FAILURE_THRESHOLD` | ❌ | Transport failures before a provider is skipped (default 3) |
| `BREAKER_RECOVERY_SECONDS` | ❌ | Time before one half-open recovery probe (default 30) |
| `MCP_ALLOW_PRIVATE_ENDPOINTS` | ❌ | Allow private/loopback MCP endpoints (default `false`) |
| `OTEL_ENDPOINT` | ❌ | OTLP HTTP traces endpoint (default `http://localhost:4318/v1/traces`) |

---

##  API Reference

### Chat Completions
```bash
curl -X POST http://localhost:8000/v1/chat/completions   -H "Authorization: Bearer am-vk-xxx"   -H "Content-Type: application/json"   -d '{
    "model": "auto",
    "messages": [{"role": "user", "content": "नमस्ते"}],
    "stream": true
  }'
```

### Virtual Keys
```bash
# Optional monthly_budget_inr / hard_limit enable a per-key hard cap
curl -X POST http://localhost:8000/v1/admin/keys -H "Authorization: Bearer $ADMIN_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"name":"finance-bot","monthly_budget_inr":500,"hard_limit":true}'
```

### Compatibility Endpoints
```bash
# OpenAI-style model discovery and embeddings
curl http://localhost:8000/v1/models -H "Authorization: Bearer am-vk-xxx"
curl -X POST http://localhost:8000/v1/embeddings -H "Authorization: Bearer am-vk-xxx" \
  -H "Content-Type: application/json" \
  -d '{"model":"text-embedding-3-small","input":"hello"}'

# Anthropic Messages-style request (stream=true is not supported here)
curl -X POST http://localhost:8000/v1/messages -H "Authorization: Bearer am-vk-xxx" \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-3-5-haiku-latest","max_tokens":128,"messages":[{"role":"user","content":"Hi"}]}'
```

### MCP Tool Invocation
```bash
curl -X POST http://localhost:8000/v1/mcp/invoke   -H "Authorization: Bearer am-vk-xxx"   -d '{
    "server": "brave_search",
    "tool": "web_search",
    "arguments": {"query": "latest AI funding India 2026"}
  }'
```

### Agent Run with Tracing
```bash
curl -X POST http://localhost:8000/v1/agents/support-bot/run   -H "Authorization: Bearer am-vk-xxx"   -d '{
    "steps": [
      {"type": "llm", "prompt": "Summarize this ticket"},
      {"type": "mcp", "server": "postgres", "tool": "query", "args": {"sql": "SELECT * FROM tickets WHERE id = 1"}}
    ]
  }'
```

---

##  Benchmarks

See [`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) for the reproducible local
control-plane matrix, [`results.csv`](benchmarks/results.csv) for raw samples,
and [`METHODOLOGY.md`](benchmarks/METHODOLOGY.md) for what it does and does not
measure. The old headline comparison (2,100 ms direct call vs. 45 ms cached hit,
"97% faster") remains withdrawn: it was not like-for-like, and the new matrix
did not show a single-client cache-hit speedup. Real-provider and
deployed-gateway throughput still need a separate run with credentials.

---

##  Testing & Quality

```bash
# Run the hermetic unit suite (DB concurrency tests are skipped)
pytest -q

# Run the full suite with whole-package coverage, including real-Postgres tests
docker run --rm -d --name agentmesh-test-pg \
  -e POSTGRES_PASSWORD=agentmesh -e POSTGRES_USER=agentmesh -e POSTGRES_DB=agentmesh \
  -p 55432:5432 postgres:16-alpine
AGENTMESH_TEST_DATABASE_URL=postgresql://agentmesh:agentmesh@localhost:55432/agentmesh \
  pytest -q --cov=app --cov-report=term --cov-fail-under=70

# Run chaos tests
bash scripts/chaos_test.sh

# The DB suite also rehearses upgrading a legacy schema (drops the new key_id
# columns and re-runs Database.init()) so existing deployments boot cleanly.

# Run load benchmarks
locust -f benchmarks/locustfile.py --host http://localhost:8000
```

**Coverage:** 78% of the whole `app` package with Postgres | **Tests:** 185 with Postgres (175 passed / 10 skipped without it) | **CI gate:** 70% | **CI/CD:** GitHub Actions with live e2e

See [`docs/CLAIM_AUDIT.md`](docs/CLAIM_AUDIT.md) for what these numbers measure.

---

##  Project Structure

```
Agentmesh/
├── app/
│   ├── main.py              # FastAPI app factory
│   ├── routers/             # chat, admin, agents, mcp, runs, demo, sandbox
│   ├── adapters/            # OpenAI, Anthropic, Sarvam, Ollama providers
│   ├── auth.py              # Virtual-key/admin identity
│   ├── budgets.py           # Budget evaluation + reservations
│   ├── cache.py             # Tenant-scoped semantic cache (Redis hashes + sets)
│   ├── compression.py       # Local token-budget prompt compression
│   ├── config.py            # Settings and gateway knobs
│   ├── costs.py             # INR/USD cost estimates
│   ├── db.py                # asyncpg schema, ledger, reservations
│   ├── dependencies.py      # Container wiring
│   ├── embeddings.py        # Deterministic local hash embeddings
│   ├── gateway.py           # Chat pipeline (sync + SSE)
│   ├── guardrails.py        # PII redaction
│   ├── json_schema.py       # Structured output validation
│   ├── language.py          # Indic language detection
│   ├── ratelimit.py         # Atomic Redis token bucket
│   ├── resilience.py        # Provider failover + circuit breakers
│   ├── router.py            # Complexity + language routing
│   ├── telemetry.py         # OpenTelemetry instrumentation
│   └── sse.py / tokenizer.py / schemas.py / metrics.py
├── sdk/agentmesh/           # Python SDK with run() context
├── benchmarks/
│   ├── locustfile.py
│   ├── matrix.py               # reproducible in-process control-plane matrix
│   ├── METHODOLOGY.md
│   ├── results.csv             # raw samples for the matrix
│   └── RESULTS.md
├── scripts/
│   ├── deploy.sh
│   ├── demo.sh
│   └── live_test.sh
├── docs/CLAIM_AUDIT.md      # claim → code → test evidence
├── tests/                   # 185 tests with Postgres; see claim audit
├── docker-compose.yml
├── Dockerfile
└── README.md
```

---

##  Provider Support

| Provider | Languages | Cost (INR / 1M tokens) | Use Case |
|----------|-----------|------------------------|----------|
| **Ollama** | All | ₹0 (local) | Dev, privacy, offline |
| **Sarvam-1** | Hindi, Marathi, Tamil, Telugu | ₹150 | Indic queries |
| **OpenAI** | All | ₹2,000 | General reasoning |
| **Anthropic** | All | ₹2,200 | Long context, analysis |

---

## 📜 License

MIT

---

