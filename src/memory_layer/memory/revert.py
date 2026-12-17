"""Bulk revert: undo everything a set of sources taught memory_layer.

When a conversation, a document or a session turns out to have been poisoned, finding
and deleting its memories one by one misses the worst part: a planted fact may have
superseded a true one. Revert follows provenance instead:

- A memory whose every source matches is marked 'reverted' (kept for history, never
  believed). If it had replaced an earlier version (REFINES or CONTRADICTS) and that
  version hasn't been replaced by anything else since, the earlier version is restored.
- A memory with other, unmatched sources stays: only the matching provenance rows are
  marked reverted. Its confidence is not recomputed (the report lists these so a
  person can review them).
- An observation (reflect.py) inferred from a reverted memory is reverted too, even if
  its other sources stand: it rests on tainted evidence.
- The matching turns stop being returned by search.

Everything happens in one transaction with an audit entry per change and a summary
entry; dry_run reports what would happen and rolls it all back.
"""

import logging
from collections.abc import Collection
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, model_validator

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import NewEntry, append_entries
from memory_layer.memory.graph import GraphError, GraphStore, NoGraph
from memory_layer.memory.models import Relation
from memory_layer.storage import Session

log = logging.getLogger(__name__)

_REVERTIBLE = ("active", "conflicted", "unconfirmed", "quarantined")


class RevertCriteria(BaseModel):
    """Which sources to revert. Every criterion given must match (AND)."""

    source_message_ids: list[str] | None = Field(
        default=None, max_length=10_000, description="Message ids, as sent to add."
    )
    session_id: str | None = None
    since: datetime | None = Field(default=None, description="Sources recorded at or after.")
    until: datetime | None = Field(default=None, description="Sources recorded before.")
    trust: list[str] | None = Field(
        default=None, description='Only sources of these tiers, e.g. ["external"].'
    )
    document_ids: list[UUID] | None = Field(
        default=None,
        max_length=1_000,
        description="Documents (every version): what their chunks taught is undone, and "
        "the documents and their chunks are marked reverted.",
    )

    @model_validator(mode="after")
    def _something(self) -> "RevertCriteria":
        if not any(
            value is not None
            for value in (
                self.source_message_ids,
                self.session_id,
                self.since,
                self.until,
                self.trust,
                self.document_ids,
            )
        ):
            raise ValueError("give at least one criterion; revert never matches everything")
        return self


class RevertReport(BaseModel):
    revert_id: UUID
    user_id: str
    dry_run: bool
    sources_matched: int  # provenance rows
    reverted: list[UUID]  # memories no longer believed
    restored: list[UUID]  # earlier versions believed again; the other side of a conflict
    kept: list[UUID]  # memories with other sources too; review their confidence
    turns_hidden: int
    reason: str
    audit_seq: int | None  # None for a dry run
    # The closing entry's hash: with audit_seq, an anchor for GET /audit/verify.
    chain_head: str | None = None


def revert_sources(
    session: Session,
    user_id: str,
    criteria: RevertCriteria,
    *,
    reason: str,
    actor: str,
    dry_run: bool = False,
    graph: GraphStore | None = None,
    summary_action: AuditAction = AuditAction.REVERT,
    summary_extra: dict[str, Any] | None = None,
    only_memories: Collection[UUID] | None = None,
) -> RevertReport:
    """summary_action and summary_extra: the closing entry's action and extra payload
    (ids and counts only), e.g. DOC_DELETE with the document's id. only_memories:
    leave every other memory's sources alone, as when a document's new version no
    longer states some facts but still states the rest."""
    graph = graph or NoGraph()
    revert_id = uuid4()
    with session.transaction(force_rollback=dry_run):
        matched = _matching_sources(session, user_id, criteria)
        if only_memories is not None:
            allowed = set(only_memories)
            matched = [row for row in matched if row[1] in allowed]
        # An observation inferred from a reverted memory rests on tainted evidence, so
        # it is reverted too, even if its other sources stand. Follow them until nothing
        # new is reached (inferences aren't built on inferences: one or two rounds).
        tainted: set[UUID] = set()
        while True:
            memory_ids = sorted({memory_id for _, memory_id, _ in matched})
            matched_rows = {row_id for row_id, _, _ in matched}
            fully = _fully_matched(session, memory_ids, matched_rows) | tainted
            # Locked, so an add can't supersede one of these between this read and
            # the update below (its replacement would then sit next to a restored
            # earlier version).
            statuses = session.memories.lock_statuses(memory_ids)
            to_revert = [m for m in memory_ids if m in fully and statuses[m] in _REVERTIBLE]
            derived = _derived_from(session, user_id, to_revert, matched_rows)
            if not derived:
                break
            tainted |= {memory_id for _, memory_id, _ in derived}
            matched = matched + derived
        source_ids = sorted(
            {source for _, _, source in matched if not source.startswith("memory:")}
        )
        relations = session.memories.created_by(memory_ids)
        kept = [m for m in memory_ids if m not in fully]

        session.memories.mark_sources_reverted(list(matched_rows))
        session.memories.mark_reverted(to_revert)
        restored = _restore_replaced(session, to_revert, relations, fully)
        turns_hidden = _hide_turns(session, user_id, source_ids, criteria)

        entries = [
            NewEntry(
                action=AuditAction.REVERT,
                actor=actor,
                user_id=user_id,
                memory_id=memory_id,
                reason=reason,
                payload={"revert_id": str(revert_id)},
            )
            for memory_id in to_revert
        ] + [
            NewEntry(
                action=AuditAction.RESTORE,
                actor=actor,
                user_id=user_id,
                memory_id=memory_id,
                reason=reason,
                payload={"revert_id": str(revert_id), "restored_by": str(replaced_by)},
            )
            for memory_id, replaced_by in restored
        ]
        summary = NewEntry(
            action=summary_action,
            actor=actor,
            user_id=user_id,
            reason=reason,
            payload={
                "revert_id": str(revert_id),
                "sources_matched": len(matched_rows),
                "reverted": len(to_revert),
                "restored": len(restored),
                "kept": len(kept),
                "turns_hidden": turns_hidden,
                # Criteria minus any text: ids, tiers and times only.
                "criteria": criteria.model_dump(mode="json", exclude_none=True),
                **(summary_extra or {}),
            },
        )
        written = append_entries(session, [*entries, summary])
    if not dry_run:
        _sync_graph(graph, session, to_revert, [memory_id for memory_id, _ in restored])
    return RevertReport(
        revert_id=revert_id,
        user_id=user_id,
        dry_run=dry_run,
        sources_matched=len(matched_rows),
        reverted=to_revert,
        restored=[memory_id for memory_id, _ in restored],
        kept=kept,
        turns_hidden=turns_hidden,
        reason=reason,
        audit_seq=None if dry_run else written[-1].seq,
        chain_head=None if dry_run else written[-1].hash,
    )


def _matching_sources(
    session: Session, user_id: str, criteria: RevertCriteria
) -> list[tuple[int, UUID, str]]:
    """(provenance id, memory id, source message id) for each matching source."""
    return session.memories.matching_sources(
        user_id,
        message_ids=criteria.source_message_ids,
        session_id=criteria.session_id,
        since=criteria.since,
        until=criteria.until,
        trust=criteria.trust,
        document_ids=criteria.document_ids,
    )


def _derived_from(
    session: Session, user_id: str, memory_ids: list[UUID], already: set[int]
) -> list[tuple[int, UUID, str]]:
    """Provenance rows of observations that cite one of these memories."""
    rows = session.memories.sources_citing(user_id, memory_ids)
    return [row for row in rows if row[0] not in already]


def _fully_matched(session: Session, memory_ids: list[UUID], matched_rows: set[int]) -> set[UUID]:
    """Memories none of whose other (unreverted) sources survive the revert."""
    live = session.memories.live_sources(memory_ids)
    # reverted_at was not set yet when this runs, so every row is listed.
    return {memory_id for memory_id, ids in live.items() if ids <= matched_rows}


def _restore_replaced(
    session: Session,
    reverted: list[UUID],
    relations: dict[UUID, Relation | None],
    tainted: set[UUID],
) -> list[tuple[UUID, UUID]]:
    """(restored memory, the reverted memory that had replaced it or disputed it).

    tainted: memories every one of whose sources is being reverted. An earlier version
    that only the reverted sources taught (one email that said something, then refined
    it) is passed over: the version restored is the last one something else taught."""
    memories = session.memories
    restored = []
    for memory_id in reverted:
        if relations.get(memory_id) not in (Relation.REFINES, Relation.CONTRADICTS):
            continue
        replacer, earlier = memory_id, memories.previous_version(memory_id)
        while earlier is not None and earlier in tainted:
            replacer, earlier = earlier, memories.previous_version(earlier)
        if earlier is None:
            continue
        if memories.restore_version(earlier, replaced_by=replacer):
            restored.append((earlier, memory_id))
    # A memory that contradicted a reverted one at close confidence is no longer
    # disputed: without this it would stay conflicted, with no partner to settle against.
    restored += memories.settle_disputes_with(reverted)
    return restored


def _hide_turns(
    session: Session, user_id: str, source_ids: list[str], criteria: RevertCriteria
) -> int:
    # Clients reuse message ids ("m1") in every conversation, so a message id alone
    # would also hide other sessions' turns: the session and trust criteria still apply.
    # A session named on its own hides all of that session's turns.
    message_ids = None
    if criteria.session_id is None or criteria.source_message_ids is not None:
        message_ids = sorted(set(source_ids) | set(criteria.source_message_ids or []))
    return session.turns.hide_turns(
        user_id, session_id=criteria.session_id, trust=criteria.trust, message_ids=message_ids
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
    except GraphError as exc:  # rebuildable from Postgres: python -m memory_layer.graph_rebuild
        log.warning("graph out of date after revert: %s", exc)
