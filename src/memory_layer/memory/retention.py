"""Expiry and retention: what `python -m memory_layer.expire` and the API's own
background thread (worker.py, every MEMORY_LAYER_EXPIRE_EVERY_MINUTES) run.

- Memories and documents past their `expires_at` become tombstones, as forget leaves.
- With MEMORY_LAYER_RETENTION_IDLE_DAYS, so do memories no search has returned in that
  many days (or, if none ever has, made that long ago).
- With MEMORY_LAYER_RETENTION_SESSION_DAYS, so do memories that belong to a session and
  are that old.
- With MEMORY_LAYER_RETENTION_TURN_DAYS, kept conversation turns that old are erased.

The retention settings are off by default: deleting what a deployment didn't ask to
delete is worse than keeping it. Each run is safe alongside another (two API
processes, or the CLI): a row already erased isn't erased, or audited, twice.
"""

import logging
from dataclasses import dataclass
from uuid import UUID

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import NewEntry, append_entries
from memory_layer.config import Settings
from memory_layer.memory.documents import expire_documents
from memory_layer.memory.graph import GraphStore
from memory_layer.memory.updates import expire
from memory_layer.storage import Session

log = logging.getLogger(__name__)

# How long POST /memories/add keeps an answer for a retry with the same Idempotency-Key.
IDEMPOTENCY_HOURS = 24.0


@dataclass(frozen=True)
class ExpiryRun:
    memories: list[UUID]
    documents: list[UUID]
    turns: int
    answers: int = 0  # answers kept for retried adds (Idempotency-Key), past 24 hours

    def summary(self) -> str:
        def count(n: int, one: str, many: str) -> str:
            return f"{n} {one if n == 1 else many}"

        return (
            f"expired {count(len(self.memories), 'memory', 'memories')}, "
            f"{count(len(self.documents), 'document', 'documents')} and "
            f"{count(self.turns, 'turn', 'turns')}"
        )


def expire_turns(session: Session, *, actor: str, older_than_days: int) -> int:
    """Erase turns kept longer than this: one EXPIRE entry per user, with the count."""
    with session.transaction():
        erased = session.turns.expire_turns(older_than_days)
        append_entries(
            session,
            [
                NewEntry(
                    action=AuditAction.EXPIRE,
                    actor=actor,
                    user_id=user_id,
                    reason=f"turns older than {older_than_days} days",
                    payload={"turns_forgotten": count},
                )
                for user_id, count in erased
            ],
        )
    return sum(count for _, count in erased)


def run_expiry(session: Session, *, settings: Settings, graph: GraphStore, actor: str) -> ExpiryRun:
    memories = expire(
        session,
        actor=actor,
        graph=graph,
        idle_days=settings.retention_idle_days,
        session_days=settings.retention_session_days,
    )
    documents = expire_documents(session, actor=actor)
    turns = (
        expire_turns(session, actor=actor, older_than_days=settings.retention_turn_days)
        if settings.retention_turn_days is not None
        else 0
    )
    with session.transaction():
        answers = session.idempotency.expire(IDEMPOTENCY_HOURS)
    return ExpiryRun(memories, documents, turns, answers)
