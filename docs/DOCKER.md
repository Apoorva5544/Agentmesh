# Docker: build, run, and publish under your own namespace

AgentMesh is distributed as **source plus a production-shaped `Dockerfile`**.
A convenience image was published under
[`apoorva010/agentmesh`](https://hub.docker.com/r/apoorva010/agentmesh) on
2026-11-29 using the account owner's credentials; anyone can also build the
image and push it to a registry they control. The optional GitHub Actions
workflow pushes only when *you* add your own registry credentials — none are
stored in the repository.

## Published image (2026-11-29)

| Tag | Digest | Verification |
|---|---|---|
| `apoorva010/agentmesh:0.1.0` | see `docker manifest inspect` | push completed; fresh `docker pull` + 29-path OpenAPI smoke test passed |
| `apoorva010/agentmesh:latest` | same image as `0.1.0` | push completed; manifest present in the registry |

Docker Hub's API reports both tags present. The published build used
`VERSION=0.1.0` and `VCS_REF=aaa0e70-dirty`, because the packaging files were
still uncommitted at push time; `docker inspect` shows that label. It is a
single-platform convenience build, not a commit-matched artifact: no
vulnerability scan, signature or multi-arch manifest is claimed. For an image
tied to a clean commit, build from a checked-out revision and publish it under
your own namespace with the steps below.

```bash
docker pull apoorva010/agentmesh:0.1.0
```

## What is in the image

| Property | Value |
|---|---|
| Base image | `python:3.12-slim` |
| Runtime user | `appuser` — a system account with no shell, not root |
| Working directory | `/app` |
| Port | `8000`, overridable with `PORT` |
| Health check | `GET /health` every 30 s, 5 s timeout, 15 s start period, 3 retries |
| Files at runtime | `app/`, including `templates/` and `static/` for the dashboard |
| Build-only file | `requirements.txt` (installed with `pip --no-cache-dir`) |
| OCI labels | title, description, version, revision, created, source URL, MIT license |
| Secrets | none baked in — everything comes from environment variables at run time |

The build context is filtered by [`.dockerignore`](../.dockerignore): `.git`,
`.github`, `.env*`, virtualenvs, caches, `tests/`, `benchmarks/`, `scripts/` and
docs are excluded. The image cannot see your local `.env` file.

## Build locally

```bash
git clone https://github.com/Apoorva5544/Agentmesh.git && cd Agentmesh

# Plain build
docker build -t agentmesh:local .

# With traceable OCI metadata
docker build \
  --build-arg VERSION=0.1.0 \
  --build-arg VCS_REF=$(git rev-parse --short HEAD) \
  -t agentmesh:0.1.0 .
```

Inspect the result:

```bash
docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' agentmesh:local
docker run --rm --entrypoint python agentmesh:local -c \
  "from app.main import app; print(sorted(app.openapi()['paths'])[:3])"
```

The second command only imports the app; it does not need Postgres or Redis.

## Run the image

### Full local stack (recommended)

The repository's `docker-compose.yml` supplies Postgres, Redis, the gateway and
an optional Ollama service. Compose overrides `DATABASE_URL` and `REDIS_URL` for
the `api` service so the container addresses resolve correctly.

```bash
cp .env.example .env
docker compose --profile local-llm up -d
docker compose exec ollama ollama pull qwen2:7b
curl -fsS http://localhost:8000/health
# {"status":"ok","database":"ok"}
docker compose down
```

Without the `local-llm` profile, Ollama is not started; supply hosted-provider
keys in `.env` instead:

```bash
docker compose up -d api postgres redis
```

### Standalone container against external services

```bash
docker run --rm -d --name agentmesh -p 8000:8000 \
  --env-file .env \
  -e DATABASE_URL='postgresql://agentmesh:agentmesh@host.docker.internal:5432/agentmesh' \
  -e REDIS_URL='redis://host.docker.internal:6379/0' \
  agentmesh:local

curl -fsS http://localhost:8000/health
docker rm -f agentmesh
```

`host.docker.internal` works on Docker Desktop. On Linux, add
`--add-host=host.docker.internal:host-gateway`. Note that `/health` queries
Postgres, so the container stays unhealthy until the database is reachable —
this is expected, not a broken image. Provider URLs such as
`http://localhost:11434` also refer to the container itself; use a reachable
host name such as `host.docker.internal`.

## Publish to your own Docker Hub

### Option A: plain Docker CLI

```bash
docker login                        # your own Docker Hub account
docker tag agentmesh:local <your-user>/agentmesh:0.1.0
docker tag agentmesh:local <your-user>/agentmesh:latest
docker push <your-user>/agentmesh:0.1.0
docker push <your-user>/agentmesh:latest

# Verify from a clean local image cache
docker pull <your-user>/agentmesh:0.1.0
```

Create the destination repository in Docker Hub first if your account does not
auto-create repositories on first push. Use your own namespace; the workflow
does not hard-code a publisher account.

### Option B: GitHub Actions

[`.github/workflows/docker.yml`](../.github/workflows/docker.yml) builds and
smoke-tests the image on every pull request and push, and additionally pushes
it on pushes to `main`, `v*` tags, published releases, and manual dispatch —
**but only if you configure secrets in your own fork/repository**.

| Setting | Kind | Required | Meaning |
|---|---|---|---|
| `DOCKERHUB_USERNAME` | repository secret | yes, to push | Your Docker Hub user or organisation |
| `DOCKERHUB_TOKEN` | repository secret | yes, to push | A Docker Hub access token with write access; do not use your account password |
| `DOCKER_IMAGE_NAME` | repository variable | no | Image name inside your namespace (default `agentmesh`) |

Without both secrets, the workflow still builds the image and runs an import/route
smoke test, then logs that publishing was skipped. GitHub does not expose
secrets to pull requests from forks, so those runs are build-only by design.

Resulting tags when secrets are present:

| Event | Tags pushed |
|---|---|
| Push to `main` | `latest` and `sha-<short>` |
| Push of a `v*` tag | the tag name (for example `v0.1.0`) and `sha-<short>` |
| Published release | the release tag and `sha-<short>` |

Run a published image:

```bash
docker pull <your-user>/agentmesh:latest
docker run --rm -p 8000:8000 --env-file .env <your-user>/agentmesh:latest
```

The workflow builds the native `linux/amd64` (or runner) platform only. If you
need multi-architecture images, add `docker/setup-qemu-action` and a
`platforms:` list to the build steps in your fork.

## What is deliberately not provided

- No multi-architecture, scanned or signed image. The published
  `apoorva010/agentmesh` tags are a single-platform convenience build.
- No credentials, registry tokens or CI secrets in the repository.
- No claim that a pushed image is vulnerability-scanned or signed. Add your own
  scanning/signing steps if you publish for others.
- No secret-manager integration; pass provider keys and database URLs at run
  time, and prefer Docker/Kubernetes secrets over `--env-file` in production.

Build and runtime evidence is recorded in [`CLAIM_AUDIT.md`](CLAIM_AUDIT.md).
