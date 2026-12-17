"""Connectors: the record of each outside program that pushes documents (no secrets)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from memory_layer.auth import Principal
from memory_layer.db import Caller, DBSession
from memory_layer.memory.connectors import (
    Connector,
    ConnectorReceipt,
    ConnectorUnavailable,
    NothingToDisconnect,
    SyncRun,
    create_connector,
    disconnect,
    get_connector,
    list_connectors,
    report_sync_run,
    set_status,
)
from memory_layer.memory.graph import GraphStore
from memory_layer.memory.models import refuse_nul
from memory_layer.routes.memories import MAX_ID_CHARS, ScopeFields, get_graph

router = APIRouter(prefix="/connectors", tags=["connectors"])


class ConnectorRequest(ScopeFields):
    type: str = Field(
        pattern=r"^[a-z][a-z0-9_-]{0,39}$",
        description='What it reads: "url", "gdrive", "gmail", or your own name. url and '
        "gdrive documents are recorded with that source type, any other as uploads.",
    )
    name: str = Field(
        min_length=1,
        max_length=200,
        description='A label for people, e.g. "Support Drive". Forgetting the user erases '
        "it; until then it is shown to anyone with access to the user, so keep personal "
        "details out of it.",
    )

    _no_nul = field_validator("name", mode="after")(refuse_nul)


@router.post("", status_code=201)
def add_connector(body: ConnectorRequest, caller: Caller, session: DBSession) -> Connector:
    """Record a connector. It runs outside memory_layer with its own credentials and
    pushes documents with POST /documents and this connector_id."""
    scope = body.scope()
    caller.require_user(scope.user_id)
    return create_connector(session, scope, type=body.type, name=body.name, actor=caller.actor())


@router.get("")
def connectors(
    caller: Caller,
    session: DBSession,
    user_id: Annotated[str, Query(max_length=MAX_ID_CHARS)],
    include_disconnected: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[Connector]:
    """A user's connectors, newest first: status, last sync and document counts."""
    caller.require_user(user_id)
    return list_connectors(session, user_id, include_disconnected=include_disconnected, limit=limit)


@router.get("/{connector_id}", responses={404: {}})
def connector(connector_id: UUID, caller: Caller, session: DBSession) -> Connector:
    return _visible(session, connector_id, caller)


@router.post("/{connector_id}/pause", responses={404: {}, 409: {}})
def pause(connector_id: UUID, caller: Caller, session: DBSession) -> Connector:
    """Refuse its documents (409) until it is resumed."""
    found = _visible(session, connector_id, caller)
    return _changed(session, found, "paused", caller)


@router.post("/{connector_id}/resume", responses={404: {}, 409: {}})
def resume(connector_id: UUID, caller: Caller, session: DBSession) -> Connector:
    found = _visible(session, connector_id, caller)
    return _changed(session, found, "active", caller)


@router.post("/{connector_id}/sync-runs", responses={404: {}, 409: {}})
def sync_run(connector_id: UUID, body: SyncRun, caller: Caller, session: DBSession) -> Connector:
    """Report what a run did: counts only (a SYNC_RUN audit entry; the connector's
    last_sync)."""
    found = _visible(session, connector_id, caller)
    if found.status == "disconnected":
        raise HTTPException(409, "the connector is disconnected")
    return report_sync_run(session, found, body, actor=caller.actor())


class DisconnectRequest(BaseModel):
    reason: str = Field(
        min_length=1,
        max_length=500,
        description="Why, for the audit log (e.g. a ticket id). Kept forever.",
    )
    forget: bool = Field(
        default=False,
        description="Also undo and erase everything the connector taught: its documents "
        "become tombstones, facts only they taught are reverted and erased (what they "
        "replaced comes back), and other memories lose its excerpts.",
    )
    dry_run: bool = Field(default=False, description="Report what would change; change nothing.")


@router.post("/{connector_id}/disconnect", responses={404: {}, 409: {}, 422: {}, 503: {}})
def disconnect_connector(
    connector_id: UUID,
    body: DisconnectRequest,
    caller: Caller,
    session: DBSession,
    graph: Annotated[GraphStore, Depends(get_graph)],
) -> ConnectorReceipt:
    """Stop a connector (its documents are refused from now on), and with forget, erase
    everything it taught. Returns one receipt. The server holds none of its credentials:
    revoke them where the connector runs."""
    found = _visible(session, connector_id, caller)
    try:
        return disconnect(
            session,
            found,
            forget=body.forget,
            reason=body.reason,
            actor=caller.actor(),
            dry_run=body.dry_run,
            graph=graph,
        )
    except NothingToDisconnect as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _visible(session: DBSession, connector_id: UUID, caller: Principal) -> Connector:
    found = get_connector(session, connector_id)
    if found is None or not caller.may_touch(found.user_id):
        raise HTTPException(404, "connector not found")
    return found


def _changed(session, found: Connector, status, caller: Principal) -> Connector:
    try:
        return set_status(session, found, status, actor=caller.actor())
    except ConnectorUnavailable as exc:
        raise HTTPException(409, str(exc)) from exc
