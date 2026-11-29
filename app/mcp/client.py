import datetime as dt
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

BUILTIN_LOCAL_ENDPOINT = "builtin://local"


class MCPError(Exception):
    pass


class MCPTimeout(MCPError):
    pass


class MCPEndpointError(MCPError, ValueError):
    """An MCP endpoint is malformed or points at a disallowed network address."""


def validate_mcp_endpoint(endpoint: str, allow_private: bool = False) -> None:
    """Validate an MCP endpoint before any connection is attempted.

    Only ``builtin://local`` and http(s) URLs with a resolvable public address
    are accepted. DNS is resolved at validation time, so this is not a defence
    against DNS rebinding between validation and connection; callers needing
    that guarantee must pin the validated address at connect time.
    """
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise MCPEndpointError("MCP endpoint must be a non-empty string")
    endpoint = endpoint.strip()
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in endpoint):
        raise MCPEndpointError("MCP endpoint must not contain control characters")
    if endpoint == BUILTIN_LOCAL_ENDPOINT:
        return

    try:
        parsed = urlsplit(endpoint)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            raise MCPEndpointError(f"unsupported MCP endpoint scheme: {scheme or 'none'}")
        if parsed.username is not None or parsed.password is not None:
            raise MCPEndpointError("MCP endpoint must not contain userinfo")
        host = parsed.hostname
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        if isinstance(exc, MCPEndpointError):
            raise
        raise MCPEndpointError(f"invalid MCP endpoint: {exc}") from exc

    if not host:
        raise MCPEndpointError("MCP endpoint must include a hostname")

    try:
        addresses = socket.getaddrinfo(host, port)
    except (OSError, UnicodeError) as exc:
        raise MCPEndpointError(f"could not resolve MCP endpoint host '{host}': {exc}") from exc
    if not addresses:
        raise MCPEndpointError(f"MCP endpoint host '{host}' did not resolve to any address")

    for info in addresses:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError as exc:
            raise MCPEndpointError(f"MCP endpoint resolved to an invalid address: {address}") from exc
        mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None
        if allow_private:
            continue
        candidates = (ip, mapped) if mapped is not None else (ip,)
        if any(
            candidate.is_loopback
            or candidate.is_private
            or candidate.is_link_local
            or candidate.is_reserved
            or candidate.is_multicast
            or candidate.is_unspecified
            or getattr(candidate, "is_site_local", False)
            for candidate in candidates
        ):
            raise MCPEndpointError(f"MCP endpoint resolves to a disallowed address: {address}")


class MCPClient:
    """Minimal MCP client speaking JSON-RPC 2.0 over HTTP (Streamable HTTP transport).

    Supports the `tools/list` and `tools/call` methods used by the AgentMesh
    gateway. Custom transports (local tool handlers) are handled upstream.
    """

    def __init__(
        self,
        endpoint: str,
        auth_type: str = "none",
        auth_token: str | None = None,
        timeout_ms: int = 15000,
        allow_private: bool = False,
    ) -> None:
        validate_mcp_endpoint(endpoint, allow_private=allow_private)
        self.endpoint = endpoint
        self.timeout = timeout_ms / 1000
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if auth_type == "bearer" and auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"
        elif auth_type == "basic" and auth_token:
            headers["Authorization"] = f"Basic {auth_token}"
        self._client = httpx.AsyncClient(headers=headers, timeout=self.timeout)

    async def _rpc(self, method: str, params: dict | None = None) -> dict:
        request_id = 1
        try:
            response = await self._client.post(
                self.endpoint,
                json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}},
            )
            response.raise_for_status()
            if response.status_code == 202:
                raise MCPTimeout("MCP server requested a long-running session")
            payload = response.json()
        except httpx.TimeoutException as exc:
            raise MCPTimeout(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise MCPError(f"MCP transport error: {exc}") from exc
        except ValueError as exc:
            raise MCPError(f"MCP server returned non-JSON response: {exc}") from exc
        if isinstance(payload, list):
            payload = payload[0] if payload else {}
        if payload.get("error"):
            raise MCPError(payload["error"].get("message", "unknown MCP error"))
        return payload.get("result") or {}

    async def list_tools(self) -> list[dict]:
        result = await self._rpc("tools/list")
        return result.get("tools", [])

    async def call(self, name: str, arguments: dict | None = None) -> dict:
        result = await self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        if result.get("isError"):
            raise MCPError(result.get("content", "tool error"))
        content = result.get("content", [])
        return {"content": self._render_content(content), "raw": result}

    @staticmethod
    def _render_content(content: list[dict]) -> str:
        parts: list[str] = []
        for item in content:
            if item.get("type") == "text":
                parts.append(item.get("text", ""))
            elif item.get("type") == "resource":
                resource = item.get("resource", {})
                blob = resource.get("text") or resource.get("blob")
                if blob:
                    parts.append(str(blob))
        return "\n".join(parts)

    async def close(self) -> None:
        await self._client.aclose()


async def register_local_tools(client) -> None:
    """Placeholder for custom transports (kept for parity with the base client)."""


LOCAL_TOOL_HANDLERS: dict[str, callable] = {
    "echo": lambda args: {"text": args.get("text", "")},
    "now": lambda args: {"iso8601": dt.datetime.now(dt.UTC).isoformat()},
}


class LocalExecutor:
    """Runs tools registered in code (endpoint `builtin://local`) with zero infra."""

    async def list_tools(self) -> list[dict]:
        return [
            {"name": name, "description": f"Local tool: {name}", "inputSchema": {"type": "object"}}
            for name in LOCAL_TOOL_HANDLERS
        ]

    async def call(self, name: str, arguments: dict | None = None) -> dict:
        handler = LOCAL_TOOL_HANDLERS.get(name)
        if handler is None:
            raise MCPError(f"unknown local tool: {name}")
        return {"content": "ok", "ok": handler(arguments or {})}