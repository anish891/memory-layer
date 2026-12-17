"""Python client for memory_layer, the auditable memory layer for AI agents."""

from memory_layer_client import types
from memory_layer_client._client import AsyncMemoryLayer, MemoryLayer
from memory_layer_client._errors import (
    APIConnectionError,
    APIStatusError,
    AuthenticationError,
    ConflictError,
    InvalidRequestError,
    MemoryLayerError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    ServiceUnavailableError,
    UpstreamError,
)
from memory_layer_client._requests import NOT_GIVEN, Fact, Message
from memory_layer_client._version import __version__

__all__ = [
    "NOT_GIVEN",
    "APIConnectionError",
    "APIStatusError",
    "AsyncMemoryLayer",
    "AuthenticationError",
    "ConflictError",
    "Fact",
    "InvalidRequestError",
    "MemoryLayer",
    "MemoryLayerError",
    "Message",
    "NotFoundError",
    "PermissionDeniedError",
    "RateLimitError",
    "ServiceUnavailableError",
    "UpstreamError",
    "__version__",
    "types",
]
