"""Keyset cursors for list endpoints (BE-013): the values of the last row a page
returned, so the next page starts after it. Opaque to callers: base64url JSON.

A page that may have more sends `X-Next-Cursor`; pass it back as `?cursor=`. Without
one, a list stopped at its cap and older rows couldn't be reached.
"""

import base64
import binascii
import json
from datetime import datetime
from typing import Any

from fastapi import HTTPException, Response

HEADER = "X-Next-Cursor"


def encode(*values: Any) -> str:
    plain = [v.isoformat() if isinstance(v, datetime) else v for v in values]
    return base64.urlsafe_b64encode(json.dumps(plain).encode()).decode().rstrip("=")


def decode(cursor: str | None, size: int) -> list[Any] | None:
    """The cursor's values, or None without one; 422 for one this server didn't make."""
    if cursor is None:
        return None
    try:
        values = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise HTTPException(422, "cursor isn't one this API returned") from None
    if not isinstance(values, list) or len(values) != size:
        raise HTTPException(422, "cursor isn't one this API returned")
    return values


def as_time(value: Any) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise HTTPException(422, "cursor isn't one this API returned") from None


def as_int(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise HTTPException(422, "cursor isn't one this API returned")
    return value


def send(response: Response, cursor: str | None) -> None:
    if cursor is not None:
        response.headers[HEADER] = cursor
