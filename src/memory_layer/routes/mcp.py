"""/mcp: the MCP tools over streamable HTTP, served by the API itself.

Coding agents and other MCP clients connect with a URL and an Authorization header;
nothing is installed on their side. The tools are the ones in the client package
(memory_layer_client.mcp), and each tool call goes through this same app's HTTP API with
the caller's own key. So keys, user-prefix limits, sensitive-data denials, rate limits
and the audit log apply exactly as they do to any other request.

The default user (for tool calls that don't name one) comes from the
X-Memory-Layer-User-Id header or the user_id query parameter. The server is stateless:
each request stands alone and answers with JSON, so it needs no session affinity.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, FastAPI, Request, Response
from mcp.server.mcpserver import Context
from mcp.server.transport_security import TransportSecuritySettings
from memory_layer_client import AsyncMemoryLayer
from memory_layer_client.mcp import VIA_HEADER, VIA_MCP, Caller, build_server
from starlette.types import Receive, Scope, Send

from memory_layer.auth import Principal
from memory_layer.config import get_settings
from memory_layer.connections import Sessions
from memory_layer.db import get_sessions, identify

router = APIRouter(tags=["mcp"])

USER_HEADER = "x-memory-layer-user-id"
# Tool calls reach the API in-process; the host is never resolved.
_LOOPBACK = "http://localhost"
# How long one tool call may take inside the API. An add or a document waits on the
# LLM; this matches the clients' own default.
_TOOL_CALL_TIMEOUT = 120.0


def default_user(request: Request) -> str | None:
    return request.headers.get(USER_HEADER) or request.query_params.get("user_id") or None


def mcp_caller(request: Request, sessions: Annotated[Sessions, Depends(get_sessions)]) -> Principal:
    """The key's principal; and a default user it may not touch is refused now (403),
    not on every tool call."""
    principal = identify(request, sessions)
    chosen = default_user(request)
    if chosen is not None:
        principal.require_user(chosen)
    return principal


class _Delegate(Response):
    """Hands the untouched request (its body not yet read) to an ASGI handler."""

    def __init__(self, handler) -> None:
        super().__init__()
        self._handler = handler

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._handler(scope, receive, send)


@router.api_route(
    "/mcp",
    methods=["GET", "POST", "DELETE"],
    include_in_schema=False,
    dependencies=[Depends(mcp_caller)],
)
async def mcp_endpoint(request: Request) -> Response:
    return _Delegate(request.app.state.mcp.session_manager.handle_request)


def install(app: FastAPI) -> None:
    """Build the MCP server for this app and add /mcp. Its session manager and the
    in-process HTTP client start with the app (see lifespan below)."""

    def caller_for(ctx: Context) -> Caller:
        request = ctx.request_context.request
        assert isinstance(request, Request), "the HTTP transport attaches the request"
        header = request.headers.get("authorization", "")
        scheme, _, key = header.partition(" ")
        api_key = key.strip() if scheme.lower() == "bearer" else ""
        # "" (not None): never fall back to a MEMORY_LAYER_API_KEY in this process's env.
        client = AsyncMemoryLayer(api_key, base_url=_LOOPBACK, http_client=app.state.mcp_http)
        return Caller(client, default_user(request))

    app.state.mcp = build_server(
        caller_for=caller_for, destructive_tools=get_settings().mcp_destructive_tools
    )
    app.include_router(router)


def _transport_security() -> TransportSecuritySettings:
    if get_settings().auth_required:
        # Every request is authenticated before it gets here, and a browser page can't
        # supply the key, so DNS rebinding gains nothing: no host check, so the API
        # works behind any hostname.
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    # Without keys a page on any site could reach a local API by rebinding its name to
    # 127.0.0.1: only accept local hosts and origins.
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    server = getattr(app.state, "mcp", None)
    if server is None:
        yield
        return
    # A session manager runs once, so each start of the app makes a new one (the
    # Starlette app this returns isn't used: /mcp hands requests to the manager).
    server.streamable_http_app(
        stateless_http=True, json_response=True, transport_security=_transport_security()
    )
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            timeout=_TOOL_CALL_TIMEOUT,
            headers={VIA_HEADER: VIA_MCP},
        ) as http,
        server.session_manager.run(),
    ):
        app.state.mcp_http = http
        yield
