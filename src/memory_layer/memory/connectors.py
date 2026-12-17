"""Connectors: the outside programs that push documents into memory_layer (an app, a
script, memory-layer-gmail, memory-layer-web, memory-layer-gdrive).

They run where their credentials are: memory_layer never holds a connector's tokens,
config or sync cursor. What the server keeps is a short record per connector, so each
document says which connector brought it and everything a connector taught can be
undone at once; and the runs connectors report, as SYNC_RUN audit entries with counts.
Audit payloads hold ids, types and counts, never the connector's name.
"""

import logging
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import NewEntry, append_entries, append_entry
from memory_layer.memory.graph import GraphError, GraphStore, NoGraph
from memory_layer.memory.models import Scope, UtcDatetime
from memory_layer.memory.revert import RevertCriteria, revert_sources
from memory_layer.storage import Session

log = logging.getLogger(__name__)

# The document source type a connector's documents get (documents.source_type).
_SOURCE_TYPES: dict[str, Literal["url", "gdrive"]] = {"url": "url", "gdrive": "gdrive"}


class Connector(BaseModel):
    id: UUID
    type: str
    name: str
    user_id: str | None
    agent_id: str | None
    session_id: str | None
    status: Literal["active", "paused", "disconnected"]
    created_by: str
    created_at: datetime
    updated_at: datetime
    disconnected_at: datetime | None
    last_sync_at: datetime | None
    last_sync: dict[str, Any] | None
    documents: dict[str, int] = Field(
        description="How many of its documents are in each status (active, deleted, ...)."
    )

    @property
    def scope(self) -> Scope:
        return Scope(user_id=self.user_id, agent_id=self.agent_id, session_id=self.session_id)

    def source_type(self) -> Literal["url", "gdrive", "upload"]:
        return _SOURCE_TYPES.get(self.type, "upload")


class SyncRun(BaseModel):
    """What one run of a connector did, as it reports it: counts only, so nothing a
    connector read can reach the audit log."""

    started_at: UtcDatetime
    finished_at: UtcDatetime
    added: int = Field(default=0, ge=0)
    updated: int = Field(default=0, ge=0)
    deleted: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)


class ConnectorUnavailable(ValueError):
    """The connector exists but can't take documents now (paused or disconnected)."""


def create_connector(
    session: Session, scope: Scope, *, type: str, name: str, actor: str
) -> Connector:
    with session.transaction():
        connector_id = session.connectors.insert(scope, type=type, name=name, created_by=actor)
        append_entry(
            session,
            action=AuditAction.CONNECTOR_CREATE,
            actor=actor,
            user_id=scope.user_id,
            reason="connector created",
            payload={"connector_id": str(connector_id), "type": type},
        )
    connector = get_connector(session, connector_id)
    assert connector is not None
    return connector


def get_connector(session: Session, connector_id: UUID) -> Connector | None:
    row = session.connectors.get(connector_id)
    return Connector.model_validate(row) if row else None


def list_connectors(
    session: Session, user_id: str, *, include_disconnected: bool = False, limit: int = 100
) -> list[Connector]:
    rows = session.connectors.list_connectors(
        user_id, include_disconnected=include_disconnected, limit=limit
    )
    return [Connector.model_validate(row) for row in rows]


def set_status(
    session: Session, connector: Connector, status: Literal["active", "paused"], *, actor: str
) -> Connector:
    """Pause a connector (its documents are refused, 409, until resumed) or resume it."""
    with session.transaction():
        if not session.connectors.set_status(connector.id, status):
            if connector.status == "disconnected":
                raise ConnectorUnavailable("a disconnected connector can't be paused or resumed")
            return connector  # already so: nothing to record
        append_entry(
            session,
            action=AuditAction.CONNECTOR_UPDATE,
            actor=actor,
            user_id=connector.user_id,
            reason=f"connector {'paused' if status == 'paused' else 'resumed'}",
            payload={"connector_id": str(connector.id), "status": status, "was": connector.status},
        )
    updated = get_connector(session, connector.id)
    assert updated is not None
    return updated


def report_sync_run(
    session: Session, connector: Connector, run: SyncRun, *, actor: str
) -> Connector:
    counts = run.model_dump(mode="json")
    with session.transaction():
        session.connectors.record_sync(connector.id, counts)
        append_entry(
            session,
            action=AuditAction.SYNC_RUN,
            actor=actor,
            user_id=connector.user_id,
            reason="sync run reported",
            payload={"connector_id": str(connector.id), **counts},
        )
    updated = get_connector(session, connector.id)
    assert updated is not None
    return updated


def require_active(connector: Connector, scope: Scope) -> None:
    """A document pushed by a connector must be for the connector's own scope, while it
    is active."""
    if connector.status != "active":
        raise ConnectorUnavailable(f"the connector is {connector.status}")
    if connector.scope != scope:
        raise ValueError("a connector's documents must have the connector's own scope")


# --- Disconnecting ------------------------------------------------------------------------


class ConnectorReceipt(BaseModel):
    """What disconnecting a connector did. Keep it outside this database: audit_seq and
    chain_head let GET /audit/verify prove the log still holds it, uncut."""

    receipt_id: UUID
    connector_id: UUID
    forget: bool
    dry_run: bool
    reason: str
    documents_forgotten: int = Field(description="Its documents erased (forget).")
    chunks_forgotten: int
    memories_reverted: list[UUID] = Field(description="No longer believed.")
    memories_forgotten: list[UUID] = Field(
        description="Of those, erased: everything only the connector's documents taught."
    )
    memories_restored: list[UUID] = Field(description="Earlier versions believed again.")
    memories_kept: list[UUID] = Field(
        description="Memories with other sources: kept, the connector's excerpts erased."
    )
    disconnected_at: datetime
    audit_seq: int | None  # None for a dry run
    chain_head: str | None


class NothingToDisconnect(ValueError):
    """Already disconnected, and nothing was asked to be forgotten."""


def disconnect(
    session: Session,
    connector: Connector,
    *,
    forget: bool,
    reason: str,
    actor: str,
    dry_run: bool = False,
    graph: GraphStore | None = None,
) -> ConnectorReceipt:
    """Stop a connector: its documents are refused from now on. The server holds none
    of its credentials; the connector revokes its own tokens.

    With forget, also undo and erase everything it taught, in one transaction: what its
    documents alone taught is reverted (what that replaced comes back) and erased;
    memories with other sources stay but lose its excerpts; its documents, versions and
    chunks become tombstones. One CONNECTOR_DISCONNECT entry closes it, and its hash is
    the receipt's anchor. dry_run reports all of it and changes nothing."""
    if not forget and connector.status == "disconnected":
        raise NothingToDisconnect("the connector is already disconnected")
    user_id = connector.user_id
    if forget and user_id is None:
        raise ValueError(
            "forget needs a connector with a user_id: what a connector scoped only to an "
            "agent or session taught can't be selected yet"
        )
    graph = graph or NoGraph()
    receipt_id = uuid4()
    reverted: list[UUID] = []
    restored: list[UUID] = []
    kept: list[UUID] = []
    forgotten: list[UUID] = []
    documents = chunks = 0
    with session.transaction(force_rollback=dry_run):
        if connector.status != "disconnected":
            session.connectors.set_status(connector.id, "disconnected")
        document_ids = session.documents.documents_of_connector(connector.id) if forget else []
        if document_ids:
            assert user_id is not None
            # Inside this transaction, which a dry run rolls back as a whole; the graph
            # is updated below, once it has committed.
            report = revert_sources(
                session,
                user_id,
                RevertCriteria(document_ids=document_ids),
                reason=reason,
                actor=actor,
                summary_extra={
                    "connector_id": str(connector.id),
                    "receipt_id": str(receipt_id),
                },
            )
            reverted, restored, kept = report.reverted, report.restored, report.kept
            forgotten = session.memories.forget_memories(reverted)
            session.memories.purge_provenance(forgotten)
            session.memories.purge_chunk_excerpts(document_ids)
            documents, chunks = session.documents.forget_documents(document_ids)
        row = session.connectors.get(connector.id)
        disconnected_at = (row or {}).get("disconnected_at") or datetime.now(UTC)
        entries = [
            NewEntry(
                action=AuditAction.FORGET,
                actor=actor,
                user_id=user_id,
                memory_id=memory_id,
                reason=reason,
                payload={"receipt_id": str(receipt_id), "connector_id": str(connector.id)},
            )
            for memory_id in forgotten
        ]
        summary = NewEntry(
            action=AuditAction.CONNECTOR_DISCONNECT,
            actor=actor,
            user_id=user_id,
            reason=reason,
            payload={
                "receipt_id": str(receipt_id),
                "connector_id": str(connector.id),
                "forget": forget,
                "documents_forgotten": documents,
                "chunks_forgotten": chunks,
                "memories_reverted": len(reverted),
                "memories_forgotten": len(forgotten),
                "memories_restored": len(restored),
                "memories_kept": len(kept),
            },
        )
        written = append_entries(session, [*entries, summary])
    if not dry_run:
        _sync_graph(graph, session, reverted, restored)
    return ConnectorReceipt(
        receipt_id=receipt_id,
        connector_id=connector.id,
        forget=forget,
        dry_run=dry_run,
        reason=reason,
        documents_forgotten=documents,
        chunks_forgotten=chunks,
        memories_reverted=reverted,
        memories_forgotten=forgotten,
        memories_restored=restored,
        memories_kept=kept,
        disconnected_at=disconnected_at,
        audit_seq=None if dry_run else written[-1].seq,
        chain_head=None if dry_run else written[-1].hash,
    )


def _sync_graph(
    graph: GraphStore, session: Session, reverted: list[UUID], restored: list[UUID]
) -> None:
    try:
        if reverted:
            graph.drop_memories(reverted)
        for memory_id in restored:
            memory = session.memories.existing_memory(memory_id)
            graph.record_memory(memory_id, memory.scope, memory.entities)
    except GraphError as exc:  # rebuildable: python -m memory_layer.graph_rebuild
        log.warning("graph out of date after a connector was forgotten: %s", exc)
