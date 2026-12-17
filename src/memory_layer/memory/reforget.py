"""Forgetting again after a restore.

A backup holds whatever was stored when it was taken. Restore it, and every user
forgotten since comes back: their memories, turns and documents, and an audit log
that ends before their FORGET entry. Only a record kept outside the database can say
who those users were. That record is the forget receipts: the ones the API returned
(keep them, e.g. in the ticket of each erasure request), or a ledger of them taken
from the audit log on a schedule (forget_ledger), stored apart from the backups.

replay reads those receipts against the restored database. A receipt whose entry is
in the restored log, with the same hash, was taken before the backup: nothing to do.
Any other receipt is forgotten again, with a new receipt whose reason names the old
one, so running replay twice forgets nobody twice. Run it after the restore and before
the API serves anyone: an entry written in between can take the seq of a receipt's
entry, and that receipt is then forgotten again to be safe ("log_differs").
"""

import json
from collections.abc import Iterable
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from memory_layer.audit.chain import AuditEntry
from memory_layer.memory.forget import (
    ForgetReceipt,
    MemoryForgetReceipt,
    SessionForgetReceipt,
    erase_memories,
    forget_session,
    forget_user,
)
from memory_layer.memory.graph import GraphStore
from memory_layer.memory.models import Scope
from memory_layer.storage import Session

AnyReceipt = ForgetReceipt | MemoryForgetReceipt | SessionForgetReceipt


def receipt_from(entry: AuditEntry) -> ForgetReceipt:
    """The receipt a forget returned, rebuilt from its summary entry."""
    payload = entry.payload
    return ForgetReceipt(
        receipt_id=payload["receipt_id"],
        user_id=payload.get("user_id") or entry.user_id or "",
        memories_forgotten=payload.get("memories_forgotten", 0),
        turns_forgotten=payload.get("turns_forgotten", 0),
        documents_forgotten=payload.get("documents_forgotten", 0),
        chunks_forgotten=payload.get("chunks_forgotten", 0),
        connectors_disconnected=payload.get("connectors_disconnected", 0),
        graph_purged=payload.get("graph", "none") != "none",
        reason=entry.reason or "",
        forgotten_at=entry.created_at,
        audit_seq=entry.seq,
        chain_head=entry.hash,
    )


REASON = "re-applied after a restore: receipt {receipt_id}"


def memory_receipt_from(entry: AuditEntry) -> MemoryForgetReceipt:
    """The receipt a forget of one memory returned, rebuilt from its summary entry."""
    payload = entry.payload
    scope = Scope.model_validate(payload.get("scope") or {"user_id": entry.user_id})
    return MemoryForgetReceipt(
        receipt_id=payload["receipt_id"],
        user_id=entry.user_id,
        scope=scope,
        memory_ids=[UUID(i) for i in payload.get("memory_ids", [])],
        turn_message_ids=payload.get("turn_message_ids", []),
        turns_forgotten=payload.get("turns_forgotten", 0),
        reason=entry.reason or "",
        forgotten_at=entry.created_at,
        audit_seq=entry.seq,
        chain_head=entry.hash,
    )


def session_receipt_from(entry: AuditEntry) -> SessionForgetReceipt:
    """The receipt a forget of a session's anonymous rows returned, from its summary."""
    payload = entry.payload
    return SessionForgetReceipt(
        receipt_id=payload["receipt_id"],
        session_id=payload["session_id"],
        agent_id=payload.get("agent_id"),
        memories_forgotten=payload.get("memories_forgotten", 0),
        turns_forgotten=payload.get("turns_forgotten", 0),
        documents_forgotten=payload.get("documents_forgotten", 0),
        chunks_forgotten=payload.get("chunks_forgotten", 0),
        connectors_disconnected=payload.get("connectors_disconnected", 0),
        reason=entry.reason or "",
        forgotten_at=entry.created_at,
        audit_seq=entry.seq,
        chain_head=entry.hash,
    )


def parse_receipt(line: str) -> AnyReceipt:
    """A ledger line or a receipt the API returned, of either kind."""
    data = json.loads(line)
    if data.get("kind") == "memory":
        return MemoryForgetReceipt.model_validate(data)
    if data.get("kind") == "session":
        return SessionForgetReceipt.model_validate(data)
    return ForgetReceipt.model_validate(data)


def forget_ledger(session: Session, *, after_seq: int = 0) -> list[AnyReceipt]:
    """Every forget's receipt after a seq, users' and single memories', oldest first."""
    users: list[AnyReceipt] = [
        receipt_from(entry) for entry in session.audit.forget_summaries(after_seq=after_seq)
    ]
    memories: list[AnyReceipt] = [
        memory_receipt_from(entry)
        for entry in session.audit.memory_forget_summaries(after_seq=after_seq)
    ]
    sessions: list[AnyReceipt] = [
        session_receipt_from(entry)
        for entry in session.audit.session_forget_summaries(after_seq=after_seq)
    ]
    return sorted(users + memories + sessions, key=lambda r: r.audit_seq)


class Replayed(BaseModel):
    receipt_id: str
    user_id: str | None
    audit_seq: int
    # in_log: the restored log has it; nothing done. replayed_before: an earlier replay
    # forgot the user again for it; nothing done. forgotten: not in the restored log,
    # forgotten again. log_differs: another entry has its seq; forgotten again to be
    # safe. would_forget: a dry run's "forgotten" or "log_differs".
    outcome: Literal["in_log", "replayed_before", "forgotten", "log_differs", "would_forget"]
    new_receipt: AnyReceipt | None = None


def replay(
    session: Session,
    receipts: Iterable[AnyReceipt],
    *,
    actor: str,
    graph: GraphStore | None = None,
    dry_run: bool = False,
) -> list[Replayed]:
    results = []
    replayed = {
        entry.reason
        for entries in (
            session.audit.forget_summaries(),
            session.audit.memory_forget_summaries(),
            session.audit.session_forget_summaries(),
        )
        for entry in entries
    }
    for receipt in sorted(receipts, key=lambda r: r.audit_seq):
        entry = session.audit.entry_at(receipt.audit_seq)
        base = {
            "receipt_id": str(receipt.receipt_id),
            "user_id": getattr(receipt, "user_id", None),
            "audit_seq": receipt.audit_seq,
        }
        if entry is not None and entry.hash == receipt.chain_head:
            results.append(Replayed(**base, outcome="in_log"))
            continue
        reason = REASON.format(receipt_id=receipt.receipt_id)
        if reason in replayed:
            results.append(Replayed(**base, outcome="replayed_before"))
            continue
        outcome = "forgotten" if entry is None else "log_differs"
        if dry_run:
            results.append(Replayed(**base, outcome="would_forget"))
            continue
        if isinstance(receipt, SessionForgetReceipt):
            new: AnyReceipt = forget_session(
                session,
                receipt.session_id,
                reason=reason,
                actor=actor,
                agent_id=receipt.agent_id,
                graph=graph,
            )
        elif isinstance(receipt, MemoryForgetReceipt):
            new = erase_memories(
                session,
                receipt.scope,
                receipt.memory_ids,
                receipt.turn_message_ids,
                reason=reason,
                actor=actor,
                graph=graph,
            )
        else:
            new = forget_user(session, receipt.user_id, reason=reason, actor=actor, graph=graph)
        results.append(Replayed(**base, outcome=outcome, new_receipt=new))
    return results
