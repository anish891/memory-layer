"""Everything stored about one user, table by table, for an export (memory/export.py).

Each table is read in pages ordered by its key (keyset paging), so an export of any
size never holds more than one page. Rows go out as Postgres builds them with
to_jsonb, less the columns that are only search machinery (embeddings, text-search
vectors), so a column added later is exported without a change here. Forgotten rows
are left out: forget erased their content, and what remains is ids and times.
"""

from dataclasses import dataclass
from typing import Any, LiteralString

import psycopg
from psycopg import sql

from memory_layer.storage.base import ExportRepo


@dataclass(frozen=True)
class _Table:
    source: LiteralString  # FROM ..., with the exported table aliased t
    where: LiteralString  # the user's rows (%(user_id)s)
    key: LiteralString  # unique and ordered: pages go by it
    key_type: LiteralString
    drop: tuple[str, ...] = ()


_TABLES: dict[str, _Table] = {
    "memory": _Table(
        "memories t",
        "t.user_id = %(user_id)s AND t.forgotten_at IS NULL",
        "t.id",
        "uuid",
        ("embedding", "text_tsv", "entities_lower"),
    ),
    "provenance": _Table(
        "provenance t JOIN memories m ON m.id = t.memory_id",
        "m.user_id = %(user_id)s AND m.forgotten_at IS NULL",
        "t.id",
        "bigint",
    ),
    "turn": _Table(
        "turns t",
        "t.user_id = %(user_id)s AND t.forgotten_at IS NULL",
        "t.id",
        "uuid",
        ("embedding", "content_tsv"),
    ),
    "document": _Table(
        "documents t", "t.user_id = %(user_id)s AND t.forgotten_at IS NULL", "t.id", "uuid"
    ),
    "document_version": _Table(
        "document_versions t JOIN documents d ON d.id = t.document_id",
        "d.user_id = %(user_id)s AND t.forgotten_at IS NULL",
        "t.id",
        "uuid",
    ),
    "chunk": _Table(
        "chunks t",
        "t.user_id = %(user_id)s AND t.forgotten_at IS NULL",
        "t.id",
        "uuid",
        ("embedding", "text_tsv"),
    ),
    "profile": _Table("profiles t", "t.user_id = %(user_id)s", "t.version", "integer"),
    "import": _Table("imports t", "t.user_id = %(user_id)s", "t.id", "uuid"),
    "connector": _Table("connectors t", "t.user_id = %(user_id)s", "t.id", "uuid"),
    "audit_entry": _Table("audit_log t", "t.user_id = %(user_id)s", "t.seq", "bigint"),
}


class PostgresExportRepo(ExportRepo):
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    @property
    def kinds(self) -> tuple[str, ...]:
        return tuple(_TABLES)

    def page(
        self, kind: str, user_id: str, *, after: str | None, limit: int
    ) -> list[tuple[str, dict[str, Any]]]:
        table = _TABLES[kind]
        # Every piece of the statement is a constant above; only values are parameters.
        query = sql.SQL(
            "SELECT {key}::text, to_jsonb(t) - %(drop)s::text[] FROM {source} "
            "WHERE {where} AND (%(after)s::text IS NULL OR {key} > %(after)s::{key_type}) "
            "ORDER BY {key} LIMIT %(limit)s"
        ).format(
            key=sql.SQL(table.key),
            source=sql.SQL(table.source),
            where=sql.SQL(table.where),
            key_type=sql.SQL(table.key_type),
        )
        rows = self._conn.execute(
            query,
            {"user_id": user_id, "drop": list(table.drop), "after": after, "limit": limit},
        ).fetchall()
        return [(row[0], row[1]) for row in rows]
