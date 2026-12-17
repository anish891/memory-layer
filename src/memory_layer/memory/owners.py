"""Writes that a forget overtook.

An add extracts with the LLM before it writes, and a document ingest embeds and
extracts for longer still, so a forget can commit while one is in flight. Without a
check, that request then wrote the forgotten person's turns and memories just after
the receipt said they were gone.

So a request notes where the audit log stood when it started writing (write_window),
forget takes the same per-user lock as writes (Session.lock_scope), and every write
for a user checks, under that lock, that no forget of that user was logged since
(check_not_forgotten). Either the write commits first and the forget then erases it,
or the forget commits first and the write is dropped: UserForgotten. A request that
starts after the forget writes normally: user ids get reused.

The audit log's seq is the clock, not wall time, so clocks that disagree between the
API and the database can't open a gap.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from memory_layer.connections import DB, checkout
from memory_layer.storage import Session


class UserForgotten(Exception):
    """The user was forgotten while this request was writing for them."""

    def __init__(self, user_id: str) -> None:
        super().__init__(
            "this user was forgotten while the request ran; nothing more was written for them"
        )
        self.user_id = user_id


# Per request (middleware.RequestWrites): the audit head when its first write began.
_started: ContextVar[list[int] | None] = ContextVar("write_started", default=None)


@contextmanager
def request_window() -> Iterator[None]:
    """One write window for everything a request does, background tasks included."""
    token = _started.set([])
    try:
        yield
    finally:
        _started.reset(token)


@contextmanager
def write_window(db: DB) -> Iterator[None]:
    """Note where the audit log stands, unless this request already did (its first
    write counts). Outside a request (scripts, tests), the window is this block."""
    held = _started.get()
    token = None
    if held is None:
        held = []
        token = _started.set(held)
    if not held:
        with checkout(db) as session:
            held.append(session.audit.head()[0])
    try:
        yield
    finally:
        if token is not None:
            _started.reset(token)


@contextmanager
def job_window(started_seq: int) -> Iterator[None]:
    """A background job's window: it opened when the job was queued."""
    token = _started.set([started_seq])
    try:
        yield
    finally:
        _started.reset(token)


def check_not_forgotten(session: Session, user_id: str | None) -> None:
    """UserForgotten if a forget of this user was logged since the window opened. Call
    it holding the user's lock (Session.lock_scope), inside the write's transaction."""
    held = _started.get()
    if user_id is None or not held:
        return
    if session.audit.forgotten_after(user_id, held[0]):
        raise UserForgotten(user_id)
