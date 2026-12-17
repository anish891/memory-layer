"""When each message was said, as a time: what a memory's validity starts from.

Message timestamps are free text (whatever the client sends), so only common forms
are read: ISO 8601, email (RFC 2822) dates, and a few written forms such as LoCoMo's
"1:56 pm on 8 May, 2023". A message whose timestamp can't be read is dated like its
nearest neighbour that can; a conversation with none is dated observed_at, if given.
None means "now": live chat keeps the time it was written.
"""

from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from memory_layer.memory.models import Message

_WRITTEN = (
    "%I:%M %p on %d %B, %Y",  # 1:56 pm on 8 May, 2023 (LoCoMo)
    "%I:%M %p on %d %B %Y",
    "%d %B %Y %H:%M",
    "%d %B %Y",  # 8 May 2023
    "%d %b %Y",
    "%B %d, %Y",  # May 8, 2023
    "%b %d, %Y",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d",
)


def parse_when(text: str | None) -> datetime | None:
    """A timestamp as an aware datetime, or None if it can't be read. A time without a
    zone is taken as UTC."""
    if not text or not text.strip():
        return None
    text = text.strip()
    found: datetime | None = None
    with suppress(ValueError):
        found = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if found is None:
        try:
            found = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            found = None
    if found is None:
        for form in _WRITTEN:
            try:
                found = datetime.strptime(text, form)
                break
            except ValueError:
                continue
    if found is None:
        return None
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def event_times(
    messages: Sequence[Message], observed_at: datetime | None
) -> dict[str, datetime | None]:
    """Each message id's time: its own, its nearest earlier neighbour's, its nearest
    later one's, else observed_at, else None (now). Never in the future."""
    own = [parse_when(m.timestamp) for m in messages]
    times: list[datetime | None] = []
    last = None
    for when in own:
        last = when or last
        times.append(last)
    following = None
    for i in range(len(own) - 1, -1, -1):
        following = own[i] or following
        times[i] = times[i] or following
    if observed_at is not None and observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=UTC)
    now = datetime.now(UTC)
    return {
        m.id: min(when, now) if (when := t or observed_at) is not None else None
        for m, t in zip(messages, times, strict=True)
    }
