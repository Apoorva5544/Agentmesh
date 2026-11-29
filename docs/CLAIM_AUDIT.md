# Claim audit

This is the source of truth for what AgentMesh currently demonstrates. Every
public claim in `README.md`, `CASE_STUDY.md` or a resume should map to a row
here. Status values: **implemented** (code + test evidence), **partial** (code
exists, but the claim overstates it), **absent** (documented, not implemented).
Do not promote a row to implemented until a test proves it.

Baseline measured locally on `main` (2026-11-29), Python 3.11.5:

- `pytest` → **60 passed**
- Coverage with the old `omit` list → **75%**
- Coverage of the whole `app` package → **59%** (1,668 statements, 687 missed)

Final working tree before delivery (same machine):

- `pytest` without a test DB URL → **175 passed, 10 skipped**
- `AGENTMESH_TEST_DATABASE_URL=<disposable postgres> pytest` → **185 passed**
- Whole-package coverage with Postgres → **78%** (2,218 statements, 478 missed)
- CI sets `AGENTMESH_TEST_DATABASE_URL` from its Postgres service and gates at
  **70%** with headroom for CI variance.
- A legacy-schema rehearsal test drops the new key-budget columns from a
  disposable Postgres database and re-runs `Database.init()`; it passes, so
  existing deployments upgrade on boot without manual DDL.
- Live demo checked on 2026-11-29:
  `GET https://agentmesh-ykug.onrender.com/health` →
  `{"status":"ok","database":"ok"}`. `/`, `/dashboard`, `/docs`,
  `/openapi.json`, `/v1/models`, `/metrics`, `/demo/status` and
  `/v1/mcp/health` also returned HTTP 200 **without** an Authorization header.
  These are read-only checks: no provider-backed chat call was made, and the
  deployed commit cannot be determined from outside the service.
- Docker distribution checked on 2026-11-29:
  `docker build --build-arg VERSION=test --build-arg VCS_REF=$(git rev-parse --short HEAD) -t agentmesh:test .` completed. The image runs as UID 999 (`appuser`), contains no `.env`, ships `app/templates` and `app/static`, and reports 29 OpenAPI paths. `docker compose up -d postgres redis api` booted the gateway; `GET http://localhost:8000/health` returned `{"status":"ok","database":"ok"}` and `docker inspect` reported `State.Health.Status=healthy`.
- Registry push checked on 2026-11-29: rebuilt from the committed tree with `VERSION=0.1.0` and `VCS_REF` set to that commit's SHA; `docker push apoorva010/agentmesh:0.1.0` and `docker push apoorva010/agentmesh:latest` both completed. Docker Hub's tags endpoint lists both tags, a fresh `docker pull` + OpenAPI smoke test passed (29 paths), and the image's `org.opencontainers.image.revision` label matches repository HEAD. No scan or signature was performed.

The README previously published 71%. That number was neither the configured
nor the full-package figure. `pyproject.toml` now measures the whole package.

| Claim | Code | Test evidence | Status |
|---|---|---|---|
| OpenAI-compatible `/v1/chat/completions`, `/v1/models`, `/v1/embeddings` | `app/routers/chat.py`, `app/embeddings.py` | `tests/test_gateway.py`, `tests/test_api_contracts.py`, `tests/test_ratelimit.py` | implemented |
| Anthropic-compatible `/v1/messages` | `app/routers/chat.py`, `app/schemas.py` | `tests/test_api_contracts.py` (shape, auth, 429, budget 402, system/max_tokens mapping) | implemented for non-streaming; `stream=true` returns 400 pointing to `/v1/chat/completions` |
| Four providers: OpenAI, Anthropic, Sarvam, Ollama | `app/adapters/*` | adapter code is 32–44% covered; no live-provider contract test | partial — requires API keys / Ollama to verify live |
| Complexity/language-aware routing | `app/router.py`, `app/language.py` | `tests/test_gateway_units.py` | implemented |
| Prompt compression | `app/compression.py` (local token-budget sentence heuristic) | `tests/test_gateway_units.py::test_prompt_compressor_respects_budget` | implemented — not LLMLingua-2 |
| Provider fallback chain + circuit breaker | `app/resilience.py`, wired in `app/dependencies.py` and `app/gateway.py` | `tests/test_resilience.py`, `tests/test_gateway_resilience.py` | implemented — auto-routed requests only; explicit `provider` pins the provider; only transport-level errors are retried |
| Semantic cache (Redis) | `app/cache.py` | `tests/test_cache_isolation.py` (module 93% covered: isolation, expiry, concurrency, Redis failure) | implemented |
| Tenant-/model-/config-isolated cache | `CacheScope` in `app/cache.py`, built from identity + routing/config in `app/gateway.py` | `tests/test_cache_isolation.py`, `tests/test_gateway_resilience.py` | implemented — identity is the unique virtual-key ID, not its display name |
| PII redaction (PAN, Aadhaar, phone, email, card) | `app/guardrails.py` | `tests/test_guardrails_schema_sse.py`, `tests/test_gateway.py` (nested payload test) | implemented |
| JSON schema enforcement | `app/json_schema.py` | `tests/test_guardrails_schema_sse.py` | implemented |
| Token-bucket rate limiting per virtual key via Redis | `app/ratelimit.py` (atomic Lua), enforced in `app/routers/chat.py`; identity from `app/auth.py` | `tests/test_ratelimit.py` (concurrency, refill, isolation, 429, fail-open/closed) | implemented — fails open by default when Redis is unavailable (`RATE_LIMIT_FAIL_OPEN=false` to fail closed) |
| Per-agent and per-virtual-key budgets, alerts, hard block | `app/budgets.py`, `app/db.py`, `app/auth.py`, `app/routers/admin.py` | `tests/test_budget_concurrency.py` (agent + key concurrency, attribution, scope verdict), `tests/test_gateway_resilience.py`, `tests/test_auth_schemas.py`, `tests/test_api_contracts.py` | implemented for agent caps (with alerts) and key-level caps (with 402 `scope: key`); alert rows remain agent-level |
| Transactional/atomic budget reservation | `Database.reserve_budget()` locks agent/key rows, `CostGuard.reserve()`, release in `record_usage()` and failure paths | `tests/test_budget_concurrency.py` with real Postgres, `tests/test_gateway_resilience.py` | implemented for hard-limit agents and keys; stale reservations are swept after `RESERVATION_TTL_SECONDS = 300` |
| MCP registry / invoke / health | `app/mcp/*`, `app/routers/mcp.py` | `tests/test_mcp.py` (51 tests) + CI e2e in `.github/workflows/ci.yml` | implemented |
| MCP destination validation / SSRF protection | `validate_mcp_endpoint()` in `app/mcp/client.py`, wired into registry/routes with `MCP_ALLOW_PRIVATE_ENDPOINTS` opt-in | `tests/test_mcp.py` (public allow, loopback/private/link-local/file reject, opt-in, invalid registration → 400) | implemented — DNS is validated at registration/client creation, so DNS rebinding after validation is not prevented |
| OpenTelemetry tracing | `app/telemetry.py`, spans in `app/gateway.py` | `tests/test_telemetry.py` (parent/child propagation, FastAPI + asyncpg instrumentation, disabled no-op) | implemented when optional OTel packages are installed |
| Usage/cost ledger per request | `app/db.py`, `app/costs.py` | covered via gateway and real-Postgres tests | implemented |
| Streaming (SSE) | `app/sse.py`, `app/gateway.py`, `app/resilience.py` | `tests/test_gateway.py`, `tests/test_gateway_resilience.py` | implemented for `/v1/chat/completions` with pre-first-chunk failover and reservation release on success/error/cancel; post-first-chunk replay is not attempted; `/v1/messages` streaming unsupported |
| Dashboard | `app/routers/demo.py`, `app/templates/*` | `tests/test_demo.py` + CI e2e | implemented |
| 11,842 load-tested requests, 0 failures | `benchmarks/RESULTS.md` (local mac mini, "indicative numbers only") | no raw CSV / reproducible config retained | partial — do not present as a verified result |
| Reproducible control-plane benchmark matrix | `benchmarks/matrix.py`, `benchmarks/results.csv`, `benchmarks/METHODOLOGY.md` | rerunnable script; scenario table in `benchmarks/RESULTS.md` | implemented for in-process gateway overhead with fake provider/fakeredis only — not real provider or deployed throughput |
| 97% latency reduction / 63% cost reduction | README only; 2,100 ms direct vs 45 ms cached is not a like-for-like comparison | none | **withdrawn**; the new matrix did not show a single-client cache-hit speedup |
| 71% coverage | old config excluded `main`, `routers`, `db`, `adapters`, `telemetry`, `metrics` | whole-package measurement is 78% | **withdrawn** |
| Acme Insurance case study | `CASE_STUDY.md` | no customer, permission or evidence | **hypothetical scenario** (labelled as such) |
| Public live demo | README lists `https://agentmesh-ykug.onrender.com/` | HTTPS 200 checks of `/health`, `/v1/models`, `/metrics`, `/dashboard`, `/docs`, `/openapi.json`, `/demo/status`, `/v1/mcp/health` on 2026-11-29 | implemented for reachability and read-only endpoints; unauthenticated and shared, provider-backed calls / deployed commit not verified |
| Python SDK and live-demo example | `sdk/agentmesh/client.py`, `scripts/demo_live.py` | `python -m compileall` clean; payloads matched against `app/schemas.py` and routes; no automated SDK test | partial — request shapes aligned, script not executed against a provider |
| Open-source Docker distribution | `Dockerfile`, `.dockerignore`, `LICENSE`, `.github/workflows/docker.yml`, `docs/DOCKER.md` | local `docker build`, import/OpenAPI smoke test, Compose boot + `/health` + `healthy` healthcheck, push + fresh pull + Docker Hub tag listing on 2026-11-29 | implemented: `apoorva010/agentmesh:0.1.0` / `:latest` published and verified; no scan/signature claim |

## Improvement plan

1. ✅ Closed the four absent gateway behaviours, each with a concurrency or
   isolation test: cache key scoping, atomic Redis rate limit, transactional
   budget reservation, provider failover with circuit breaker.
2. ✅ Added contract tests for OpenAI/Anthropic compatibility and security tests
   for tenant isolation, PII in nested payloads and MCP destinations.
3. ✅ Re-ran coverage and raised the CI gate 55 → 60 → 70.
4. ✅ Published benchmark data with raw CSVs and a methodology file. Headline
   performance numbers remain withdrawn because the matrix measures control-plane
   overhead, not provider latency or deployed throughput.
5. ✅ Extended failover and reservation to streaming, and added reservation
   expiry for processes that die between reserve and release.
6. ✅ Added per-virtual-key hard budgets with atomic reservations and key-scoped
   402 responses.
7. ✅ Restored a public demo and verified its read-only endpoints over HTTPS;
   README now documents the observed responses and the fact that the demo is
   unauthenticated.
8. ✅ Added an MIT `LICENSE`, a non-root image with OCI labels and a `/health`
   healthcheck, a build-only-by-default Docker workflow, and docs for
   publishing under the user's own Docker Hub namespace. Published and
   pull-verified `apoorva010/agentmesh:0.1.0` / `:latest` with the account
   owner's token.

External blockers (not code claims): live-provider tests need API keys or a
running Ollama instance; provider credentials and the deployed git commit on the
demo host cannot be verified externally; the case study needs a real customer's
permission and evidence. GitHub Actions publishing still needs the account owner
to add registry secrets to the repository; the initial push was made manually
with the owner's token, which is not stored in any repo file.
