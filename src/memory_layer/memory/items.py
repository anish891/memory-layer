"""Commitments and complaints: memories that stay open until someone closes them."""

from uuid import UUID

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry
from memory_layer.memory.models import MemoryRecord
from memory_layer.storage import Session


class NotAnOpenItem(ValueError):
    pass


def close_item(session: Session, memory_id: UUID, *, note: str | None, actor: str) -> MemoryRecord:
    """Mark a commitment as done or a complaint as resolved. The note is kept with the
    memory (and erased by forget); the audit log only records that it was closed."""
    with session.transaction():
        if not session.memories.close_item(memory_id, note):
            raise NotAnOpenItem("not an open commitment or complaint")
        closed = session.memories.existing_memory(memory_id)
        append_entry(
            session,
            action=AuditAction.UPDATE,
            actor=actor,
            user_id=closed.user_id,
            memory_id=memory_id,
            reason="item closed",
            payload={"item_state": "closed", "has_note": note is not None},
        )
    return session.memories.existing_memory(memory_id)
