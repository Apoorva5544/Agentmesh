# syntax=docker/dockerfile:1

FROM python:3.12-slim

# Optional metadata, visible in `docker inspect` and registry UIs:
#   docker build --build-arg VERSION=0.1.0 --build-arg VCS_REF=$(git rev-parse --short HEAD) .
ARG VERSION=dev
ARG VCS_REF=unknown
ARG BUILD_DATE=unknown

LABEL org.opencontainers.image.title="AgentMesh" \
      org.opencontainers.image.description="LLM gateway and agent control plane with OpenAI-compatible routing, semantic caching, guardrails, budgets and usage tracking." \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.source="https://github.com/Apoorva5544/Agentmesh" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Run as an unprivileged user. Create it before COPY so shipped files are owned
# by the same account that the server runs as.
RUN groupadd --system appuser \
    && useradd --system --gid appuser --home-dir /app --no-create-home --shell /usr/sbin/nologin appuser

# app/ includes templates/ and static/, which FastAPI reads at runtime.
COPY --chown=appuser:appuser app ./app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.getenv('PORT', '8000') + '/health', timeout=5).read()"]

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port \"${PORT:-8000}\""]
