"""Confirming or rejecting facts heard through low-confidence speech recognition.

An unconfirmed fact never changes what is already believed. If it would refine or
contradict an existing memory, it is stored linked to that memory but the memory is
left alone: the change is held. Confirming applies the held change (the older memory
is superseded); rejecting discards the unconfirmed fact.

Confirming one memory of a conflicted pair settles the conflict the same way: the
confirmed one becomes current, the other is superseded.

A quarantined fact is not confirmed but released (release, below; an admin decision):
it was never compared with other memories, so releasing it compares it first.

Callers wrap these in their own transaction where needed, and update the graph after
it commits (sync_graph_after_confirm), so the graph never shows a rolled-back change.
"""

import logging
from dataclasses import dataclass
from uuid import UUID

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry
from memory_layer.memory.graph import GraphError, GraphStore
from memory_layer.memory.models import Candidate, MemoryRecord, Relation, window_open
from memory_layer.storage import Session

log = logging.getLogger(__name__)


class NotUnconfirmed(ValueError):
    pass


@dataclass(frozen=True)
class Confirmation:
    memory: MemoryRecord
    superseded: UUID | None  # the older memory a held change replaced, if any


def confirm(
    session: Session,
    memory_id: UUID,
    *,
    actor: str,
    source_message_id: str | None = None,
    source_excerpt: str | None = None,
) -> Confirmation:
    """source_message_id: the message in which the person confirmed it, if known. It
    is added to the memory's provenance, so explain shows where it was confirmed."""
    with session.transaction():
        before = session.memories.get_memory(memory_id)
        if before is None:
            raise NotUnconfirmed("no such memory")
        if before.status == "quarantined":
            raise NotUnconfirmed(
                "a quarantined memory is released, not confirmed: an admin key can "
                "POST /memories/{id}/release"
            )
        if before.source_changed_at is not None and before.status in ("active", "unconfirmed"):
            # Its document no longer says it, and a person says it holds: the flag goes,
            # and an unconfirmed fact is confirmed as usual below.
            session.documents.set_source_changed([memory_id], False)
        if before.status == "conflicted":
            superseded = _settle_conflict(session, before, actor)
        elif before.status == "active" and before.source_changed_at is not None:
            superseded = None
        elif session.memories.mark_confirmed(memory_id):
            superseded = _apply_held_change(
                session, session.memories.existing_memory(memory_id), actor
            )
        else:
            raise NotUnconfirmed("not an unconfirmed or conflicted memory")
        memory = session.memories.existing_memory(memory_id)
        if source_message_id:
            session.memories.insert_provenance(
                memory_id=memory_id,
                source_message_id=source_message_id,
                source_excerpt=source_excerpt,
                extractor_model=actor,
                prompt_version="confirm",
                relation="CONFIRMS",
                relation_reason=None,
            )
        append_entry(
            session,
            action=AuditAction.CONFIRM,
            actor=actor,
            user_id=memory.user_id,
            memory_id=memory_id,
            reason="confirmed",
            payload={
                "status": "active",
                "was": before.status,
                "superseded": str(superseded) if superseded else None,
                "source_message_id": source_message_id,
                **({"source_changed": False} if before.source_changed_at is not None else {}),
            },
        )
    return Confirmation(memory=session.memories.existing_memory(memory_id), superseded=superseded)


def release(
    session: Session,
    memory_id: UUID,
    *,
    actor: str,
    relation: Relation,
    target: Candidate | None,
    reason: str,
) -> Confirmation | None:
    """Release a quarantined fact, given how it compares with what is believed now
    (MemoryWriter.release classifies it). A person decided it is true, so like any
    confirmed fact it wins outright:

    - NEW: it becomes an active memory of its own.
    - DUPLICATE: the memory it repeats gains it as a source; the released row is closed
      (superseded by that memory), so the same thing isn't believed twice.
    - REFINES / CONTRADICTS: it becomes the next version of the memory it changes,
      which is superseded.

    None, with nothing changed, if the memory it was compared with changed meanwhile.
    """
    with session.transaction():
        session.memories.lock_memories([memory_id] + ([target.id] if target else []))
        if not session.memories.lock_if_unchanged(memory_id, "quarantined"):
            raise NotUnconfirmed("not a quarantined memory")
        if target is not None and not session.memories.lock_if_unchanged(target.id, target.status):
            return None
        owner = session.memories.existing_memory(memory_id).user_id
        superseded = None
        result_id = memory_id
        if target is None or relation == Relation.NEW:
            session.memories.mark_confirmed(memory_id, was="quarantined")
        elif relation == Relation.DUPLICATE:
            for source in session.memories.sources_for(memory_id)[:1]:
                session.memories.insert_provenance(
                    memory_id=target.id,
                    source_message_id=source.source_message_id,
                    source_excerpt=source.source_excerpt,
                    extractor_model=source.extractor_model,
                    prompt_version=source.prompt_version,
                    relation=Relation.DUPLICATE,
                    relation_reason=f"released from quarantine: {reason}",
                    extra=source.extra,
                )
            session.memories.close_memory(memory_id, "superseded")
            result_id = target.id
        else:
            session.memories.become_version_of(
                memory_id,
                target.id,
                target.version + 1,
                relation,
                f"released from quarantine: {reason}",
            )
            session.memories.mark_confirmed(memory_id, was="quarantined")
            session.memories.close_memory(target.id, "superseded")
            superseded = target.id
            append_entry(
                session,
                action=AuditAction.SUPERSEDE,
                actor=actor,
                user_id=owner,
                memory_id=target.id,
                reason="replaced by a fact released from quarantine",
                payload={"superseded_by": str(memory_id), "relation": str(relation)},
            )
        released = session.memories.existing_memory(memory_id)
        append_entry(
            session,
            action=AuditAction.CONFIRM,
            actor=actor,
            user_id=released.user_id,
            memory_id=memory_id,
            reason="released from quarantine",
            payload={
                "status": released.status,
                "was": "quarantined",
                "relation": str(relation),
                "compared_with": str(target.id) if target else None,
                "superseded": str(superseded) if superseded else None,
            },
        )
    return Confirmation(memory=session.memories.existing_memory(result_id), superseded=superseded)


def reject(session: Session, memory_id: UUID, *, actor: str) -> MemoryRecord:
    """The caller says it was misheard. Kept for history, never believed."""
    with session.transaction():
        before = session.memories.get_memory(memory_id)
        if before is None or not session.memories.mark_rejected(memory_id):
            raise NotUnconfirmed("not an unconfirmed or quarantined memory")
        rejected = session.memories.existing_memory(memory_id)
        append_entry(
            session,
            action=AuditAction.REJECT,
            actor=actor,
            user_id=rejected.user_id,
            memory_id=memory_id,
            reason="rejected from quarantine"
            if before.status == "quarantined"
            else "rejected as misheard",
            payload={"status": "rejected"},
        )
    return session.memories.existing_memory(memory_id)


def sync_graph_after_confirm(graph: GraphStore, confirmation: Confirmation) -> None:
    memory = confirmation.memory
    try:
        if confirmation.superseded:
            graph.drop_memories([confirmation.superseded])
        graph.record_memory(memory.id, memory.scope, memory.entities)
    except GraphError as exc:
        log.warning("graph out of date for memory %s: %s", memory.id, exc)


def _settle_conflict(session: Session, memory: MemoryRecord, actor: str) -> UUID:
    """The person confirmed one side of a conflict.

    Confirming the newer side: it stays current and the older one is superseded, as
    if the contradiction had won outright. Confirming the older side means the newer
    fact was wrong, so it is rejected (left out of as_of, like a misheard fact) and
    the older one is believed again without a gap."""
    other = session.memories.conflict_partner(memory)
    if other is None:
        raise NotUnconfirmed("this conflict was already settled by a later fact")
    # An add refining either side locks it first; lock both, then look again, so a
    # side replaced meanwhile isn't brought back next to its replacement.
    session.memories.lock_memories([memory.id, other])
    memory = session.memories.existing_memory(memory.id)
    if session.memories.conflict_partner(memory) != other:
        raise NotUnconfirmed("this conflict was already settled by a later fact")
    newer_confirmed = window_open(memory)
    session.memories.reopen_memory(memory.id)
    session.memories.close_memory(other, "superseded" if newer_confirmed else "rejected")
    append_entry(
        session,
        action=AuditAction.SUPERSEDE if newer_confirmed else AuditAction.REJECT,
        actor=actor,
        user_id=memory.user_id,
        memory_id=other,
        reason="conflict settled: the other memory was confirmed",
        payload={"superseded_by": str(memory.id)},
    )
    return other


def _apply_held_change(session: Session, memory: MemoryRecord, actor: str) -> UUID | None:
    """If this memory was a held refinement or contradiction, supersede what it
    replaces now. A confirmed fact wins outright: there is no conflict margin here,
    because the person has just confirmed it."""
    previous = memory.previous_version_id
    relation = session.memories.created_by([memory.id]).get(memory.id)
    if not previous or relation not in (Relation.REFINES, Relation.CONTRADICTS):
        return None
    if not session.memories.lock_if_current(previous):
        return None  # already replaced by something else meanwhile
    session.memories.close_memory(previous, "superseded")
    append_entry(
        session,
        action=AuditAction.SUPERSEDE,
        actor=actor,
        user_id=memory.user_id,
        memory_id=previous,
        reason="replaced by confirmed fact",
        payload={"superseded_by": str(memory.id), "held_relation": str(relation)},
    )
    return previous
