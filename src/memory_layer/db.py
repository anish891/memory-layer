"""FastAPI dependencies: database access, the API key's principal, rate limits."""

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request

from memory_layer.auth import UNAUTHENTICATED, Principal, access_needed, authenticate
from memory_layer.config import get_settings
from memory_layer.connections import Sessions
from memory_layer.storage import Session


def get_session(request: Request) -> Iterator[Session]:
    """FastAPI dependency: one pooled session, held for the whole request."""
    with request.app.state.storage.session() as session:
        yield session


def get_sessions(request: Request) -> Sessions:
    """FastAPI dependency for requests that call an LLM: sessions on demand, one step
    at a time, instead of one connection held through calls that take seconds."""
    return request.app.state.storage.session


def get_principal(
    request: Request, sessions: Annotated[Sessions, Depends(get_sessions)]
) -> Principal:
    """FastAPI dependency: the API key's principal. 401 without a valid key. Takes its
    own short-lived connection, so a request that never needs one doesn't hold one.
    Routes list it before any Connection, and FastAPI resolves dependencies in order,
    so a request never holds two at once."""
    principal = identify(request, sessions)
    who = f"key:{principal.name}" if get_settings().auth_required else f"address:{_client(request)}"
    _limit(request, "requests", who)
    # What this route needs of the key (auth.ROUTE_ACCESS): read, write or erase.
    route = request.scope.get("route")
    principal.require_access(access_needed(request.method, getattr(route, "path", None)))
    return principal


def identify(request: Request, sessions: Sessions) -> Principal:
    """The API key's principal, or 401 (429 past the per-address limit on bad keys).
    Unlike get_principal it doesn't count the request against the key's limit: /mcp
    uses it, and every tool call there is counted when it reaches the API."""
    if not get_settings().auth_required:
        return UNAUTHENTICATED
    header = request.headers.get("authorization", "")
    scheme, _, presented = header.partition(" ")
    principal = None
    if scheme.lower() == "bearer":
        with sessions() as session:
            principal = authenticate(session, presented.strip())
    if principal is None:
        # Counted per address; over the limit the answer is 429 instead of 401.
        _limit(request, "auth_failures", f"address:{_client(request)}")
        raise HTTPException(
            401,
            "missing or invalid API key: send Authorization: Bearer <key>",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


def get_llm_caller(
    request: Request, caller: Annotated[Principal, Depends(get_principal)]
) -> Iterator[Principal]:
    """get_principal, plus the tighter per-key limit on requests that call the LLM, and
    one of the process's slots for them (MEMORY_LAYER_LLM_MAX_CONCURRENT_REQUESTS): 503
    with Retry-After when all are taken, at once, instead of a thread left waiting."""
    charge_expensive(request, caller)
    slots = getattr(request.app.state, "llm_slots", None)
    if slots is not None and not slots.acquire(blocking=False):
        raise HTTPException(
            503,
            "too many requests are waiting on the LLM; retry shortly",
            headers={"Retry-After": "5"},
        )
    try:
        yield caller
    finally:
        if slots is not None:
            slots.release()


def charge_expensive(request: Request, caller: Principal) -> None:
    """Count a request against the tighter per-key limit (the one for LLM calls), for
    requests found to be expensive only once their parameters are read."""
    who = f"key:{caller.name}" if get_settings().auth_required else f"address:{_client(request)}"
    _limit(request, "llm", who)


def _client(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _limit(request: Request, which: str, key: str) -> None:
    limits = getattr(request.app.state, "rate_limits", None)
    if limits is not None:
        getattr(limits, which).check(key)


# Route parameters: a pooled session, sessions on demand, the API key's principal.
DBSession = Annotated[Session, Depends(get_session)]
OnDemand = Annotated[Sessions, Depends(get_sessions)]
Caller = Annotated[Principal, Depends(get_principal)]
LLMCaller = Annotated[Principal, Depends(get_llm_caller)]  # for routes that call the LLM
