"""Contract tests for the OpenAI- and Anthropic-compatible endpoints."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import app.routers.chat as chat_router
from app.gateway import BudgetBlocked
from app.ratelimit import RateLimitExceeded
from app.schemas import ChatCompletionRequest
from app.tokenizer import count_tokens

MODEL = "claude-3-5-sonnet-latest"
EMBEDDING_MODEL = "text-embedding-3-small"
COMPLETION = {
    "id": "chatcmpl-test",
    "provider": "anthropic",
    "model": MODEL,
    "content": "Bonjour",
    "cache_hit": False,
    "prompt_tokens": 12,
    "compressed_prompt_tokens": 12,
    "completion_tokens": 3,
    "tokens_saved": 0,
    "routing_reason": "explicit",
    "run_id": "run-test",
    "agent_id": "default",
    "estimated_cost_inr": 0.0,
    "estimated_cost_usd": 0.0,
    "estimated_cost_saved_inr": 0.0,
}


@pytest.fixture
def client(monkeypatch):
    """Router under test with auth, limiter, embeddings and gateway stubbed."""
    application = FastAPI()
    application.include_router(chat_router.router)
    seen = {"limits": [], "embeddings": [], "gateway_calls": []}

    async def require_tenant(request):
        return "tenant-a"

    async def allow(identity):
        seen["limits"].append(identity)

    async def complete(payload, identity):
        seen["gateway_calls"].append((payload, identity))
        return dict(COMPLETION)

    def embed(text):
        seen["embeddings"].append(text)
        return [0.25, -0.5, 0.75]

    monkeypatch.setattr(chat_router.container.auth, "require_tenant", require_tenant)
    monkeypatch.setattr(chat_router.container.limiter, "enforce", allow)
    monkeypatch.setattr(chat_router.container.embeddings, "embed", embed)
    monkeypatch.setattr(chat_router.gateway, "complete", complete)
    return TestClient(application), seen


def messages_body(**overrides):
    body = {
        "model": MODEL,
        "max_tokens": 77,
        "system": "Be brief.",
        "messages": [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": [{"type": "text", "text": "second"}]},
        ],
    }
    body.update(overrides)
    return body


# ------------------------------------------------------------------- /v1/models
def test_models_response_shape(client) -> None:
    http, _ = client
    response = http.get("/v1/models")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"object", "data"}
    assert body["object"] == "list"
    ids = {card["id"] for card in body["data"]}
    assert {
        "ollama/qwen2:7b",
        "gpt-4o",
        "gpt-4o-mini",
        "claude-3-5-sonnet-latest",
        "claude-3-5-haiku-latest",
    } <= ids
    for card in body["data"]:
        assert set(card) == {"id", "object", "owned_by"}
        assert card["object"] == "model"
        assert card["owned_by"] in {"ollama", "openai", "anthropic"}


# --------------------------------------------------------------- /v1/embeddings
def test_embeddings_response_shape(client) -> None:
    http, seen = client
    texts = ["hello world", "second input"]
    response = http.post(
        "/v1/embeddings", json={"model": EMBEDDING_MODEL, "input": texts}
    )

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"object", "model", "data", "usage"}
    assert body["object"] == "list"
    assert body["model"] == EMBEDDING_MODEL
    assert len(body["data"]) == 2
    assert [item["index"] for item in body["data"]] == [0, 1]
    for item in body["data"]:
        assert set(item) == {"object", "index", "embedding"}
        assert item["object"] == "embedding"
        assert item["embedding"] == [0.25, -0.5, 0.75]
    expected_tokens = sum(count_tokens(text, EMBEDDING_MODEL) for text in texts)
    assert body["usage"] == {
        "prompt_tokens": expected_tokens,
        "total_tokens": expected_tokens,
    }
    assert seen["embeddings"] == texts


def test_embeddings_accepts_single_string(client) -> None:
    http, seen = client
    response = http.post(
        "/v1/embeddings", json={"model": EMBEDDING_MODEL, "input": "hello world"}
    )

    assert response.status_code == 200
    body = response.json()
    assert [item["index"] for item in body["data"]] == [0]
    assert len(body["data"][0]["embedding"]) == 3
    assert seen["embeddings"] == ["hello world"]


def test_embeddings_returns_429_with_chat_rate_limit_shape(client, monkeypatch) -> None:
    http, seen = client

    async def reject(identity):
        raise RateLimitExceeded(identity, retry_after=1.25)

    monkeypatch.setattr(chat_router.container.limiter, "enforce", reject)
    response = http.post(
        "/v1/embeddings", json={"model": EMBEDDING_MODEL, "input": "hello world"}
    )

    assert response.status_code == 429
    assert response.json()["detail"] == {
        "error": "rate_limited",
        "retry_after_seconds": 1.25,
    }
    assert response.headers["Retry-After"] == "1.25"
    assert seen["embeddings"] == []


# ----------------------------------------------------------------- /v1/messages
def test_messages_response_shape_and_gateway_mapping(client) -> None:
    http, seen = client
    response = http.post("/v1/messages", json=messages_body())

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "id", "type", "role", "content", "model", "stop_reason", "usage"
    }
    assert body["id"].startswith("msg_")
    assert body["type"] == "message"
    assert body["role"] == "assistant"
    assert body["content"] == [{"type": "text", "text": "Bonjour"}]
    assert body["model"] == MODEL
    assert body["stop_reason"] == "end_turn"
    assert body["usage"] == {"input_tokens": 12, "output_tokens": 3}

    assert len(seen["gateway_calls"]) == 1
    payload, identity = seen["gateway_calls"][0]
    assert isinstance(payload, ChatCompletionRequest)
    assert payload.model == MODEL
    assert payload.max_tokens == 77
    assert payload.stream is False
    assert [(message.role, message.content) for message in payload.messages] == [
        ("system", "Be brief."),
        ("user", "first"),
        ("assistant", "second"),
    ]
    assert identity == "tenant-a"


def test_messages_text_blocks_without_system(client) -> None:
    http, seen = client
    response = http.post(
        "/v1/messages",
        json=messages_body(
            system=None,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "alpha"},
                        {"type": "text", "text": "beta"},
                    ],
                }
            ],
        ),
    )

    assert response.status_code == 200
    payload, _ = seen["gateway_calls"][0]
    assert [(message.role, message.content) for message in payload.messages] == [
        ("user", "alpha\nbeta")
    ]


def test_messages_budget_blocked_returns_402(client, monkeypatch) -> None:
    http, _ = client
    verdict = SimpleNamespace(
        spend_inr=1200.0, budget_inr=1000.0, status="blocked"
    )

    async def blocked(payload, identity):
        raise BudgetBlocked(verdict)

    monkeypatch.setattr(chat_router.gateway, "complete", blocked)
    response = http.post("/v1/messages", json=messages_body())

    assert response.status_code == 402
    assert response.json()["detail"] == {
        "error": "budget exhausted",
        "agent_id": "default",
        "monthly_spend_inr": 1200.0,
        "monthly_budget_inr": 1000.0,
        "status": "blocked",
    }


def test_key_scoped_budget_error_is_returned(client, monkeypatch) -> None:
    http, _ = client
    verdict = SimpleNamespace(
        spend_inr=0.6, budget_inr=0.5, status="blocked", scope="key", key_id=12
    )

    async def blocked(payload, identity):
        raise BudgetBlocked(verdict)

    monkeypatch.setattr(chat_router.gateway, "complete", blocked)
    response = http.post("/v1/messages", json=messages_body())

    assert response.status_code == 402
    assert response.json()["detail"] == {
        "error": "budget exhausted",
        "agent_id": "default",
        "monthly_spend_inr": 0.6,
        "monthly_budget_inr": 0.5,
        "status": "blocked",
        "scope": "key",
        "key_id": 12,
    }


def test_messages_stream_returns_clear_400(client) -> None:
    http, seen = client
    response = http.post("/v1/messages", json=messages_body(stream=True))

    assert response.status_code == 400
    assert "/v1/chat/completions" in response.json()["detail"]
    assert seen["gateway_calls"] == []


# ----------------------------------------------------------- shared auth + limit
@pytest.mark.parametrize(
    "method,path,body",
    [
        ("get", "/v1/models", None),
        ("post", "/v1/embeddings", {"model": EMBEDDING_MODEL, "input": "hello world"}),
        ("post", "/v1/messages", messages_body()),
    ],
)
def test_compat_endpoints_enforce_rate_limit(client, method, path, body) -> None:
    http, seen = client
    response = getattr(http, method)(path, json=body) if body else getattr(http, method)(path)

    assert response.status_code == 200
    assert seen["limits"] == ["tenant-a"]


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("get", "/v1/models", None),
        ("post", "/v1/embeddings", {"model": EMBEDDING_MODEL, "input": "hello world"}),
        ("post", "/v1/messages", messages_body()),
    ],
)
def test_compat_endpoints_require_auth(client, monkeypatch, method, path, body) -> None:
    http, seen = client

    async def reject(request):
        raise HTTPException(status_code=401, detail="invalid API key")

    monkeypatch.setattr(chat_router.container.auth, "require_tenant", reject)
    response = getattr(http, method)(path, json=body) if body else getattr(http, method)(path)

    assert response.status_code == 401
    assert response.json()["detail"] == "invalid API key"
    assert seen["limits"] == []
    assert seen["gateway_calls"] == []
