"""Unit tests for MCP endpoint validation, registry behaviour, and routes."""

import json
import socket

import fakeredis.aioredis as fakeaioredis
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis.exceptions import RedisError

import app.mcp.client as mcp_client
import app.routers.mcp as mcp_routes
from app.mcp.client import (
    LocalExecutor,
    MCPClient,
    MCPEndpointError,
    MCPError,
    MCPTimeout,
    validate_mcp_endpoint,
)
from app.mcp.registry import MCPRegistry, RateLimited

PUBLIC_IP = "93.184.216.34"


def patch_dns(monkeypatch, *addresses: str):
    """Resolve every host to fixed addresses without touching real DNS."""

    def getaddrinfo(host, port):
        return [
            (
                socket.AF_INET6 if ":" in address else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (address, port),
            )
            for address in addresses
        ]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return getaddrinfo


def forbid_dns(monkeypatch):
    def getaddrinfo(host, port):
        raise AssertionError("DNS should not be queried for this endpoint")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


# --------------------------------------------------------------- validation
def test_public_https_endpoint_allowed(monkeypatch) -> None:
    patch_dns(monkeypatch, PUBLIC_IP)
    assert validate_mcp_endpoint("https://mcp.example.com/mcp") is None


def test_builtin_local_allowed_without_dns(monkeypatch) -> None:
    forbid_dns(monkeypatch)
    assert validate_mcp_endpoint("builtin://local") is None


@pytest.mark.parametrize(
    ("endpoint", "address"),
    [
        ("http://127.0.0.1:8000/mcp", "127.0.0.1"),
        ("http://localhost:8000/mcp", "127.0.0.1"),
        ("http://169.254.169.254/latest/meta-data", "169.254.169.254"),
        ("https://internal.example.com/mcp", "10.0.0.5"),
        ("http://[::1]:8000/mcp", "::1"),
        ("https://mapped.example.com/mcp", "::ffff:127.0.0.1"),
        ("https://unspecified.example.com/mcp", "0.0.0.0"),
        ("https://multicast.example.com/mcp", "224.0.0.1"),
        ("https://reserved.example.com/mcp", "240.0.0.1"),
    ],
)
def test_disallowed_addresses_rejected(monkeypatch, endpoint, address) -> None:
    patch_dns(monkeypatch, address)
    with pytest.raises(MCPEndpointError, match="disallowed address"):
        validate_mcp_endpoint(endpoint)


def test_every_resolved_address_must_be_public(monkeypatch) -> None:
    patch_dns(monkeypatch, PUBLIC_IP, "10.1.2.3")
    with pytest.raises(MCPEndpointError, match="disallowed address"):
        validate_mcp_endpoint("https://mcp.example.com/mcp")


@pytest.mark.parametrize(
    "endpoint",
    ["file:///etc/passwd", "ftp://mcp.example.com", "builtin://other", "/relative/path", ""],
)
def test_non_http_schemes_rejected(monkeypatch, endpoint) -> None:
    forbid_dns(monkeypatch)
    with pytest.raises(MCPEndpointError):
        validate_mcp_endpoint(endpoint)


@pytest.mark.parametrize("endpoint", ["http:///mcp", "https://"])
def test_missing_hostname_rejected(monkeypatch, endpoint) -> None:
    forbid_dns(monkeypatch)
    with pytest.raises(MCPEndpointError, match="must include a hostname"):
        validate_mcp_endpoint(endpoint)


def test_userinfo_rejected(monkeypatch) -> None:
    forbid_dns(monkeypatch)
    with pytest.raises(MCPEndpointError, match="must not contain userinfo"):
        validate_mcp_endpoint("https://user:secret@mcp.example.com/mcp")


def test_dns_failure_rejected(monkeypatch) -> None:
    def fail(host, port):
        raise socket.gaierror("name resolution failed")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    with pytest.raises(MCPEndpointError, match="could not resolve"):
        validate_mcp_endpoint("https://missing.example.com/mcp")


def test_opt_in_allows_private_endpoints(monkeypatch) -> None:
    patch_dns(monkeypatch, "127.0.0.1")
    assert validate_mcp_endpoint("http://127.0.0.1:8000/mcp", allow_private=True) is None


def test_client_validates_endpoint_on_construction(monkeypatch) -> None:
    patch_dns(monkeypatch, "127.0.0.1")
    with pytest.raises(MCPEndpointError, match="disallowed address"):
        MCPClient("http://127.0.0.1:8000/mcp")


async def test_client_accepts_validated_public_endpoint(monkeypatch) -> None:
    patch_dns(monkeypatch, PUBLIC_IP)
    client = MCPClient("https://mcp.example.com/mcp", auth_type="bearer", auth_token="t")
    assert client.endpoint == "https://mcp.example.com/mcp"
    assert client._client.headers["Authorization"] == "Bearer t"
    await client.close()


def client_with_transport(monkeypatch, handler):
    patch_dns(monkeypatch, PUBLIC_IP)
    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        mcp_client.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(transport=transport, **kwargs),
    )
    return MCPClient("https://mcp.example.com/mcp")


async def test_client_rpc_list_and_call(monkeypatch) -> None:
    methods = []

    def handler(request):
        payload = json.loads(request.content)
        assert payload["jsonrpc"] == "2.0"
        methods.append(payload["method"])
        if payload["method"] == "tools/list":
            return httpx.Response(200, json={"result": {"tools": [{"name": "echo"}]}})
        return httpx.Response(
            200,
            json={
                "result": {
                    "content": [
                        {"type": "text", "text": "first"},
                        {"type": "resource", "resource": {"text": "second"}},
                    ]
                }
            },
        )

    client = client_with_transport(monkeypatch, handler)
    try:
        assert await client.list_tools() == [{"name": "echo"}]
        result = await client.call("echo", {"text": "hi"})
        assert result["content"] == "first\nsecond"
        assert methods == ["tools/list", "tools/call"]
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(200, json={"error": {"message": "boom"}}), "boom"),
        (httpx.Response(200, text="not json"), "non-JSON"),
        (httpx.Response(202, json={}), "long-running"),
    ],
)
async def test_client_maps_bad_responses_to_mcp_errors(monkeypatch, response, message) -> None:
    client = client_with_transport(monkeypatch, lambda request: response)
    try:
        with pytest.raises(MCPError, match=message):
            await client.list_tools()
    finally:
        await client.close()


async def test_client_maps_timeout_to_mcp_timeout(monkeypatch) -> None:
    def timeout(request):
        raise httpx.TimeoutException("slow server")

    client = client_with_transport(monkeypatch, timeout)
    try:
        with pytest.raises(MCPTimeout, match="slow server"):
            await client.call("echo")
    finally:
        await client.close()


async def test_client_maps_tool_error_result(monkeypatch) -> None:
    client = client_with_transport(
        monkeypatch,
        lambda request: httpx.Response(
            200, json={"result": {"isError": True, "content": [{"type": "text", "text": "bad"}]}}
        ),
    )
    try:
        with pytest.raises(MCPError, match="bad"):
            await client.call("echo")
    finally:
        await client.close()


async def test_local_executor_unknown_tool() -> None:
    with pytest.raises(MCPError, match="unknown local tool"):
        await LocalExecutor().call("missing")


# ----------------------------------------------------------------- fakes
class FakeDB:
    def __init__(self, rows=None) -> None:
        self.rows = {row["name"]: dict(row) for row in rows or []}
        self.health: dict[str, str] = {}
        self.deleted: list[str] = []

    async def upsert_server(self, **fields) -> dict:
        self.rows[fields["name"]] = dict(fields)
        return dict(fields)

    async def get_server(self, name: str) -> dict | None:
        return dict(self.rows[name]) if name in self.rows else None

    async def list_servers(self) -> list[dict]:
        return [dict(row) for row in self.rows.values()]

    async def mark_health(self, name: str, health: str) -> None:
        self.health[name] = health

    async def delete_server(self, name: str) -> None:
        self.rows.pop(name, None)
        self.deleted.append(name)


class BrokenRedis:
    async def incr(self, key):
        raise RedisError("redis down")


class FakeClient:
    def __init__(self, content="hello", tools=None, error=None) -> None:
        self.content = content
        self.tools = tools or []
        self.error = error
        self.calls: list[tuple] = []

    async def list_tools(self) -> list[dict]:
        if self.error:
            raise self.error
        return self.tools

    async def call(self, name, arguments) -> dict:
        self.calls.append((name, arguments))
        if self.error:
            raise self.error
        return {"content": self.content}


def make_registry(monkeypatch, rows=None, redis=None, allow_private_endpoints=False):
    patch_dns(monkeypatch, PUBLIC_IP)
    return MCPRegistry(
        FakeDB(rows),
        redis or fakeaioredis.FakeRedis(),
        allow_private_endpoints=allow_private_endpoints,
    )


def registration(endpoint="https://mcp.example.com/mcp", **overrides) -> dict:
    return {
        "name": "svc",
        "endpoint": endpoint,
        "description": "test server",
        "auth_type": "none",
        "auth_token": None,
        "rate_limit_rpm": 60,
        "cost_per_call_inr": 1.5,
        "timeout_ms": 15000,
        "enabled": True,
        **overrides,
    }


# ---------------------------------------------------------------- registry
async def test_register_validates_then_persists(monkeypatch) -> None:
    registry = make_registry(monkeypatch)
    row = await registry.register(registration())
    assert row["endpoint"] == "https://mcp.example.com/mcp"
    assert registry.db.rows["svc"]["endpoint"] == "https://mcp.example.com/mcp"
    assert registry.db.health["svc"] == "registered"


async def test_register_rejects_private_endpoint_without_writing(monkeypatch) -> None:
    patch_dns(monkeypatch, "127.0.0.1")
    registry = MCPRegistry(FakeDB(), fakeaioredis.FakeRedis())
    with pytest.raises(MCPEndpointError, match="disallowed address"):
        await registry.register(registration("http://127.0.0.1:8000/mcp"))
    assert registry.db.rows == {}


async def test_register_opt_in_allows_private_endpoint(monkeypatch) -> None:
    patch_dns(monkeypatch, "169.254.169.254")
    registry = MCPRegistry(
        FakeDB(), fakeaioredis.FakeRedis(), allow_private_endpoints=True
    )
    row = await registry.register(registration("http://169.254.169.254/mcp"))
    assert row["endpoint"] == "http://169.254.169.254/mcp"


async def test_client_for_rejects_poisoned_row(monkeypatch) -> None:
    registry = make_registry(monkeypatch)
    row = registration("http://10.0.0.5/mcp")
    patch_dns(monkeypatch, "10.0.0.5")
    with pytest.raises(MCPEndpointError, match="disallowed address"):
        registry._client_for(row)


async def test_list_servers_returns_registered_rows(monkeypatch) -> None:
    registry = make_registry(monkeypatch, rows=[registration(), registration(name="other")])
    rows = await registry.list_servers()
    assert [row["name"] for row in rows] == ["svc", "other"]
    assert await registry.get("svc") is not None
    assert await registry.get("missing") is None


async def test_builtin_local_is_executed_in_process(monkeypatch) -> None:
    registry = make_registry(monkeypatch)
    await registry.register(registration("builtin://local"))
    client = registry._client_for(registry.db.rows["svc"])
    assert isinstance(client, LocalExecutor)
    assert {tool["name"] for tool in await client.list_tools()} == {"echo", "now"}
    result = await registry.invoke("svc", "echo", {"text": "hi"})
    assert result["ok"] is True
    assert result["content"] == "ok"
    assert registry.db.health["svc"] == "ok"


async def test_health_reports_success_and_client_error(monkeypatch) -> None:
    registry = make_registry(monkeypatch)
    await registry.register(registration())
    fake = FakeClient(tools=[{"name": "echo"}])
    registry._clients["svc"] = fake
    ok = await registry.health("svc")
    assert ok["ok"] is True
    assert ok["tools"] == 1
    assert registry.db.health["svc"] == "ok"

    fake.error = MCPError("tool discovery failed")
    bad = await registry.health("svc")
    assert bad["ok"] is False
    assert bad["health"] == "error"
    assert bad["error"] == "tool discovery failed"
    assert registry.db.health["svc"] == "error: tool discovery failed"


async def test_health_unknown_server(monkeypatch) -> None:
    registry = make_registry(monkeypatch)
    result = await registry.health("missing")
    assert result == {
        "name": "missing",
        "ok": False,
        "health": "unknown",
        "error": "not registered",
    }


async def test_invoke_success_and_error_result(monkeypatch) -> None:
    registry = make_registry(monkeypatch)
    await registry.register(registration())
    fake = FakeClient()
    registry._clients["svc"] = fake

    result = await registry.invoke("svc", "echo", {"text": "hi"})
    assert result["ok"] is True
    assert result["content"] == "hello"
    assert result["error"] is None
    assert result["cost_inr"] == 1.5
    assert result["retried"] is False
    assert fake.calls == [("echo", {"text": "hi"})]
    assert registry.db.health["svc"] == "ok"

    fake.error = MCPError("tool exploded")
    failed = await registry.invoke("svc", "echo", None)
    assert failed["ok"] is False
    assert failed["error"] == "tool exploded"
    assert failed["content"] == ""
    assert registry.db.health["svc"] == "error: tool exploded"


async def test_invoke_retries_transport_failure_once(monkeypatch) -> None:
    registry = make_registry(monkeypatch)
    await registry.register(registration())

    class FlakyClient:
        def __init__(self):
            self.attempts = 0

        async def call(self, name, arguments):
            self.attempts += 1
            if self.attempts == 1:
                raise RuntimeError("connection reset")
            return {"content": "recovered"}

    registry._clients["svc"] = FlakyClient()
    result = await registry.invoke("svc", "echo", None)
    assert result["ok"] is True
    assert result["content"] == "recovered"
    assert result["retried"] is True


async def test_invoke_rejects_unknown_and_disabled_servers(monkeypatch) -> None:
    registry = make_registry(monkeypatch)
    with pytest.raises(MCPError, match="not registered"):
        await registry.invoke("missing", "echo", None)
    await registry.register(registration(enabled=False))
    with pytest.raises(MCPError, match="disabled"):
        await registry.invoke("svc", "echo", None)


async def test_invoke_enforces_rate_limit(monkeypatch) -> None:
    registry = make_registry(monkeypatch)
    await registry.register(registration(rate_limit_rpm=1))
    registry._clients["svc"] = FakeClient()
    assert (await registry.invoke("svc", "echo", None))["ok"] is True
    with pytest.raises(RateLimited, match="exceeded 1 requests/minute"):
        await registry.invoke("svc", "echo", None)


async def test_invoke_rate_limit_fails_open(monkeypatch) -> None:
    registry = make_registry(monkeypatch, redis=BrokenRedis())
    await registry.register(registration())
    registry._clients["svc"] = FakeClient()
    result = await registry.invoke("svc", "echo", None)
    assert result["ok"] is True
    assert result["content"] == "hello"


async def test_delete_closes_cached_client(monkeypatch) -> None:
    registry = make_registry(monkeypatch)
    await registry.register(registration())
    client = registry._client_for(registry.db.rows["svc"])
    assert isinstance(client, MCPClient)
    closed = False

    async def close():
        nonlocal closed
        closed = True

    client.close = close
    await registry.delete("svc")
    assert closed is True
    assert registry.db.deleted == ["svc"]
    assert registry._clients == {}


# ------------------------------------------------------------------ routes
class FakeRouteRegistry:
    def __init__(self, invoke_result=None, invoke_error=None) -> None:
        self.rows = [{"name": "svc", "endpoint": "builtin://local"}]
        self.registered: list[dict] = []
        self.invocations: list[tuple] = []
        self.invoke_result = invoke_result
        self.invoke_error = invoke_error

    async def register(self, fields: dict) -> dict:
        self.registered.append(dict(fields))
        return {**fields, "last_health": "registered"}

    async def list_servers(self) -> list[dict]:
        return self.rows

    async def health_all(self) -> list[dict]:
        return [{"name": "svc", "ok": True, "health": "ok", "tools": 1}]

    async def health(self, name: str) -> dict:
        return {"name": name, "ok": True, "health": "ok", "tools": 1}

    async def invoke(self, name: str, tool: str, arguments: dict | None) -> dict:
        self.invocations.append((name, tool, arguments))
        if self.invoke_error:
            raise self.invoke_error
        if self.invoke_result is not None:
            return self.invoke_result
        return {
            "ok": True,
            "server": name,
            "tool": tool,
            "content": "done",
            "error": None,
            "cost_inr": 0.5,
            "latency_ms": 2,
            "retried": False,
        }


class FakeRouteDB:
    def __init__(self) -> None:
        self.runs: list[tuple] = []
        self.steps: list[tuple] = []
        self.totals: list[str] = []

    async def create_run(self, run_id, agent_id) -> None:
        self.runs.append((run_id, agent_id))

    async def add_trace_step(self, run_id, step) -> None:
        self.steps.append((run_id, step))

    async def update_run_totals(self, run_id) -> None:
        self.totals.append(run_id)


def route_client(monkeypatch, registry):
    app = FastAPI()
    app.include_router(mcp_routes.router)

    async def allow(request):
        return "tester"

    monkeypatch.setattr(mcp_routes.container.auth, "require_admin", allow)
    monkeypatch.setattr(mcp_routes.container.auth, "require_tenant", allow)
    monkeypatch.setattr(mcp_routes.container, "mcp", registry)
    monkeypatch.setattr(mcp_routes.container, "db", FakeRouteDB())
    return TestClient(app), mcp_routes.container.db


def test_register_route_payload(monkeypatch) -> None:
    client, _ = route_client(monkeypatch, FakeRouteRegistry())
    response = client.post(
        "/v1/mcp/registry",
        json={"name": "svc", "endpoint": "builtin://local"},
    )
    assert response.status_code == 200
    assert response.json()["last_health"] == "registered"
    registered = mcp_routes.container.mcp.registered[0]
    assert registered["endpoint"] == "builtin://local"
    assert registered["rate_limit_rpm"] == 60
    assert registered["enabled"] is True


def test_register_route_returns_400_for_invalid_endpoint(monkeypatch) -> None:
    class RejectingRegistry:
        async def register(self, fields):
            raise MCPEndpointError("blocked private endpoint")

    client, _ = route_client(monkeypatch, RejectingRegistry())
    response = client.post(
        "/v1/mcp/registry",
        json={"name": "svc", "endpoint": "http://169.254.169.254/latest/meta-data"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "blocked private endpoint"


def test_list_and_health_routes(monkeypatch) -> None:
    registry = FakeRouteRegistry()
    client, _ = route_client(monkeypatch, registry)
    listed = client.get("/v1/mcp/registry")
    assert listed.status_code == 200
    assert listed.json() == registry.rows

    all_health = client.get("/v1/mcp/health")
    assert all_health.status_code == 200
    assert all_health.json()[0]["health"] == "ok"

    one = client.get("/v1/mcp/health/svc")
    assert one.status_code == 200
    assert one.json() == {"name": "svc", "ok": True, "health": "ok", "error": None}


def test_invoke_route_traces_success(monkeypatch) -> None:
    registry = FakeRouteRegistry()
    client, db = route_client(monkeypatch, registry)
    response = client.post(
        "/v1/mcp/invoke",
        json={"server": "svc", "tool": "echo", "arguments": {"text": "hi"}, "run_id": "run-1"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["content"] == "done"
    assert payload["run_id"] == "run-1"
    assert registry.invocations == [("svc", "echo", {"text": "hi"})]
    assert db.runs == [("run-1", "default")]
    assert db.steps[0][1]["step_type"] == "mcp"
    assert db.steps[0][1]["error"] is None
    assert db.totals == ["run-1"]


def test_invoke_route_returns_502_for_error_result(monkeypatch) -> None:
    failed = {
        "ok": False,
        "server": "svc",
        "tool": "echo",
        "content": "",
        "error": "tool exploded",
        "cost_inr": 0.0,
        "latency_ms": 1,
        "retried": False,
    }
    client, db = route_client(monkeypatch, FakeRouteRegistry(invoke_result=failed))
    response = client.post("/v1/mcp/invoke", json={"server": "svc", "tool": "echo"})
    assert response.status_code == 502
    detail = response.json()["detail"]
    assert detail["error"] == "tool exploded"
    assert db.steps[0][1]["error"] == "tool exploded"


def test_invoke_route_converts_mcp_error_to_error_result(monkeypatch) -> None:
    client, db = route_client(
        monkeypatch, FakeRouteRegistry(invoke_error=MCPError("not registered"))
    )
    response = client.post("/v1/mcp/invoke", json={"server": "missing", "tool": "echo"})
    assert response.status_code == 502
    assert response.json()["detail"]["error"] == "not registered"
    assert db.steps[0][1]["step_type"] == "mcp"
