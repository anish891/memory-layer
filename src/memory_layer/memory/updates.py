"""Changing a memory's metadata or expiry, and expiring memories when they're due.

Text never changes here: a changed fact goes through add, so it is compared and
versioned. Metadata (an app's status flags, due dates) and expiry are bookkeeping, so
they change in place, with an audit entry listing which keys changed (not their
values, which may be personal).
"""

import logging
from datetime import datetime
from typing import Any
from uuid import UUID

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import NewEntry, append_entries, append_entry
from memory_layer.memory.graph import GraphError, GraphStore
from memory_layer.memory.models import MemoryRecord
from memory_layer.storage import Session

log = logging.getLogger(__name__)


class NotPatchable(ValueError):
    pass


def patch(
    session: Session,
    memory_id: UUID,
    *,
    actor: str,
    metadata: dict[str, Any] | None = None,
    set_expiry: bool = False,
    expires_at: datetime | None = None,
    reason: str | None = None,
) -> MemoryRecord:
    with session.transaction():
        if not session.memories.patch_memory(
            memory_id, metadata=metadata, set_expiry=set_expiry, expires_at=expires_at
        ):
            raise NotPatchable("no such memory, or it has been forgotten")
        memory = session.memories.existing_memory(memory_id)
        append_entry(
            session,
            action=AuditAction.UPDATE,
            actor=actor,
            user_id=memory.user_id,
            memory_id=memory_id,
            reason=reason or "metadata updated",
            payload={
                "metadata_keys": sorted(metadata or {}),
                "expires_at_changed": set_expiry,
            },
        )
    return memory


def expire(
    session: Session,
    *,
    actor: str,
    graph: GraphStore,
    idle_days: int | None = None,
    session_days: int | None = None,
) -> list[UUID]:
    """Tombstone every memory whose expires_at has passed, and with the retention
    settings, every one idle or (in a session) older than that: one EXPIRE entry each,
    its reason saying which."""
    with session.transaction():
        expired = session.memories.expire_due(idle_days=idle_days, session_days=session_days)
        ids = [memory_id for memory_id, _, _ in expired]
        session.memories.purge_provenance(ids)
        append_entries(
            session,
            [
                NewEntry(
                    action=AuditAction.EXPIRE,
                    actor=actor,
                    user_id=user_id,
                    memory_id=memory_id,
                    reason=why,
                )
                for memory_id, user_id, why in expired
            ],
        )
    try:
        graph.drop_memories(ids)
    except GraphError as exc:
        log.warning("graph still holds %d expired memories: %s", len(ids), exc)
    return ids
