import json
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, field_validator

from memory_layer import cursors
from memory_layer.audit.chain import Anchor, AuditEntry, ChainReport
from memory_layer.audit.log import append_entry, check_anchor_entry, entries_for_user, verify_log
from memory_layer.config import get_settings
from memory_layer.db import Caller, DBSession, charge_expensive

router = APIRouter(prefix="/audit", tags=["audit"])

MAX_PAYLOAD_BYTES = 8_000
# audit_log.seq is a bigint.
MAX_SEQ = 2**63 - 1


class AppEvent(BaseModel):
    # The APP_ prefix means an application's event can never pass for one of
    # memory_layer's own actions.
    action: str = Field(
        pattern=r"^APP_[A-Z][A-Z0-9_]{0,35}$",
        description="Your event's name, prefixed APP_, e.g. APP_REDACTED or APP_CONSENT.",
    )
    actor: str = Field(min_length=1, max_length=100)
    user_id: str | None = Field(default=None, max_length=200)
    memory_id: UUID | None = None
    reason: str | None = Field(default=None, max_length=500)
    payload: dict[str, Any] = Field(
        default_factory=dict,
        description="Ids, counts and categories only: the log is kept forever and is never "
        "erased by forget, so never put what a person said or their details here.",
    )

    @field_validator("payload")
    @classmethod
    def _small(cls, payload: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(payload)) > MAX_PAYLOAD_BYTES:
            raise ValueError(f"payload is over {MAX_PAYLOAD_BYTES} bytes")
        return payload


@router.post("/events")
def record_event(event: AppEvent, caller: Caller, session: DBSession) -> AuditEntry:
    """Add an application's own event (consent given, a secret redacted) to the same
    hash-chained log as memory_layer's, so it's covered by /audit/verify and receipts.
    The event must name a user or memory the key may touch (admin keys: any)."""
    if event.user_id is None and event.memory_id is None:
        caller.require_admin()
    if event.user_id is not None:
        caller.require_user(event.user_id)
    if event.memory_id is not None:
        # Checked even when user_id is given: otherwise a key could file an event in
        # the history of a memory it may not touch.
        caller.require_memory(session, event.memory_id)
    return append_entry(
        session,
        action=event.action,
        actor=caller.actor(event.actor),
        user_id=event.user_id,
        memory_id=event.memory_id,
        reason=event.reason,
        payload=event.payload,
    )


@router.get("/entries")
def list_entries(
    caller: Caller,
    session: DBSession,
    response: Response,
    user_id: Annotated[str, Query(min_length=1)],
    action: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    after_seq: Annotated[int | None, Query(ge=0, le=MAX_SEQ)] = None,
    exclude_action: Annotated[str | None, Query()] = None,
    cursor: Annotated[
        str | None,
        Query(max_length=500, description="X-Next-Cursor from the previous page."),
    ] = None,
) -> list[AuditEntry]:
    """Newest first: what the log records about one user, e.g. action=APP_CONSENT.
    after_seq and exclude_action=ACCESS give what changed since you last looked, without
    the reads (every search writes ACCESS entries, which would crowd changes out). A
    full page sends X-Next-Cursor for the next, older one."""
    caller.require_user(user_id)
    after = cursors.decode(cursor, 1)
    page = entries_for_user(
        session,
        user_id,
        action=action,
        limit=limit,
        after_seq=after_seq,
        exclude_action=exclude_action,
        before_seq=cursors.as_int(after[0]) if after else None,
    )
    if len(page) == limit:
        cursors.send(response, cursors.encode(page[-1].seq))
    return page


@router.get("/verify")
def verify(
    caller: Caller,  # any valid key: the report holds no personal data
    request: Request,
    session: DBSession,
    anchor_seq: Annotated[int | None, Query(ge=1, le=MAX_SEQ)] = None,
    anchor_hash: Annotated[str | None, Query(pattern="^[0-9a-f]{64}$")] = None,
    since_seq: Annotated[int | None, Query(ge=1, le=MAX_SEQ)] = None,
    since_hash: Annotated[str | None, Query(pattern="^[0-9a-f]{64}$")] = None,
) -> ChainReport:
    """Recompute the hash chain and report the first entry that doesn't match.

    Pass a receipt's audit_seq and chain_head as anchor_seq / anchor_hash to also prove
    the log still contains that point, i.e. nothing after it was cut off.

    Pass an earlier report's head_seq / head_hash as since_seq / since_hash to check
    only the entries added since (the entry at since_seq must be unchanged).
    """
    if (anchor_seq is None) != (anchor_hash is None):
        raise HTTPException(422, "anchor_seq and anchor_hash go together")
    if (since_seq is None) != (since_hash is None):
        raise HTTPException(422, "since_seq and since_hash go together")
    anchor = None
    if anchor_seq is not None and anchor_hash is not None:
        anchor = Anchor(seq=anchor_seq, hash=anchor_hash)
    since = None
    if since_seq is not None and since_hash is not None:
        since = Anchor(seq=since_seq, hash=since_hash)
        if anchor is not None and anchor.seq < since.seq:
            raise HTTPException(422, "an anchor before since_seq isn't re-read: check it alone")
    if since is not None:
        return verify_log(session, anchor, since)
    # A full check reads the whole log: it counts against the tighter per-key limit
    # for expensive requests, and see _full_check for how it is bounded.
    charge_expensive(request, caller)
    return _full_check(request, session, anchor)


# --- Full checks, bounded ----------------------------------------------------------------
#
# A full check reads every entry, and every search adds some, so on a busy log it is
# the API's most expensive read: ten at once would take ten pooled connections for the
# whole scan. So only one runs at a time per process, and for a few minutes after one
# passes (MEMORY_LAYER_AUDIT_VERIFY_REUSE_SECONDS) the next is answered from it plus a
# check of what was added since. The log refuses UPDATE and DELETE (migration 0001), so
# entries a passing check read can only have changed through the database owner's own
# hands within that window, the same limit any check has between two runs.

# How long a full check waits for another one to finish before answering 503.
_WAIT_SECONDS = 30.0


@dataclass(frozen=True)
class _Verified:
    head: Anchor
    at: datetime
    monotonic: float


class _FullChecks:
    def __init__(self) -> None:
        self.running = threading.Lock()
        self.last: _Verified | None = None

    def recent(self, max_age: float) -> _Verified | None:
        last = self.last
        if last is None or not max_age or time.monotonic() - last.monotonic > max_age:
            return None
        return last


def _checks(request: Request) -> _FullChecks:
    state = request.app.state
    if not hasattr(state, "audit_full_checks"):
        state.audit_full_checks = _FullChecks()
    return state.audit_full_checks


def _full_check(request: Request, session, anchor: Anchor | None) -> ChainReport:
    checks = _checks(request)
    reuse = get_settings().audit_verify_reuse_seconds
    recent = checks.recent(reuse)
    if recent is None:
        if not checks.running.acquire(timeout=_WAIT_SECONDS):
            raise HTTPException(
                503,
                "another full check of the audit log is running; retry shortly",
                headers={"Retry-After": "10"},
            )
        try:
            recent = checks.recent(reuse)  # one finished while this one waited
            if recent is None:
                report = verify_log(session, anchor, None)
                if reuse and report.first_break is None and report.head_seq > 0:
                    checks.last = _Verified(
                        Anchor(seq=report.head_seq, hash=report.head_hash),
                        datetime.now(UTC),
                        time.monotonic(),
                    )
                return report
        finally:
            checks.running.release()
    return _from_recent(session, recent, anchor)


def _from_recent(session, recent: _Verified, anchor: Anchor | None) -> ChainReport:
    """A recent full check up to its head, plus a check of everything after it."""
    later = anchor if anchor is not None and anchor.seq > recent.head.seq else None
    report = verify_log(session, later, recent.head)
    if anchor is not None and later is None:
        # Inside what the full check read, which isn't read again: the receipt's own
        # entry is still recomputed from its contents and linked to the one before it,
        # so an edit to it is found even within the reuse window.
        report.anchor, broken = check_anchor_entry(session, anchor)
        if broken is not None and report.first_break is None:
            report.first_break = broken
        report.ok = report.first_break is None and report.anchor.matches
    report.full_check_at = recent.at
    return report
