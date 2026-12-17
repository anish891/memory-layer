"""Which users have memories: a small directory for consoles and admin tools."""

from datetime import datetime

from pydantic import BaseModel, Field

from memory_layer import cursors
from memory_layer.storage import Session

# Statuses that count as something the system holds about a person right now.
CURRENT = ("active", "unconfirmed", "quarantined", "conflicted")
PENDING = ("unconfirmed", "quarantined", "conflicted")


class UserSummary(BaseModel):
    user_id: str
    memories: int = Field(
        description="Current memories: active, unconfirmed, quarantined "
        "or conflicted (not replaced, rejected, reverted or forgotten)."
    )
    pending: int = Field(description="Of those, waiting for a confirm or reject.")
    last_activity: datetime = Field(description="When the newest memory was recorded.")


class UserList(BaseModel):
    users: list[UserSummary]
    truncated: bool = Field(description="True if there are more users than the limit.")
    next_cursor: str | None = Field(
        default=None, description="Pass as ?cursor= for the next page, when truncated."
    )


def list_users(
    session: Session,
    *,
    user_prefix: str | None,
    contains: str | None,
    limit: int,
    before: tuple[datetime, str] | None = None,
) -> UserList:
    """Users with at least one current memory, most recently active first. A user whose
    memories were all forgotten, replaced or reverted isn't listed."""
    rows = session.memories.list_users(
        user_prefix=user_prefix,
        contains=contains,
        limit=limit + 1,
        current=CURRENT,
        pending=PENDING,
        before=before,
    )
    users = [UserSummary(**row) for row in rows[:limit]]
    more = len(rows) > limit
    last = users[-1] if users else None
    return UserList(
        users=users,
        truncated=more,
        next_cursor=cursors.encode(last.last_activity, last.user_id) if more and last else None,
    )
