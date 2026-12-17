"""Checks every request passes before any route runs.

Body size: FastAPI reads a whole request body into memory before it checks the API key,
so without a cap anyone who can reach the port could send bodies of any size. The cap
is applied to the declared Content-Length before anything is read, and to the bytes
actually received for bodies sent without one.

Response headers: API responses hold what people said. They must not be cached by a
proxy, sniffed into another content type, or indexed. Routes that set their own (the console and
inspector set a CSP) keep theirs.
"""

from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from memory_layer.llm.budget import llm_deadline
from memory_layer.memory.owners import request_window

MAX_REQUEST_BYTES_DEFAULT = 16 * 1024 * 1024

_SECURITY_HEADERS = (
    (b"x-content-type-options", b"nosniff"),
    (b"cache-control", b"no-store"),
    (b"referrer-policy", b"no-referrer"),
    # Nothing here is for search engines: indexed console or API pages would only make
    # deployments easy to find (SEO-007).
    (b"x-robots-tag", b"noindex, nofollow"),
)


class LLMDeadline:
    """Sets each request's deadline for LLM work (llm/budget.py). The routes, their
    dependencies and their background tasks all run inside it."""

    def __init__(self, app: ASGIApp, *, seconds: float) -> None:
        self.app = app
        self.seconds = seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.seconds:
            await self.app(scope, receive, send)
            return
        with llm_deadline(self.seconds):
            await self.app(scope, receive, send)


class RequestWrites:
    """One write window per request (memory/owners.py): a forget that commits after the
    request's first write began stops the rest of what it writes for that user,
    background tasks included."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with request_window():
            await self.app(scope, receive, send)


class RequestLimits:
    def __init__(self, app: ASGIApp, *, max_body_bytes: int = MAX_REQUEST_BYTES_DEFAULT):
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        send = _with_security_headers(send)
        declared = _content_length(scope)
        if declared is not None and declared > self.max_body_bytes:
            await self._too_large(send)
            return
        await self.app(scope, self._counting(receive), send)

    def _counting(self, receive: Receive) -> Receive:
        received = 0
        limit = self.max_body_bytes

        async def counted() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # FastAPI passes an HTTPException raised while it reads the body
                    # through as the response.
                    raise HTTPException(413, _too_large_detail(limit))
            return message

        return counted

    async def _too_large(self, send: Send) -> None:
        body = ('{"detail":"' + _too_large_detail(self.max_body_bytes) + '"}').encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def _too_large_detail(limit: int) -> str:
    return (
        f"request body is over {limit} bytes; send less per request, "
        "or raise MEMORY_LAYER_MAX_REQUEST_BYTES"
    )


def _content_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", ()):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


def _with_security_headers(send: Send) -> Send:
    async def sending(message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = list(message.get("headers", ()))
            present = {name.lower() for name, _ in headers}
            headers.extend((n, v) for n, v in _SECURITY_HEADERS if n not in present)
            message = {**message, "headers": headers}
        await send(message)

    return sending
