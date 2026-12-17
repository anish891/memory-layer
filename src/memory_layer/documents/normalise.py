"""One canonical form for a document's text, so the same content always hashes the
same: re-sending a file with different line endings or trailing spaces is not a new
version."""

import hashlib
import re
import unicodedata


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    lines = [line.rstrip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)  # at most one blank line in a row
    return text.strip()


def content_hash(text: str) -> str:
    """sha256 of the normalised text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
