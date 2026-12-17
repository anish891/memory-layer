"""Forgetting a user, and the receipt that proves it happened.

Memories become tombstones: text, entities and embeddings are erased, and so are the
quoted excerpts and classifier reasons in provenance. The user's documents become
tombstones too: their titles, external ids, version text and hashes, and chunk text,
headings and embeddings are erased. Ids, timestamps and version links stay, so history
still shows that something existed and when it was forgotten.

The record of what was imported for the user is deleted, but a hash of each imported
message id stays (memory/imports.py), so a source sent again after the forget, such as
a Gmail thread with a new reply, doesn't bring the erased messages back.

The audit log is never edited. It already holds no content (only ids and numbers), so
there is nothing in it to erase. Forgetting adds a FORGET entry per memory and then
one summary entry; the summary's hash is the chain head the receipt quotes. Keep the
receipt outside this database: if anyone later deletes the end of the log, verifying
against the receipt shows it.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import NewEntry, append_entries
from memory_layer.memory.graph import GraphStore, NoGraph
from memory_layer.memory.imports import forget_imports
from memory_layer.memory.models import Scope
from memory_layer.memory.profile import delete_profile
from memory_layer.storage import Session


class ForgetReceipt(BaseModel):
    receipt_id: UUID
    user_id: str
    memories_forgotten: int
    turns_forgotten: int
    documents_forgotten: int = 0
    chunks_forgotten: int = 0
    connectors_disconnected: int = 0
    graph_purged: bool
    reason: str
    forgotten_at: datetime
    audit_seq: int
    chain_head: str


def forget_user(
    session: Session,
    user_id: str,
    *,
    reason: str,
    actor: str,
    graph: GraphStore | None = None,
) -> ForgetReceipt:
    graph = graph or NoGraph()
    receipt_id = uuid4()
    # The lock writes for this user take (memory/owners.py): a write in flight either
    # commits before this and is erased with the rest, or finds this forget and stops.
    with session.lock_scope(Scope(user_id=user_id)), session.transaction():
        memory_ids = session.memories.forget_user_memories(user_id)
        session.memories.purge_provenance(memory_ids)
        turns_forgotten = session.turns.forget_user_turns(user_id)
        documents_forgotten, chunks_forgotten = session.documents.forget_user(user_id)
        # A forgotten user's connectors stop: nothing more is pushed into them.
        disconnected = session.connectors.disconnect_user(user_id)
        profile_deleted = delete_profile(session, user_id)
        forget_imports(session, user_id)
        # Queued work for the user is cancelled, and every job's copy of what they said
        # or sent is cleared; a running job stops itself (memory/owners.py).
        session.jobs.forget_user(user_id)
        # Answers kept for retried adds (Idempotency-Key) name the user's memories.
        session.idempotency.forget_user(user_id)
        # Inside the transaction on purpose: if the graph can't be purged, raising here
        # rolls everything back, so no receipt is issued for an incomplete erasure.
        graph.forget_user(user_id)
        per_memory = [
            NewEntry(
                action=AuditAction.FORGET,
                actor=actor,
                user_id=user_id,
                memory_id=memory_id,
                reason=reason,
                payload={"receipt_id": str(receipt_id)},
            )
            for memory_id in memory_ids
        ]
        # The summary goes last, so its hash is the head of the chain when the
        # transaction commits (appends hold a lock until then). Written even when
        # nothing was left to forget: the request itself is worth recording.
        per_connector = [
            NewEntry(
                action=AuditAction.CONNECTOR_DISCONNECT,
                actor=actor,
                user_id=user_id,
                reason=reason,
                payload={"receipt_id": str(receipt_id), "connector_id": str(connector_id)},
            )
            for connector_id in disconnected
        ]
        summary_entry = NewEntry(
            action=AuditAction.FORGET,
            actor=actor,
            user_id=user_id,
            reason=reason,
            payload={
                "receipt_id": str(receipt_id),
                "user_id": user_id,
                "memories_forgotten": len(memory_ids),
                "turns_forgotten": turns_forgotten,
                "documents_forgotten": documents_forgotten,
                "chunks_forgotten": chunks_forgotten,
                "connectors_disconnected": len(disconnected),
                "graph": graph.name,
                "profile_deleted": profile_deleted,
            },
        )
        summary = append_entries(session, [*per_memory, *per_connector, summary_entry])[-1]
    return ForgetReceipt(
        receipt_id=receipt_id,
        user_id=user_id,
        memories_forgotten=len(memory_ids),
        turns_forgotten=turns_forgotten,
        documents_forgotten=documents_forgotten,
        chunks_forgotten=chunks_forgotten,
        connectors_disconnected=len(disconnected),
        graph_purged=graph.name != "none",
        reason=reason,
        forgotten_at=summary.created_at,
        audit_seq=summary.seq,
        chain_head=summary.hash,
    )


# --- One memory ---------------------------------------------------------------------------


class MemoryForgetReceipt(BaseModel):
    """What forgetting one memory erased. Keep it outside this database, like a
    ForgetReceipt: after a restore, `python -m memory_layer.reforget replay` re-applies it."""

    kind: Literal["memory"] = "memory"
    receipt_id: UUID
    user_id: str | None
    scope: Scope
    # The memory, its other versions (unless only this one was asked for), and the
    # observations reflection drew from any of them.
    memory_ids: list[UUID]
    # The messages they were learned from, erased whole (anything else said in them
    # goes too; facts learned from those messages stay).
    turn_message_ids: list[str]
    turns_forgotten: int
    reason: str
    forgotten_at: datetime
    audit_seq: int
    chain_head: str


def forget_memory(
    session: Session,
    memory_id: UUID,
    *,
    reason: str,
    actor: str,
    graph: GraphStore | None = None,
    versions: Literal["all", "this"] = "all",
    sources: bool = True,
) -> MemoryForgetReceipt | None:
    """Forget one memory instead of a whole user: "forget my diagnosis", or a corrected
    fact's old wording (versions="this"). None if there's no such memory.

    The memory and its versions become tombstones, as forget leaves them, and so do the
    observations reflection drew from them (they can restate it). With sources, the
    messages they were learned from are erased too. The user's profile card is deleted,
    since it may summarise the fact; it is rebuilt on the next refresh."""
    memory = session.memories.get_memory(memory_id)
    if memory is None:
        return None
    scope = Scope(user_id=memory.user_id, agent_id=memory.agent_id, session_id=memory.session_id)
    with session.lock_scope(scope), session.transaction():
        chain = (
            [memory_id]
            if versions == "this"
            else [v.id for v in session.memories.version_chain(memory_id)]
        )
        ids = sorted(set(chain) | set(session.memories.derived_from(chain)), key=str)
        message_ids = session.memories.source_messages(chain) if sources else []
        return erase_memories(
            session, scope, ids, message_ids, reason=reason, actor=actor, graph=graph
        )


def erase_memories(
    session: Session,
    scope: Scope,
    memory_ids: list[UUID],
    message_ids: list[str],
    *,
    reason: str,
    actor: str,
    graph: GraphStore | None = None,
) -> MemoryForgetReceipt:
    """Tombstone these memories and erase these messages of the scope, with a receipt:
    forget_memory's work, and the restore replay's. Ids already forgotten are skipped."""
    graph = graph or NoGraph()
    receipt_id = uuid4()
    with session.transaction():
        session.memories.forget_memories(memory_ids)
        session.memories.purge_provenance(memory_ids)
        turns = session.turns.forget_turns(scope, message_ids) if message_ids else 0
        if scope.user_id is not None:
            delete_profile(session, scope.user_id)
        # Inside the transaction, as for a user: if the graph can't drop them, nothing
        # is forgotten and no receipt is issued.
        graph.drop_memories(memory_ids)
        entries = [
            NewEntry(
                action=AuditAction.MEMORY_FORGET,
                actor=actor,
                user_id=scope.user_id,
                memory_id=forgotten,
                reason=reason,
                payload={"receipt_id": str(receipt_id)},
            )
            for forgotten in memory_ids
        ]
        summary = append_entries(
            session,
            [
                *entries,
                NewEntry(
                    action=AuditAction.MEMORY_FORGET,
                    actor=actor,
                    user_id=scope.user_id,
                    reason=reason,
                    payload={
                        "receipt_id": str(receipt_id),
                        "memory_ids": [str(i) for i in memory_ids],
                        # Opaque ids, needed to erase the messages again after a restore.
                        "turn_message_ids": message_ids,
                        "scope": scope.model_dump(mode="json"),
                        "turns_forgotten": turns,
                    },
                ),
            ],
        )[-1]
    return MemoryForgetReceipt(
        receipt_id=receipt_id,
        user_id=scope.user_id,
        scope=scope,
        memory_ids=memory_ids,
        turn_message_ids=message_ids,
        turns_forgotten=turns,
        reason=reason,
        forgotten_at=summary.created_at,
        audit_seq=summary.seq,
        chain_head=summary.hash,
    )


# --- What a session stored with no user ---------------------------------------------------


class SessionForgetReceipt(BaseModel):
    """What forgetting a session's anonymous rows erased: memories, turns, documents and
    connectors stored under the session with no user id (rows with a user id go with
    the user's forget). Keep it, as a ForgetReceipt; `reforget replay` re-applies it."""

    kind: Literal["session"] = "session"
    receipt_id: UUID
    session_id: str
    agent_id: str | None  # only this agent's rows of the session, if given
    memories_forgotten: int
    turns_forgotten: int
    documents_forgotten: int
    chunks_forgotten: int
    connectors_disconnected: int
    reason: str
    forgotten_at: datetime
    audit_seq: int
    chain_head: str


def forget_session(
    session: Session,
    session_id: str,
    *,
    reason: str,
    actor: str,
    agent_id: str | None = None,
    graph: GraphStore | None = None,
) -> SessionForgetReceipt:
    """Forget what a session stored with no user id: an anonymous chat, or a call before
    the caller was identified. No user's forget reaches those rows. Memories and
    documents become tombstones, turns are erased, connectors disconnected and renamed,
    as a user's forget leaves them. Written even when nothing was left: the request is
    worth recording. A write still running for the session can store after it: forget
    a session once it has ended."""
    graph = graph or NoGraph()
    receipt_id = uuid4()
    with session.transaction():
        memory_ids = session.memories.unowned_in_session(session_id, agent_id)
        forgotten = session.memories.forget_memories(memory_ids)
        session.memories.purge_provenance(memory_ids)
        turns = session.turns.forget_session_turns(session_id, agent_id)
        documents, chunks = session.documents.forget_documents(
            session.documents.unowned_in_session(session_id, agent_id)
        )
        disconnected = session.connectors.disconnect_session(session_id, agent_id)
        graph.drop_memories(memory_ids)
        per_memory = [
            NewEntry(
                action=AuditAction.SESSION_FORGET,
                actor=actor,
                memory_id=memory_id,
                reason=reason,
                payload={"receipt_id": str(receipt_id)},
            )
            for memory_id in forgotten
        ]
        summary = append_entries(
            session,
            [
                *per_memory,
                NewEntry(
                    action=AuditAction.SESSION_FORGET,
                    actor=actor,
                    reason=reason,
                    payload={
                        "receipt_id": str(receipt_id),
                        "session_id": session_id,
                        "agent_id": agent_id,
                        "memories_forgotten": len(forgotten),
                        "turns_forgotten": turns,
                        "documents_forgotten": documents,
                        "chunks_forgotten": chunks,
                        "connectors_disconnected": len(disconnected),
                    },
                ),
            ],
        )[-1]
    return SessionForgetReceipt(
        receipt_id=receipt_id,
        session_id=session_id,
        agent_id=agent_id,
        memories_forgotten=len(forgotten),
        turns_forgotten=turns,
        documents_forgotten=documents,
        chunks_forgotten=chunks,
        connectors_disconnected=len(disconnected),
        reason=reason,
        forgotten_at=summary.created_at,
        audit_seq=summary.seq,
        chain_head=summary.hash,
    )
