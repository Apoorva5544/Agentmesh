import uuid
from typing import AsyncIterator

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.auth import virtual_key_id
from app.dependencies import container
from app.gateway import BudgetBlocked, ChatGateway
from app.ratelimit import RateLimitExceeded
from app.schemas import (
    AnthropicMessagesRequest,
    AnthropicMessagesResponse,
    AnthropicTextBlock,
    ChatMessage,
    ChatCompletionRequest,
    ChatCompletionResponse,
    EmbeddingData,
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingUsage,
    ModelListResponse,
)
from app.sse import chat_delta, done, sse_error
from app.sse import GatewayStreamError
from app.tokenizer import count_tokens

gateway = ChatGateway(container)
router = APIRouter(tags=["chat"])

# Static discovery catalog for OpenAI- and Anthropic-compatible clients. These
# are model IDs the gateway can route; availability still depends on provider
# keys / a running Ollama instance.
MODEL_CATALOG = (
    ("ollama/qwen2:7b", "ollama"),
    ("gpt-4o", "openai"),
    ("gpt-4o-mini", "openai"),
    ("claude-3-5-sonnet-latest", "anthropic"),
    ("claude-3-5-haiku-latest", "anthropic"),
)


async def _authorize(request: Request) -> str:
    """Authenticate the tenant and charge one rate-limit token."""
    identity = await container.auth.require_tenant(request)
    try:
        await container.limiter.enforce(identity)
    except RateLimitExceeded as exc:
        raise HTTPException(
            status_code=429,
            detail={"error": "rate_limited", "retry_after_seconds": round(exc.retry_after, 3)},
            headers={"Retry-After": str(round(exc.retry_after, 3))},
        ) from exc
    return identity


def _budget_error(agent_id: str, verdict) -> HTTPException:
    detail = {
        "error": "budget exhausted",
        "agent_id": agent_id,
        "monthly_spend_inr": verdict.spend_inr,
        "monthly_budget_inr": verdict.budget_inr,
        "status": verdict.status,
    }
    scope = getattr(verdict, "scope", "agent")
    key_id = getattr(verdict, "key_id", None)
    if scope == "key" and key_id is not None:
        detail["scope"] = "key"
        detail["key_id"] = key_id
    return HTTPException(status_code=402, detail=detail)


async def _sse_stream(
    payload: ChatCompletionRequest, identity: str = "local"
) -> AsyncIterator[str]:
    event_id = f"chatcmpl-{uuid.uuid4().hex}"
    try:
        async for delta in gateway.stream(payload, identity):
            yield chat_delta(event_id, payload.model or "auto", delta)
    except GatewayStreamError as exc:
        yield sse_error(str(exc))
    finally:
        yield done()


@router.post("/v1/chat/completions")
async def chat_completions(payload: ChatCompletionRequest, request: Request):
    identity = await _authorize(request)

    if payload.stream:
        if payload.response_format and payload.response_format.type == "json_schema":
            raise HTTPException(
                status_code=400,
                detail="response_format.type=json_schema is not supported with stream=true; validate on the non-streaming path",
            )
        verdict = await container.budgets.evaluate(
            payload.agent_id or "default", key_id=virtual_key_id(identity)
        )
        if verdict.status == "blocked":
            raise _budget_error(payload.agent_id or "default", verdict)
        return StreamingResponse(
            _sse_stream(payload, identity), media_type="text/event-stream"
        )

    try:
        return ChatCompletionResponse(**await gateway.complete(payload, identity))
    except BudgetBlocked as exc:
        raise _budget_error(payload.agent_id or "default", exc.verdict) from exc


# ------------------------------------------------------------- OpenAI compatibility
@router.get("/v1/models")
async def models(request: Request) -> ModelListResponse:
    await _authorize(request)
    return ModelListResponse(
        data=[
            {"id": model_id, "owned_by": owned_by}
            for model_id, owned_by in MODEL_CATALOG
        ]
    )


@router.post("/v1/embeddings")
async def embeddings(payload: EmbeddingRequest, request: Request) -> EmbeddingResponse:
    await _authorize(request)
    texts = [payload.input] if isinstance(payload.input, str) else payload.input
    if not texts:
        raise HTTPException(status_code=400, detail="input must not be empty")

    data = [
        EmbeddingData(
            index=index,
            embedding=[float(value) for value in container.embeddings.embed(text)],
        )
        for index, text in enumerate(texts)
    ]
    tokens = sum(count_tokens(text, payload.model) for text in texts)
    return EmbeddingResponse(
        model=payload.model,
        data=data,
        usage=EmbeddingUsage(prompt_tokens=tokens, total_tokens=tokens),
    )


# ----------------------------------------------------------- Anthropic compatibility
def _anthropic_text(content: str | list[AnthropicTextBlock]) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(block.text for block in content)


@router.post("/v1/messages")
async def messages(
    payload: AnthropicMessagesRequest, request: Request
) -> AnthropicMessagesResponse:
    identity = await _authorize(request)

    # gateway.stream emits OpenAI-style chat.completion.chunk events and there
    # is no Anthropic SSE event mapper yet. Refuse streaming explicitly rather
    # than return events an Anthropic client cannot parse. Non-streamed calls
    # go through the same gateway pipeline as /v1/chat/completions.
    if payload.stream:
        raise HTTPException(
            status_code=400,
            detail=(
                "stream=true is not supported on /v1/messages; "
                "use /v1/chat/completions with stream=true"
            ),
        )

    chat_messages: list[ChatMessage] = []
    if payload.system:
        chat_messages.append(ChatMessage(role="system", content=payload.system))
    chat_messages.extend(
        ChatMessage(role=message.role, content=_anthropic_text(message.content))
        for message in payload.messages
    )
    chat_request = ChatCompletionRequest(
        model=payload.model,
        messages=chat_messages,
        max_tokens=payload.max_tokens,
        stream=False,
    )

    try:
        result = await gateway.complete(chat_request, identity)
    except BudgetBlocked as exc:
        raise _budget_error(chat_request.agent_id or "default", exc.verdict) from exc

    return AnthropicMessagesResponse(
        id=f"msg_{uuid.uuid4().hex}",
        content=[{"type": "text", "text": result["content"]}],
        model=result.get("model") or payload.model,
        usage={
            "input_tokens": result["prompt_tokens"],
            "output_tokens": result["completion_tokens"],
        },
    )
