"""The vector_space table, and reading and rewriting stored vectors for a re-embed
(memory_layer/reembed.py). Each kind's text is rebuilt exactly as it was embedded when
written: a memory's text; a turn as "(when) role: content" (write.turn_text); a chunk
as its document title, heading and text, a line each (documents.DocumentIngester)."""

from typing import Any, LiteralString

import numpy as np
import psycopg
from psycopg import sql

from memory_layer.storage.base import VectorRepo

_TEXT: dict[str, tuple[LiteralString, LiteralString, LiteralString]] = {
    # kind: (table, the text it was embedded from, extra FROM)
    "memory": ("memories", "t.text", ""),
    "turn": (
        "turns",
        "coalesce('(' || t.said_at || ') ', '') || t.role || ': ' || t.content",
        "",
    ),
    "chunk": (
        "chunks",
        "concat_ws(E'\\n', nullif(d.title, ''), nullif(t.heading, ''), t.text)",
        " JOIN documents d ON d.id = t.document_id",
    ),
}
_PRESENT: dict[str, LiteralString] = {
    "memory": "t.text IS NOT NULL AND t.embedding IS NOT NULL",
    "turn": "t.content IS NOT NULL AND t.embedding IS NOT NULL",
    "chunk": "t.text IS NOT NULL AND t.embedding IS NOT NULL",
}


class PostgresVectorRepo(VectorRepo):
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def model(self) -> str | None:
        row = self._conn.execute("SELECT embedding_model FROM vector_space").fetchone()
        return row[0] if row else None

    def set_model(self, name: str) -> None:
        self._conn.execute(
            "INSERT INTO vector_space (embedding_model) VALUES (%s) ON CONFLICT (one) "
            "DO UPDATE SET embedding_model = excluded.embedding_model, set_at = now()",
            (name,),
        )

    def record_if_unset(self, name: str) -> None:
        self._conn.execute(
            "INSERT INTO vector_space (embedding_model) VALUES (%s) ON CONFLICT DO NOTHING",
            (name,),
        )

    def count(self, kind: str) -> int:
        table, _, joined = _TEXT[kind]
        query = sql.SQL("SELECT count(*) FROM {table} t{joined} WHERE {present}").format(
            table=sql.Identifier(table), joined=sql.SQL(joined), present=sql.SQL(_PRESENT[kind])
        )
        row = self._conn.execute(query).fetchone()
        return row[0] if row else 0

    def page(self, kind: str, *, after: str | None, limit: int) -> list[tuple[str, str]]:
        table, text, joined = _TEXT[kind]
        query = sql.SQL(
            "SELECT t.id::text, {text} FROM {table} t{joined} WHERE {present} "
            "AND (%(after)s::text IS NULL OR t.id::text > %(after)s) ORDER BY t.id::text "
            "LIMIT %(limit)s"
        ).format(
            text=sql.SQL(text),
            table=sql.Identifier(table),
            joined=sql.SQL(joined),
            present=sql.SQL(_PRESENT[kind]),
        )
        rows = self._conn.execute(query, {"after": after, "limit": limit}).fetchall()
        return [(row[0], row[1]) for row in rows]

    def set_embeddings(self, kind: str, rows: list[tuple[str, np.ndarray]]) -> None:
        table = _TEXT[kind][0]
        with self._conn.cursor() as cur:
            cur.executemany(
                sql.SQL("UPDATE {table} SET embedding = %s WHERE id::text = %s").format(
                    table=sql.Identifier(table)
                ),
                [(vector, row_id) for row_id, vector in rows],
            )
