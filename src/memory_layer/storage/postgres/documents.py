"""The documents, document_versions and chunks tables in Postgres. What to store, and
when a new version is due, is decided in memory/documents.py."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

import numpy as np
import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from memory_layer.connections import one
from memory_layer.memory.models import ChunkFilter, ChunkRecord, QueryTerms, Scope, ScoredChunk
from memory_layer.memory.scoring import idf
from memory_layer.storage.base import DocumentRepo, NewChunk
from memory_layer.storage.postgres.memories import owner_clauses, tsquery_lexeme

# Erases what a document said; keeps ids, scope, times and links (migration 0025).
_FORGET_DOCUMENTS = """
    UPDATE documents SET status = 'forgotten', title = NULL, external_id = NULL,
        metadata = '{}', forgotten_at = now(), updated_at = now()
"""
_FORGET_VERSIONS = """
    UPDATE document_versions SET status = 'forgotten', text = NULL, content_hash = NULL,
        forgotten_at = now()
    WHERE document_id = ANY(%s) AND status <> 'forgotten'
"""
_FORGET_CHUNKS = """
    WITH erased AS (
        UPDATE chunks SET status = 'forgotten', text = NULL, heading = NULL, embedding = NULL,
            sensitivity = '{}', forgotten_at = now(), valid_to = coalesce(valid_to, now())
        WHERE document_id = ANY(%s) AND status <> 'forgotten'
        RETURNING 1
    )
    SELECT count(*) FROM erased
"""


def _same_scope(scope: Scope) -> tuple[sql.Composable, dict[str, Any]]:
    """Exactly this scope: unset columns must be NULL, as for one document's owner."""
    clauses: list[sql.Composable] = []
    params: dict[str, Any] = {}
    for column in ("user_id", "agent_id", "session_id"):
        value = getattr(scope, column)
        if value is None:
            clauses.append(sql.SQL("{} IS NULL").format(sql.Identifier(column)))
        else:
            clauses.append(
                sql.SQL("{} = {}").format(sql.Identifier(column), sql.Placeholder(column))
            )
            params[column] = value
    return sql.SQL(" AND ").join(clauses), params


def chunk_filter_sql(which: ChunkFilter) -> tuple[sql.Composable, dict[str, Any]]:
    """WHERE clause and parameters (prefixed chunk_) for the chunks a filter allows,
    over the chunks table unqualified."""
    clauses, params = owner_clauses(which.scope, which.user_prefix)
    clauses.append(sql.SQL("embedding IS NOT NULL"))
    if which.as_of is None:
        statuses = ["active", "quarantined"] if which.include_quarantined else ["active"]
        clauses.append(
            sql.SQL(
                "status = ANY({}) AND (valid_to IS NULL OR valid_to > now()) "
                "AND (expires_at IS NULL OR expires_at > now())"
            ).format(sql.Literal(statuses))
        )
    else:
        # Belief windows, as for memories: what was current then, quarantined and
        # reverted chunks aside (they were never meant to be read).
        clauses.append(
            sql.SQL(
                "status = ANY({}) AND created_at <= %(chunk_as_of)s "
                "AND valid_from <= %(chunk_as_of)s "
                "AND (valid_to IS NULL OR valid_to > %(chunk_as_of)s) "
                "AND (expires_at IS NULL OR expires_at > %(chunk_as_of)s)"
            ).format(sql.Literal(["active", "superseded", "deleted"]))
        )
        params["chunk_as_of"] = which.as_of
    if which.trust:
        clauses.append(sql.SQL("trust = ANY(%(chunk_trust)s)"))
        params["chunk_trust"] = list(which.trust)
    if which.sensitivity:
        clauses.append(sql.SQL("sensitivity && %(chunk_sensitivity)s::text[]"))
        params["chunk_sensitivity"] = list(which.sensitivity)
    if which.exclude_sensitivity:
        clauses.append(sql.SQL("NOT (sensitivity && %(chunk_exclude)s::text[])"))
        params["chunk_exclude"] = list(which.exclude_sensitivity)
    return sql.SQL(" AND ").join(clauses), params


class PostgresDocumentRepo(DocumentRepo):
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    # --- Writing ---------------------------------------------------------------------------

    def lock_source(self, key: str) -> None:
        self._conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))", (key,))

    def find_by_external_id(self, scope: Scope, external_id: str) -> dict[str, Any] | None:
        where, params = _same_scope(scope)
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                sql.SQL(
                    "SELECT id, status FROM documents WHERE {} AND external_id = %(external_id)s"
                ).format(where),
                {**params, "external_id": external_id},
            ).fetchone()

    def find_by_content(self, scope: Scope, content_hash: str) -> dict[str, Any] | None:
        where, params = _same_scope(scope)
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                sql.SQL(
                    """
                    SELECT d.id, d.status FROM documents d
                    JOIN document_versions v ON v.document_id = d.id AND v.status = 'current'
                    WHERE {} AND d.external_id IS NULL AND d.status <> 'forgotten'
                      AND v.content_hash = %(hash)s
                    ORDER BY d.created_at LIMIT 1
                    """
                ).format(where),
                {**params, "hash": content_hash},
            ).fetchone()

    def current_version(self, document_id: UUID) -> dict[str, Any] | None:
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                "SELECT id, version, content_hash FROM document_versions "
                "WHERE document_id = %s AND status = 'current'",
                (document_id,),
            ).fetchone()

    def latest_version_number(self, document_id: UUID) -> int:
        row = self._conn.execute(
            "SELECT coalesce(max(version), 0) FROM document_versions WHERE document_id = %s",
            (document_id,),
        ).fetchone()
        return row[0] if row else 0

    def insert_document(
        self,
        scope: Scope,
        *,
        source_type: str,
        external_id: str | None,
        title: str | None,
        trust: str,
        metadata: dict[str, Any],
        expires_at: datetime | None,
        connector_id: UUID | None = None,
    ) -> UUID:
        inserted = self._conn.execute(
            """
            INSERT INTO documents (user_id, agent_id, session_id, source_type, external_id,
                                   title, trust, metadata, expires_at, connector_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                scope.user_id,
                scope.agent_id,
                scope.session_id,
                source_type,
                external_id,
                title,
                trust,
                Jsonb(metadata),
                expires_at,
                connector_id,
            ),
        )
        return one(inserted)[0]

    def update_document(
        self,
        document_id: UUID,
        *,
        title: str | None,
        metadata: dict[str, Any] | None,
        expires_at: datetime | None,
    ) -> None:
        self._conn.execute(
            """
            UPDATE documents SET status = 'active', deleted_at = NULL, updated_at = now(),
                title = coalesce(%s, title), metadata = coalesce(%s, metadata),
                expires_at = coalesce(%s, expires_at)
            WHERE id = %s
            """,
            (title, Jsonb(metadata) if metadata is not None else None, expires_at, document_id),
        )

    def supersede_current(self, document_id: UUID) -> UUID | None:
        row = self._conn.execute(
            "UPDATE document_versions SET status = 'superseded', superseded_at = now() "
            "WHERE document_id = %s AND status = 'current' RETURNING id",
            (document_id,),
        ).fetchone()
        if row is None:
            return None
        self._conn.execute(
            "UPDATE chunks SET status = 'superseded', valid_to = now() "
            "WHERE document_version_id = %s AND status IN ('active', 'quarantined')",
            (row[0],),
        )
        return row[0]

    def insert_version(
        self,
        document_id: UUID,
        *,
        version: int,
        content_hash: str,
        text: str,
        mime_type: str | None,
        byte_size: int | None,
        source_revision: str | None,
        fetched_at: datetime | None,
        extractor: str,
        extractor_version: str,
    ) -> UUID:
        inserted = self._conn.execute(
            """
            INSERT INTO document_versions (document_id, version, content_hash, text, mime_type,
                byte_size, source_revision, fetched_at, extractor, extractor_version)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                document_id,
                version,
                content_hash,
                text,
                mime_type,
                byte_size,
                source_revision,
                fetched_at,
                extractor,
                extractor_version,
            ),
        )
        return one(inserted)[0]

    def insert_chunks(
        self,
        version_id: UUID,
        document_id: UUID,
        scope: Scope,
        *,
        trust: str,
        chunks: Sequence[NewChunk],
        expires_at: datetime | None,
    ) -> list[UUID]:
        ids = []
        for c in chunks:
            inserted = self._conn.execute(
                """
                INSERT INTO chunks (document_version_id, document_id, user_id, agent_id,
                    session_id, ordinal, text, heading, char_start, char_end, embedding, trust,
                    status, sensitivity, expires_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    version_id,
                    document_id,
                    scope.user_id,
                    scope.agent_id,
                    scope.session_id,
                    c.ordinal,
                    c.text,
                    c.heading,
                    c.char_start,
                    c.char_end,
                    c.embedding,
                    trust,
                    c.status,
                    sorted(c.sensitivity),
                    expires_at,
                ),
            )
            ids.append(one(inserted)[0])
        return ids

    def chunks_to_extract(
        self, version_id: UUID, limit: int, *, stale_seconds: float
    ) -> list[dict[str, Any]]:
        with self._conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                # MATERIALIZED: picked once. As `WHERE id IN (SELECT ... LIMIT n)` the
                # planner may run the subquery again per row, claiming more than n.
                """
                WITH picked AS MATERIALIZED (
                    SELECT id FROM chunks
                    WHERE document_version_id = %(version)s AND status = 'active'
                      AND facts_extracted_at IS NULL
                      AND (extraction_claimed_at IS NULL
                           OR extraction_claimed_at < now() - make_interval(secs => %(stale)s))
                    ORDER BY ordinal
                    LIMIT %(limit)s
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE chunks SET extraction_claimed_at = now()
                FROM picked WHERE chunks.id = picked.id
                RETURNING chunks.id, chunks.heading, chunks.text, chunks.ordinal
                """,
                {"version": version_id, "stale": stale_seconds, "limit": limit},
            ).fetchall()
        rows.sort(key=lambda row: row["ordinal"])
        return [{k: row[k] for k in ("id", "heading", "text")} for row in rows]

    def release_claims(self, chunk_ids: list[UUID]) -> None:
        self._conn.execute(
            "UPDATE chunks SET extraction_claimed_at = NULL "
            "WHERE id = ANY(%s) AND facts_extracted_at IS NULL",
            (chunk_ids,),
        )

    def count_to_extract(self, version_id: UUID) -> int:
        (count,) = one(
            self._conn.execute(
                "SELECT count(*) FROM chunks WHERE document_version_id = %s "
                "AND status = 'active' AND facts_extracted_at IS NULL",
                (version_id,),
            )
        )
        return count

    def mark_extracted(self, chunk_ids: list[UUID]) -> None:
        self._conn.execute(
            "UPDATE chunks SET facts_extracted_at = now() WHERE id = ANY(%s)", (chunk_ids,)
        )

    # --- When a document changes, is deleted or reverted ------------------------------

    def version_checked(self, version_id: UUID) -> bool:
        row = self._conn.execute(
            "SELECT sources_checked_at IS NOT NULL FROM document_versions WHERE id = %s",
            (version_id,),
        ).fetchone()
        return bool(row and row[0])

    def mark_version_checked(self, version_id: UUID) -> None:
        self._conn.execute(
            "UPDATE document_versions SET sources_checked_at = now() WHERE id = %s",
            (version_id,),
        )

    def taught_only_by_earlier_versions(
        self, document_id: UUID, current_version_id: UUID
    ) -> list[UUID]:
        rows = self._conn.execute(
            """
            SELECT DISTINCT p.memory_id FROM provenance p
            JOIN chunks c ON c.id = p.chunk_id
            JOIN memories m ON m.id = p.memory_id
            WHERE c.document_id = %(doc)s AND c.document_version_id <> %(current)s
              AND p.reverted_at IS NULL AND p.relation IS DISTINCT FROM 'CONFIRMS'
              AND m.status IN ('active', 'conflicted', 'unconfirmed')
              AND m.source_changed_at IS NULL
              -- No other live source: not the current version, not another document,
              -- not a message, not a person's confirmation.
              AND NOT EXISTS (
                  SELECT 1 FROM provenance q LEFT JOIN chunks qc ON qc.id = q.chunk_id
                  WHERE q.memory_id = p.memory_id AND q.reverted_at IS NULL
                    AND (q.chunk_id IS NULL OR qc.document_id <> %(doc)s
                         OR qc.document_version_id = %(current)s)
              )
            ORDER BY p.memory_id
            """,
            {"doc": document_id, "current": current_version_id},
        ).fetchall()
        return [row[0] for row in rows]

    def restated_by_version(self, document_id: UUID, current_version_id: UUID) -> list[UUID]:
        rows = self._conn.execute(
            """
            SELECT DISTINCT p.memory_id FROM provenance p
            JOIN chunks c ON c.id = p.chunk_id
            JOIN memories m ON m.id = p.memory_id
            WHERE c.document_id = %s AND c.document_version_id = %s
              AND p.reverted_at IS NULL AND m.source_changed_at IS NOT NULL
            ORDER BY p.memory_id
            """,
            (document_id, current_version_id),
        ).fetchall()
        return [row[0] for row in rows]

    def set_source_changed(self, memory_ids: list[UUID], changed: bool) -> None:
        self._conn.execute(
            "UPDATE memories SET source_changed_at = CASE WHEN %s THEN now() END "
            "WHERE id = ANY(%s)",
            (changed, memory_ids),
        )

    def remove_document(self, document_id: UUID, status: str) -> int:
        """status: deleted (its past stays visible with as_of) or reverted (never)."""
        self._conn.execute(
            "UPDATE documents SET status = %(status)s, updated_at = now(), "
            "deleted_at = CASE WHEN %(status)s = 'deleted' THEN now() ELSE deleted_at END "
            "WHERE id = %(doc)s AND status <> 'forgotten'",
            {"status": status, "doc": document_id},
        )
        self._conn.execute(
            "UPDATE document_versions SET status = %s "
            "WHERE document_id = %s AND status = 'current'",
            (status, document_id),
        )
        (count,) = one(
            self._conn.execute(
                """
                WITH removed AS (
                    UPDATE chunks SET status = %(status)s,
                        valid_to = least(coalesce(valid_to, now()), now())
                    WHERE document_id = %(doc)s AND status IN ('active', 'quarantined')
                    RETURNING 1
                )
                SELECT count(*) FROM removed
                """,
                {"status": status, "doc": document_id},
            )
        )
        if status == "reverted":
            # Superseded chunks were never meant to be read either: as_of skips them too.
            self._conn.execute(
                "UPDATE chunks SET status = 'reverted' "
                "WHERE document_id = %s AND status = 'superseded'",
                (document_id,),
            )
        return count

    # --- Reading ---------------------------------------------------------------------------

    def list_documents(
        self,
        user_id: str,
        *,
        include_forgotten: bool,
        limit: int,
        before: tuple[datetime, UUID] | None = None,
    ) -> list[dict[str, Any]]:
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                """
                SELECT d.id, d.user_id, d.agent_id, d.session_id, d.source_type,
                       d.external_id, d.title, d.trust, d.status, d.created_at, d.updated_at,
                       d.expires_at,
                       v.id AS version_id, v.version, v.mime_type, v.byte_size,
                       (SELECT count(*) FROM chunks c
                        WHERE c.document_version_id = v.id) AS chunks,
                       (SELECT count(*) FROM chunks c
                        WHERE c.document_version_id = v.id
                          AND c.status = 'quarantined') AS chunks_quarantined,
                       (SELECT count(DISTINCT p.memory_id) FROM provenance p
                        JOIN chunks c ON c.id = p.chunk_id
                        WHERE c.document_id = d.id) AS facts_learned
                FROM documents d
                LEFT JOIN LATERAL (
                    SELECT * FROM document_versions
                    WHERE document_id = d.id ORDER BY version DESC LIMIT 1
                ) v ON true
                WHERE d.user_id = %s AND (%s OR d.status <> 'forgotten')
                  AND (%s::timestamptz IS NULL OR d.updated_at < %s
                       OR (d.updated_at = %s AND d.id > %s::uuid))
                ORDER BY d.updated_at DESC, d.id
                LIMIT %s
                """,
                (
                    user_id,
                    include_forgotten,
                    before[0] if before else None,
                    before[0] if before else None,
                    before[0] if before else None,
                    before[1] if before else None,
                    limit,
                ),
            ).fetchall()

    def get_document(self, document_id: UUID) -> dict[str, Any] | None:
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                "SELECT id, user_id, agent_id, session_id, source_type, connector_id, "
                "external_id, title, trust, status, metadata, created_at, updated_at, "
                "deleted_at, expires_at, forgotten_at FROM documents WHERE id = %s",
                (document_id,),
            ).fetchone()

    def versions(self, document_id: UUID) -> list[dict[str, Any]]:
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                """
                SELECT v.id, v.version, v.content_hash, v.mime_type, v.byte_size,
                       v.source_revision, v.fetched_at, v.extractor, v.extractor_version,
                       v.status, v.created_at, v.superseded_at, v.forgotten_at,
                       (SELECT count(DISTINCT p.memory_id) FROM provenance p
                        JOIN chunks c ON c.id = p.chunk_id
                        WHERE c.document_version_id = v.id) AS facts_learned
                FROM document_versions v WHERE v.document_id = %s ORDER BY v.version
                """,
                (document_id,),
            ).fetchall()

    def chunk_spans(self, document_id: UUID) -> list[dict[str, Any]]:
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                "SELECT id, document_version_id AS version_id, ordinal, char_start, char_end, "
                "status, sensitivity FROM chunks WHERE document_id = %s "
                "ORDER BY created_at, ordinal",
                (document_id,),
            ).fetchall()

    def chunks_of_version(self, version_id: UUID) -> list[dict[str, Any]]:
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                "SELECT id, ordinal, text, heading, char_start, char_end, status, sensitivity, "
                "valid_from, valid_to FROM chunks WHERE document_version_id = %s ORDER BY ordinal",
                (version_id,),
            ).fetchall()

    # --- Search ----------------------------------------------------------------------------

    def chunk_terms(self, query: str, which: ChunkFilter, rare_limit: int = 100) -> QueryTerms:
        where, params = chunk_filter_sql(which)
        rows = self._conn.execute(
            sql.SQL(
                """
                WITH words AS (
                    SELECT DISTINCT unnest(tsvector_to_array(to_tsvector('english', %(q)s))) AS t
                )
                SELECT 'n', '', count(*) FROM chunks WHERE {where}
                UNION ALL
                SELECT 'word', w.t, (
                    SELECT count(*) FROM chunks
                    WHERE {where} AND text_tsv @@ format('%%L', w.t)::tsquery
                ) FROM words w
                """
            ).format(where=where),
            {**params, "q": query},
        ).fetchall()
        n = next(count for kind, _, count in rows if kind == "n")
        found = {term: df for kind, term, df in rows if kind == "word" and df}
        return QueryTerms(
            words={term: idf(n, df) for term, df in found.items()},
            entities={},
            rare_words=[term for term, df in found.items() if df <= rare_limit],
            rare_entities=[],
        )

    def chunk_candidates(
        self, embedding: np.ndarray, terms: QueryTerms, which: ChunkFilter, limit: int
    ) -> list[ScoredChunk]:
        where, params = chunk_filter_sql(which)
        words, word_weights = list(terms.words), list(terms.words.values())
        rare = " | ".join(tsquery_lexeme(word) for word in terms.rare_words) or None
        query = sql.SQL(
            """
            WITH closest AS MATERIALIZED (
                SELECT id, embedding FROM chunks WHERE {where}
            ), pool AS (
                (SELECT id FROM closest ORDER BY embedding <=> %(embedding)s LIMIT %(limit)s)
                UNION
                SELECT id FROM chunks
                WHERE {where} AND %(rare)s::tsquery IS NOT NULL AND text_tsv @@ %(rare)s::tsquery
            )
            SELECT c.id, c.document_id, c.document_version_id AS version_id, v.version,
                   d.title, c.heading, c.text, c.char_start, c.char_end, c.trust, c.status,
                   c.sensitivity, c.valid_from, c.user_id,
                   1 - (c.embedding <=> %(embedding)s) AS similarity,
                   coalesce((
                       SELECT sum(q.w)
                       FROM unnest(%(words)s::text[], %(word_w)s::float8[]) q(l, w)
                       WHERE c.text_tsv @@ format('%%L', q.l)::tsquery
                   ), 0) / %(word_total)s AS keyword
            FROM chunks c
            JOIN document_versions v ON v.id = c.document_version_id
            JOIN documents d ON d.id = c.document_id
            WHERE c.id IN (SELECT id FROM pool)
            ORDER BY similarity DESC
            """
        ).format(where=where)
        values = {
            **params,
            "embedding": embedding,
            "words": words,
            "word_w": word_weights,
            "word_total": sum(word_weights) or 1.0,
            "rare": rare,
            "limit": limit,
        }
        with self._conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(query, values).fetchall()
        return [
            ScoredChunk(
                chunk=ChunkRecord.model_validate(row),
                similarity=row["similarity"],
                keyword=min(row["keyword"], 1.0),
            )
            for row in rows
        ]

    # --- Forgetting and expiry ---------------------------------------------------------------

    def forget_user(self, user_id: str) -> tuple[int, int]:
        rows = self._conn.execute(
            _FORGET_DOCUMENTS + "WHERE user_id = %s AND status <> 'forgotten' RETURNING id",
            (user_id,),
        ).fetchall()
        # Versions and chunks of every document of the user, including any forgotten
        # before: erasing is idempotent, and nothing of the user's may be left.
        every = [
            r[0]
            for r in self._conn.execute(
                "SELECT id FROM documents WHERE user_id = %s", (user_id,)
            ).fetchall()
        ]
        self._conn.execute(_FORGET_VERSIONS, (every,))
        (chunks,) = one(self._conn.execute(_FORGET_CHUNKS, (every,)))
        return len(rows), chunks

    def unowned_in_session(self, session_id: str, agent_id: str | None) -> list[UUID]:
        """Every document of the session stored with no user id (and this agent's, if
        given), forgotten ones included: forgetting is idempotent."""
        rows = self._conn.execute(
            "SELECT id FROM documents WHERE "
            "session_id = %(session)s AND user_id IS NULL "
            "AND (%(agent)s::text IS NULL OR agent_id = %(agent)s)",
            {"session": session_id, "agent": agent_id},
        ).fetchall()
        return sorted(row[0] for row in rows)

    def documents_of_connector(self, connector_id: UUID) -> list[UUID]:
        rows = self._conn.execute(
            "SELECT id FROM documents WHERE connector_id = %s ORDER BY created_at, id",
            (connector_id,),
        ).fetchall()
        return [row[0] for row in rows]

    def forget_documents(self, document_ids: list[UUID]) -> tuple[int, int]:
        rows = self._conn.execute(
            _FORGET_DOCUMENTS + "WHERE id = ANY(%s) AND status <> 'forgotten' RETURNING id",
            (document_ids,),
        ).fetchall()
        self._conn.execute(_FORGET_VERSIONS, (document_ids,))
        (chunks,) = one(self._conn.execute(_FORGET_CHUNKS, (document_ids,)))
        return len(rows), chunks

    def expire_due(self) -> list[tuple[UUID, str | None, int]]:
        rows = self._conn.execute(
            _FORGET_DOCUMENTS
            + "WHERE expires_at <= now() AND status <> 'forgotten' RETURNING id, user_id"
        ).fetchall()
        expired = []
        for document_id, user_id in sorted(rows, key=lambda r: str(r[0])):
            self._conn.execute(_FORGET_VERSIONS, ([document_id],))
            (chunks,) = one(self._conn.execute(_FORGET_CHUNKS, ([document_id],)))
            expired.append((document_id, user_id, chunks))
        return expired
