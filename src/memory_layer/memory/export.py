"""Exporting everything stored about one user: for an access or portability request
(a DSAR), or to review what an agent knows about someone.

The export is a stream of JSON objects, one per line:

    {"type": "export", "user_id": ..., "exported_at": ..., "audit_seq": ..., "kinds": [...]}
    {"type": "memory", "row": {...}}            # one per stored row, kind by kind
    ...
    {"type": "end", "counts": {"memory": 12, "turn": 340, ...}}

Every row the database holds for the user is in it: memories (every version and
status, quarantined and reverted ones included), provenance, turns, documents and
their versions and chunks, profiles, import and connector records, and the audit
entries about the user. Text appears as stored, so what sensitive-data screening
redacted stays redacted. Forgotten rows are left out (forget erased their content),
and so are embeddings. A stream that stops before the "end" line was cut short.

Tables are read in pages, each on a connection taken for that page only, so an export
of any size holds no connection for long. It is not a snapshot: a write that lands
while the export runs may or may not be in it.

The request is audited (EXPORT) before the first row is read, so an export that is
started and abandoned is still on record.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry
from memory_layer.connections import DB, checkout

PAGE_ROWS = 500


def export_user(db: DB, user_id: str, *, actor: str, reason: str) -> Iterator[dict[str, Any]]:
    with checkout(db) as session:
        kinds = session.export.kinds
        entry = append_entry(
            session,
            action=AuditAction.EXPORT,
            actor=actor,
            user_id=user_id,
            reason=reason,
        )
    yield {
        "type": "export",
        "user_id": user_id,
        "exported_at": datetime.now(UTC).isoformat(),
        "audit_seq": entry.seq,
        "kinds": list(kinds),
    }
    counts: dict[str, int] = {}
    for kind in kinds:
        counts[kind] = 0
        after: str | None = None
        while True:
            with checkout(db) as session:
                page = session.export.page(kind, user_id, after=after, limit=PAGE_ROWS)
            for key, row in page:
                counts[kind] += 1
                after = key
                yield {"type": kind, "row": row}
            if len(page) < PAGE_ROWS:
                break
    yield {"type": "end", "counts": counts}
