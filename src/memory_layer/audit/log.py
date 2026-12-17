"""Reading and writing the audit log, on whichever storage backend holds it.

Callers pass their own session so an audit entry commits (or rolls back) together
with the memory change it describes.

Keep personal text out of payloads: the log is append-only, so anything written here
survives a forget. Record ids, statuses and scores, not the fact text or excerpts.
"""

from collections.abc import Generator
from contextlib import closing
from typing import Any
from uuid import UUID

from memory_layer.audit.chain import (
    GENESIS_HASH,
    Anchor,
    AnchorCheck,
    AuditAction,
    AuditEntry,
    ChainBreak,
    ChainReport,
    NewEntry,
    hash_entry,
    verify_chain,
)
from memory_layer.storage import Session

__all__ = [
    "NewEntry",
    "append_entries",
    "append_entry",
    "check_anchor_entry",
    "entries_for",
    "entries_for_user",
    "iter_entries",
    "latest_ranking",
    "verify_log",
]


def append_entry(
    session: Session,
    *,
    action: AuditAction | str,
    actor: str,
    memory_id: UUID | None = None,
    reason: str | None = None,
    payload: dict[str, Any] | None = None,
    user_id: str | None = None,
) -> AuditEntry:
    [entry] = append_entries(
        session,
        [NewEntry(action, actor, memory_id, reason, payload or {}, user_id)],
    )
    return entry


def append_entries(session: Session, new: list[NewEntry]) -> list[AuditEntry]:
    """Append several entries as one batch. The chain is exactly what appending them
    one at a time would give; it's just one round trip instead of thousands."""
    return session.audit.append(new)


def iter_entries(
    session: Session, batch_size: int = 1000, from_seq: int = 1
) -> Generator[AuditEntry]:
    """Stream the log (from from_seq on) in seq order without loading it all."""
    return session.audit.iter_entries(from_seq=from_seq, batch_size=batch_size)


def entries_for(
    session: Session, memory_ids: list[UUID], *, accesses: int | None = None
) -> tuple[list[AuditEntry], bool]:
    return session.audit.entries_for(memory_ids, accesses=accesses)


def latest_ranking(session: Session, memory_id: UUID) -> AuditEntry | None:
    """The most recent time search returned this memory (ACCESS entries with a score)."""
    return session.audit.latest_ranking(memory_id)


def entries_for_user(
    session: Session,
    user_id: str,
    *,
    action: str | None = None,
    limit: int = 100,
    after_seq: int | None = None,
    exclude_action: str | None = None,
    before_seq: int | None = None,
) -> list[AuditEntry]:
    """Newest first: everything the log records about one user (optionally one action,
    or all but one, and only entries after a seq: what changed since last looked; or
    before one: the next, older page)."""
    return session.audit.entries_for_user(
        user_id,
        action=action,
        limit=limit,
        after_seq=after_seq,
        exclude_action=exclude_action,
        before_seq=before_seq,
    )


def verify_log(
    session: Session, anchor: Anchor | None = None, since: Anchor | None = None
) -> ChainReport:
    """The whole chain, or (since: a head reported earlier) only what follows it."""
    entries = iter_entries(session, from_seq=since.seq if since else 1)
    # closing() ends the scan (and its transaction) even when verification stops at a
    # break.
    with closing(entries):
        report = verify_chain(entries, anchor, since)
    if (
        anchor is not None
        and report.anchor is not None
        and not report.anchor.found
        and report.first_break is not None
        and report.first_break.seq <= anchor.seq
    ):
        # The walk stopped at a break before reaching the anchor: say whether the
        # entry is there, but it can't be vouched for, so it doesn't match.
        report.anchor.found = session.audit.entry_at(anchor.seq) is not None
    return report


def check_anchor_entry(session: Session, anchor: Anchor) -> tuple[AnchorCheck, ChainBreak | None]:
    """One entry, on its own: it must carry the anchor's hash, its contents must still
    hash to it, and it must link to the stored hash of the entry before it.

    Used where the rest of the chain was checked recently and isn't read again: the
    receipt's own entry is the one a forger would change, and checking it costs two
    row reads."""
    entry = session.audit.entry_at(anchor.seq)
    if entry is None:
        return AnchorCheck(seq=anchor.seq, found=False, matches=False), None
    if hash_entry(entry) != entry.hash:
        reason = "stored hash does not match contents: entry was altered"
        return AnchorCheck(seq=anchor.seq, found=True, matches=False), ChainBreak(
            seq=entry.seq, reason=reason
        )
    previous = session.audit.entry_at(entry.seq - 1) if entry.seq > 1 else None
    expected_prev = previous.hash if previous is not None else GENESIS_HASH
    if (entry.seq > 1 and previous is None) or entry.prev_hash != expected_prev:
        reason = "prev_hash does not match the previous entry's hash"
        return AnchorCheck(seq=anchor.seq, found=True, matches=False), ChainBreak(
            seq=entry.seq, reason=reason
        )
    return AnchorCheck(seq=anchor.seq, found=True, matches=entry.hash == anchor.hash), None
