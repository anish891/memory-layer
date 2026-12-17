"""Exceptions. Every error the client raises is a MemoryLayerError."""

from __future__ import annotations

from typing import Any

import httpx


class MemoryLayerError(Exception):
    """Base class for everything this client raises."""


class APIConnectionError(MemoryLayerError):
    """The API couldn't be reached, or didn't answer in time."""


class APIStatusError(MemoryLayerError):
    """The API answered with an error status. `detail` is its explanation."""

    def __init__(self, status_code: int, detail: Any, response: httpx.Response) -> None:
        self.status_code = status_code
        self.detail = detail
        self.response = response
        super().__init__(f"memory_layer API returned {status_code}: {detail}")


class AuthenticationError(APIStatusError):
    """401: no API key, or a key that doesn't exist or was revoked."""


class PermissionDeniedError(APIStatusError):
    """403: the key exists but may not do this (e.g. an agent key outside its prefix)."""


class NotFoundError(APIStatusError):
    """404: no such memory, or one the key isn't allowed to know exists."""


class ConflictError(APIStatusError):
    """409: the memory isn't in a state that allows this (e.g. confirming a confirmed fact)."""


class InvalidRequestError(APIStatusError):
    """422: the request didn't validate. `detail` says which field and why."""


class RateLimitError(APIStatusError):
    """429: this key sent more requests (or LLM-backed requests) a minute than the
    server allows. `retry_after` is how many seconds the server asked you to wait."""

    @property
    def retry_after(self) -> float | None:
        value = self.response.headers.get("retry-after")
        try:
            return float(value) if value is not None else None
        except ValueError:
            return None


class UpstreamError(APIStatusError):
    """502: the server's LLM provider failed (often a rate limit on a free model)."""


class ServiceUnavailableError(APIStatusError):
    """503: the server isn't configured for this (e.g. no LLM key) or a dependency is down."""


_BY_STATUS: dict[int, type[APIStatusError]] = {
    401: AuthenticationError,
    403: PermissionDeniedError,
    404: NotFoundError,
    409: ConflictError,
    422: InvalidRequestError,
    429: RateLimitError,
    502: UpstreamError,
    503: ServiceUnavailableError,
}


def error_for(response: httpx.Response) -> APIStatusError:
    try:
        body = response.json()
        detail = body.get("detail", body) if isinstance(body, dict) else body
    except ValueError:
        detail = response.text
    cls = _BY_STATUS.get(response.status_code, APIStatusError)
    return cls(response.status_code, detail, response)
