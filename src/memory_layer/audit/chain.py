"""Hash chain for the audit log. Pure functions, no database: every storage backend
seals and verifies entries with this module.

Each entry stores hash = sha256(prev_hash + canonical_json(entry)). Changing any field of
any entry, or removing an entry from the middle, breaks every link after it.

What the chain cannot prove on its own: if the newest entries are removed, the
remaining chain is still valid. Catching that needs an anchor, a (seq, hash) pair kept
somewhere else. Every forget receipt is one: verify against it and a log cut short
before that point fails.
"""

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel

GENESIS_HASH = "0" * 64


class AuditAction(StrEnum):
    ADD = "ADD"
    UPDATE = "UPDATE"
    SUPERSEDE = "SUPERSEDE"
    CONFLICT = "CONFLICT"
    ACCESS = "ACCESS"
    FORGET = "FORGET"
    CONFIRM = "CONFIRM"
    REJECT = "REJECT"
    EXPIRE = "EXPIRE"
    KEY_CREATE = "KEY_CREATE"
    KEY_REVOKE = "KEY_REVOKE"
    QUARANTINE = "QUARANTINE"
    REVERT = "REVERT"
    RESTORE = "RESTORE"
    PROFILE = "PROFILE"
    REFLECT = "REFLECT"
    SCREEN = "SCREEN"
    IMPORT = "IMPORT"
    # Documents and connectors (migration 0025).
    DOC_ADD = "DOC_ADD"
    DOC_VERSION = "DOC_VERSION"
    DOC_DELETE = "DOC_DELETE"
    DOC_REVERT = "DOC_REVERT"
    CONNECTOR_CREATE = "CONNECTOR_CREATE"
    CONNECTOR_UPDATE = "CONNECTOR_UPDATE"
    CONNECTOR_DISCONNECT = "CONNECTOR_DISCONNECT"
    SYNC_RUN = "SYNC_RUN"
    # Everything about a user exported (migration 0031).
    EXPORT = "EXPORT"
    # One memory forgotten, not a whole user (migration 0038).
    MEMORY_FORGET = "MEMORY_FORGET"
    # What a session stored with no user id, forgotten (migration 0039).
    SESSION_FORGET = "SESSION_FORGET"


def _no_payload() -> dict[str, Any]:
    return {}


@dataclass(frozen=True)
class AuditEntry:
    seq: int
    action: str  # an AuditAction, or an application's APP_* action
    actor: str
    created_at: datetime
    prev_hash: str
    hash: str
    memory_id: UUID | None = None
    reason: str | None = None
    payload: dict[str, Any] = field(default_factory=_no_payload)
    user_id: str | None = None


@dataclass(frozen=True)
class NewEntry:
    """One entry to append; seq, time and hashes are filled in when it's written."""

    action: AuditAction | str
    actor: str
    memory_id: UUID | None = None
    reason: str | None = None
    payload: dict[str, Any] = field(default_factory=_no_payload)
    user_id: str | None = None


def seal_entries(new: list[NewEntry], *, last_seq: int, prev_hash: str) -> list[AuditEntry]:
    """Number, time-stamp and hash entries to follow a chain whose head is (last_seq,
    prev_hash): exactly what appending them one at a time would give. Every storage
    backend seals with this, so a chain written by one verifies on another."""
    entries: list[AuditEntry] = []
    for offset, item in enumerate(new, start=1):
        entry = _seal(item, seq=last_seq + offset, prev_hash=prev_hash)
        entries.append(entry)
        prev_hash = entry.hash
    return entries


def _seal(item: NewEntry, *, seq: int, prev_hash: str) -> AuditEntry:
    created_at = datetime.now(UTC)
    canonical = canonical_json(
        seq=seq,
        action=item.action,
        actor=item.actor,
        created_at=created_at,
        memory_id=item.memory_id,
        reason=item.reason,
        payload=item.payload,
        user_id=item.user_id,
    )
    return AuditEntry(
        seq=seq,
        action=item.action,
        actor=item.actor,
        created_at=created_at,
        prev_hash=prev_hash,
        hash=compute_hash(prev_hash, canonical),
        memory_id=item.memory_id,
        reason=item.reason,
        payload=item.payload,
        user_id=item.user_id,
    )


def canonical_json(
    *,
    seq: int,
    action: str,
    actor: str,
    created_at: datetime,
    memory_id: UUID | None,
    reason: str | None,
    payload: dict[str, Any],
    user_id: str | None = None,
) -> str:
    """Serialise the hashed fields the same way every time, whatever their source.

    user_id is included only when set: entries written before it existed have none,
    and must still hash to what they were stored with."""
    body = {
        "seq": seq,
        "action": str(action),
        "actor": actor,
        # Normalise to UTC so the database session's time zone can't change the hash.
        "created_at": created_at.astimezone(UTC).isoformat(timespec="microseconds"),
        "memory_id": str(memory_id) if memory_id is not None else None,
        "reason": reason,
        "payload": payload,
    }
    if user_id is not None:
        body["user_id"] = user_id
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_hash(prev_hash: str, canonical: str) -> str:
    return hashlib.sha256((prev_hash + canonical).encode("utf-8")).hexdigest()


def hash_entry(entry: AuditEntry) -> str:
    """Recompute what an entry's hash should be from its contents."""
    canonical = canonical_json(
        seq=entry.seq,
        action=entry.action,
        actor=entry.actor,
        created_at=entry.created_at,
        memory_id=entry.memory_id,
        reason=entry.reason,
        payload=entry.payload,
        user_id=entry.user_id,
    )
    return compute_hash(entry.prev_hash, canonical)


class ChainBreak(BaseModel):
    seq: int
    reason: str


class Anchor(BaseModel):
    """A (seq, hash) pair recorded outside the database, e.g. from a forget receipt."""

    seq: int
    hash: str


class AnchorCheck(BaseModel):
    seq: int
    found: bool
    matches: bool


class ChainReport(BaseModel):
    ok: bool
    entries_checked: int
    head_hash: str
    # The last entry that checked out (0 for an empty log). Pass it with head_hash as
    # since_seq / since_hash next time to check only what was added after it.
    head_seq: int = 0
    since_seq: int | None = None
    first_break: ChainBreak | None = None
    anchor: AnchorCheck | None = None
    # Set when a full check was answered from a recent one (up to its head) plus a
    # check of what was added since: when that full check ran.
    full_check_at: datetime | None = None


def verify_chain(
    entries: Iterable[AuditEntry], anchor: Anchor | None = None, since: Anchor | None = None
) -> ChainReport:
    """Walk entries in seq order and stop at the first one that doesn't check out.

    With an anchor, the entry at anchor.seq must also exist and carry anchor.hash.

    With since (a head an earlier check reported), only what follows it is checked:
    entries must start at since.seq, that entry must still carry since.hash and match
    its contents, and every later one must chain onto it. Time is proportional to what
    was added. Entries before since.seq are not read again, so a change made to them
    after the earlier check goes unnoticed: run a full check now and then.
    """
    expected_prev = since.hash if since else GENESIS_HASH
    expected_seq = since.seq + 1 if since else 1
    checked = 0
    anchor_hash_seen = None
    first_break = None
    since_seen = since is None

    for entry in entries:
        if since is not None and not since_seen:
            since_seen = True
            if (
                entry.seq != since.seq
                or entry.hash != since.hash
                or hash_entry(entry) != entry.hash
            ):
                first_break = ChainBreak(
                    seq=since.seq, reason="the entry checked earlier is missing or has changed"
                )
                break
            if anchor and entry.seq == anchor.seq:
                anchor_hash_seen = entry.hash
            continue
        problem = _check_entry(entry, expected_seq=expected_seq, expected_prev=expected_prev)
        if problem:
            first_break = ChainBreak(seq=entry.seq, reason=problem)
            break
        if anchor and entry.seq == anchor.seq:
            anchor_hash_seen = entry.hash
        expected_prev = entry.hash
        expected_seq += 1
        checked += 1
    if not since_seen and since is not None:
        first_break = ChainBreak(
            seq=since.seq, reason="the entry checked earlier is missing or has changed"
        )

    anchor_check = None
    if anchor:
        anchor_check = AnchorCheck(
            seq=anchor.seq,
            found=anchor_hash_seen is not None,
            matches=anchor_hash_seen == anchor.hash,
        )
    return ChainReport(
        ok=first_break is None and (anchor_check is None or anchor_check.matches),
        entries_checked=checked,
        head_hash=expected_prev,
        head_seq=expected_seq - 1,
        since_seq=since.seq if since else None,
        first_break=first_break,
        anchor=anchor_check,
    )


def _check_entry(entry: AuditEntry, *, expected_seq: int, expected_prev: str) -> str | None:
    if entry.seq != expected_seq:
        return f"expected seq {expected_seq}, found {entry.seq}: entries missing or reordered"
    if entry.prev_hash != expected_prev:
        return "prev_hash does not match the previous entry's hash"
    if hash_entry(entry) != entry.hash:
        return "stored hash does not match contents: entry was altered"
    return None
