"""The memories and provenance tables in Postgres: pgvector for exact per-scope
nearest neighbours, tsvector for keyword matching, row locks with FOR UPDATE. Moved
from memory/store.py with the SQL unchanged. No decisions are made here."""

from collections.abc import Collection, Iterator
from datetime import date, datetime, timedelta
from typing import Any
from uuid import UUID

import numpy as np
import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from memory_layer.connections import one
from memory_layer.memory.models import (
    LIFECYCLE_KINDS,
    ListOrder,
    MemoryFilter,
    MemoryRecord,
    QueryTerms,
    Relation,
    Scope,
    ScoredCandidate,
    Source,
    SourceDocument,
    window_open,
)
from memory_layer.memory.scoring import idf, query_phrases
from memory_layer.storage.base import MemoryRepo
from memory_layer.storage.postgres.where import compile_where

MEMORY_COLUMNS = sql.SQL(
    """id, user_id, agent_id, session_id, text, entities, confidence, status, version,
       previous_version_id, valid_from, valid_to, created_at, last_accessed_at, access_count,
       forgotten_at, kind, item_state, due_date, owed_by, closed_at, closed_note,
       metadata, expires_at, trust, sensitivity, source_changed_at"""
)


def filter_sql(which: MemoryFilter) -> tuple[sql.Composable, dict[str, Any]]:
    """WHERE clause and parameters for the memories a MemoryFilter allows."""
    clauses, params = owner_clauses(which.scope, which.user_prefix)
    if which.as_of is not None or which.valid_at is not None:
        # Belief windows, not a status history: a memory rejected, reverted or
        # quarantined later is left out, since it was never meant to be believed.
        excluded = ["forgotten", "rejected", "reverted", "quarantined"]
        if not which.include_unconfirmed:
            excluded.append("unconfirmed")
        clauses.append(sql.SQL("status <> ALL({})").format(sql.Literal(excluded)))
        for name, recorded in (("as_of", True), ("valid_at", False)):
            if getattr(which, name) is None:
                continue
            at = sql.Placeholder(name)
            window = sql.SQL(
                "valid_from <= {at} AND (valid_to IS NULL OR valid_to > {at}) "
                "AND (expires_at IS NULL OR expires_at > {at})"
            ).format(at=at)
            if recorded:
                window = sql.SQL("created_at <= {at} AND {w}").format(at=at, w=window)
            clauses.append(window)
    elif which.include_history:
        hidden = ["forgotten"] if which.include_quarantined else ["forgotten", "quarantined"]
        clauses.append(sql.SQL("status <> ALL({})").format(sql.Literal(hidden)))
    else:
        current = ["active", "conflicted"]
        if which.include_unconfirmed:
            current.append("unconfirmed")
        if which.include_quarantined:
            current.append("quarantined")
        clauses.append(
            sql.SQL(
                "status = ANY({}) AND valid_from <= now() "
                "AND (valid_to IS NULL OR valid_to > now()) "
                "AND (expires_at IS NULL OR expires_at > now())"
            ).format(sql.Literal(current))
        )
    if which.as_of is not None:
        params["as_of"] = which.as_of
    if which.valid_at is not None:
        params["valid_at"] = which.valid_at
    if which.kinds:
        clauses.append(sql.SQL("kind = ANY(%(kinds)s)"))
        params["kinds"] = which.kinds
    if which.metadata:
        clauses.append(sql.SQL("metadata @> %(metadata)s"))
        params["metadata"] = Jsonb(which.metadata)
    if which.conditions:
        condition, where_params = compile_where(which.conditions)
        clauses.append(condition)
        params.update(where_params)
    if which.open_items_only:
        clauses.append(sql.SQL("item_state = 'open'"))
    if which.trust:
        clauses.append(sql.SQL("trust = ANY(%(trust)s)"))
        params["trust"] = which.trust
    if which.reconcilable_only:
        clauses.append(sql.SQL("reconcile"))
    if which.sensitivity:
        clauses.append(sql.SQL("sensitivity && %(sensitivity)s::text[]"))
        params["sensitivity"] = list(which.sensitivity)
    if which.exclude_sensitivity:
        clauses.append(sql.SQL("NOT (sensitivity && %(exclude_sensitivity)s::text[])"))
        params["exclude_sensitivity"] = list(which.exclude_sensitivity)
    return sql.SQL(" AND ").join(clauses), params


def owner_clauses(
    scope: Scope, user_prefix: str | None
) -> tuple[list[sql.Composable], dict[str, Any]]:
    """WHERE clauses for a scope's columns and an agent key's user-id prefix. Shared by
    memories and turns, which have the same scope columns."""
    filters = scope.as_filters()
    clauses: list[sql.Composable] = [
        sql.SQL("{} = {}").format(sql.Identifier(column), sql.Placeholder(column))
        for column in filters
    ]
    params: dict[str, Any] = dict(filters)
    if user_prefix is not None:
        # LIKE with the prefix's own % and _ escaped can use memories_user_prefix_idx;
        # starts_with keeps the match exact whatever the escaping (DB-005).
        clauses.append(
            sql.SQL(
                "user_id LIKE %(user_prefix_like)s ESCAPE '\\' "
                "AND starts_with(user_id, %(user_prefix)s)"
            )
        )
        params["user_prefix"] = user_prefix
        params["user_prefix_like"] = prefix_pattern(user_prefix)
    return clauses, params


def tsquery_lexeme(word: str) -> str:
    """A lexeme quoted for tsquery syntax, so a ' or : in it can't change the query."""
    return "'" + word.replace("\\", "\\\\").replace("'", "''") + "'"


_LIST_ORDER = {
    "created_at": sql.SQL("created_at DESC"),
    # Soonest due first: an app's metadata due_at, or memory_layer's own due_date.
    "due_at": sql.SQL(
        "coalesce(metadata->>'due_at', due_date::text) ASC NULLS LAST, created_at DESC"
    ),
}


# Erases a memory's content and keeps its ids, times and version links.
# Also written out in expire_due, whose query must be one literal (bandit B608).
_TOMBSTONE = """
    UPDATE memories
    SET status = 'forgotten', text = NULL, entities = '{}', embedding = NULL,
        owed_by = NULL, closed_note = NULL, metadata = '{}',
        sensitivity = '{}', forgotten_at = now(), valid_to = coalesce(valid_to, now())
"""


_PREFETCH = """
SELECT id, kind, text, status, trust, item_state, due_date, owed_by, created_at, bucket
FROM (
    SELECT *,
           row_number() OVER (
               PARTITION BY bucket
               ORDER BY
                   -- commitments: soonest due first; everything else: newest first
                   CASE WHEN bucket = 'commitment' THEN due_date END ASC NULLS LAST,
                   created_at DESC
           ) AS rank
    FROM (
        SELECT *,
               CASE
                   WHEN status = 'unconfirmed' THEN 'to_confirm'
                   WHEN item_state = 'open' AND kind = 'commitment' THEN 'commitment'
                   WHEN item_state = 'open' THEN 'complaint'  -- complaints and issues
                   ELSE 'fact'
               END AS bucket
        FROM memories
        WHERE user_id = %(user_id)s
          AND status IN ('active', 'conflicted', 'unconfirmed')
          AND valid_from <= now()
          AND (valid_to IS NULL OR valid_to > now())  -- temporary facts until they end
          AND (expires_at IS NULL OR expires_at > now())
          AND (item_state IS NULL OR item_state = 'open')  -- closed items are history
          AND NOT (sensitivity && %(deny)s::text[])  -- categories the key may not read
          -- with a project: its memories and those in no project
          AND (%(project)s::text IS NULL OR NOT (metadata ? 'project')
               OR metadata->>'project' = %(project)s)
    ) current_memories
) ranked
WHERE rank <= CASE bucket
    WHEN 'commitment' THEN %(commitments)s
    WHEN 'complaint' THEN %(complaints)s
    WHEN 'to_confirm' THEN %(to_confirm)s
    ELSE %(facts)s
END
ORDER BY bucket, rank
"""

CURRENT_MEMORIES = """
    SELECT id, user_id, agent_id, session_id, entities
    FROM memories
    WHERE status IN ('active', 'conflicted')
      AND (valid_to IS NULL OR valid_to > now())
    ORDER BY created_at
"""

RECENT_USERS = """
    SELECT DISTINCT user_id FROM memories
    WHERE user_id IS NOT NULL AND created_at > now() - %s AND kind <> 'observation'
"""


def same_user(column: sql.Composable, who: str | None) -> tuple[sql.Composable, tuple]:
    """A user's rows, or (who None) the rows that belong to no user."""
    if who is None:
        return sql.SQL("{} IS NULL").format(column), ()
    return sql.SQL("{} = %s").format(column), (who,)


def prefix_pattern(prefix: str) -> str:
    """A LIKE pattern matching ids that start with prefix: its own \\, % and _ escaped."""
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"


class PostgresMemoryRepo(MemoryRepo):
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def nearest(
        self,
        embedding: np.ndarray,
        which: MemoryFilter,
        limit: int,
    ) -> list[tuple[MemoryRecord, float]]:
        """Memories passing the filter, closest to the embedding first, with similarity.

        Exact, not approximate: the filter picks the scope's rows first (MATERIALIZED stops
        the planner from merging the two steps), then they're ranked by true distance. An
        approximate (HNSW) scan over all users' vectors, filtered afterwards, can silently
        miss a user's memories, which means missed duplicates and contradictions. One
        scope's memories are few enough to rank exactly (see the README for timings).
        """
        where, params = filter_sql(which)
        query = sql.SQL(
            """
            WITH in_scope AS MATERIALIZED (
                SELECT {columns}, embedding FROM memories
                WHERE embedding IS NOT NULL AND {where}
            )
            SELECT {columns}, 1 - (embedding <=> %(embedding)s) AS similarity
            FROM in_scope
            ORDER BY embedding <=> %(embedding)s
            LIMIT %(limit)s
            """
        ).format(columns=MEMORY_COLUMNS, where=where)
        with self._conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(query, {**params, "embedding": embedding, "limit": limit}).fetchall()
        return [(MemoryRecord.model_validate(row), row["similarity"]) for row in rows]

    def query_terms(self, query: str, which: MemoryFilter, rare_limit: int = 100) -> QueryTerms:
        """The query's words (stemmed, stop words dropped) and the entities it names that
        memories in the scope also name, with idf weights over that scope. Terms no memory
        contains are left out: they can't match, so they'd only shrink every score. Counts
        come from the GIN indexes, so this doesn't read every memory in the scope."""
        where, params = filter_sql(which)
        sql_query = sql.SQL(
            """
            WITH words AS (
                SELECT DISTINCT unnest(tsvector_to_array(to_tsvector('english', %(q)s))) AS t
            )
            SELECT 'n', '', count(*) FROM memories WHERE embedding IS NOT NULL AND {where}
            UNION ALL
            SELECT 'word', w.t, (
                SELECT count(*) FROM memories
                WHERE embedding IS NOT NULL AND {where} AND text_tsv @@ format('%%L', w.t)::tsquery
            ) FROM words w
            UNION ALL
            SELECT 'entity', e, count(*)
            FROM memories, unnest(entities_lower) AS e
            WHERE embedding IS NOT NULL AND {where}
              AND entities_lower && %(phrases)s::text[] AND e = ANY(%(phrases)s::text[])
            GROUP BY e
            """
        ).format(where=where)
        rows = self._conn.execute(
            sql_query, {**params, "q": query, "phrases": query_phrases(query)}
        ).fetchall()
        n = next(count for kind, _, count in rows if kind == "n")
        words = {term: df for kind, term, df in rows if kind == "word" and df}
        entities = {term: df for kind, term, df in rows if kind == "entity" and df}
        return QueryTerms(
            words={term: idf(n, df) for term, df in words.items()},
            entities={term: idf(n, df) for term, df in entities.items()},
            rare_words=[term for term, df in words.items() if df <= rare_limit],
            rare_entities=[term for term, df in entities.items() if df <= rare_limit],
        )

    def hybrid_candidates(
        self,
        embedding: np.ndarray,
        terms: QueryTerms,
        which: MemoryFilter,
        limit: int,
    ) -> list[ScoredCandidate]:
        """The `limit` memories closest by embedding (exact, for the reasons nearest()
        gives), plus every memory containing one of the query's rare words or entities,
        each with all three signals. Common words still count towards keyword; they just
        don't pull in candidates, which would mean scoring most of the scope."""
        where, params = filter_sql(which)
        words, word_weights = list(terms.words), list(terms.words.values())
        entities, entity_weights = list(terms.entities), list(terms.entities.values())
        rare_query = " | ".join(tsquery_lexeme(word) for word in terms.rare_words) or None
        query = sql.SQL(
            """
            WITH closest AS MATERIALIZED (
                SELECT id, embedding FROM memories
                WHERE embedding IS NOT NULL AND {where}
            ), pool AS (
                (SELECT id FROM closest ORDER BY embedding <=> %(embedding)s LIMIT %(limit)s)
                UNION
                SELECT id FROM memories
                WHERE embedding IS NOT NULL AND {where} AND (
                    (%(rare)s::tsquery IS NOT NULL AND text_tsv @@ %(rare)s::tsquery)
                    OR entities_lower && %(rare_ents)s::text[]
                )
            )
            SELECT {columns},
                1 - (embedding <=> %(embedding)s) AS similarity,
                coalesce((
                    SELECT sum(q.w) FROM unnest(%(words)s::text[], %(word_w)s::float8[]) q(l, w)
                    WHERE text_tsv @@ format('%%L', q.l)::tsquery
                ), 0) / %(word_total)s AS keyword,
                coalesce((
                    SELECT sum(q.w) FROM unnest(%(ents)s::text[], %(ent_w)s::float8[]) q(e, w)
                    WHERE q.e = ANY(entities_lower)
                ), 0) / %(ent_total)s AS entity
            FROM memories WHERE id IN (SELECT id FROM pool)
            ORDER BY similarity DESC
            """
        ).format(columns=MEMORY_COLUMNS, where=where)
        values = {
            **params,
            "embedding": embedding,
            "words": words,
            "word_w": word_weights,
            "word_total": sum(word_weights) or 1.0,
            "ents": entities,
            "ent_w": entity_weights,
            "ent_total": sum(entity_weights) or 1.0,
            "rare": rare_query,
            "rare_ents": terms.rare_entities,
            "limit": limit,
        }
        with self._conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(query, values).fetchall()
        return [
            ScoredCandidate(
                memory=MemoryRecord.model_validate(row),
                similarity=row["similarity"],
                keyword=min(row["keyword"], 1.0),
                entity=min(row["entity"], 1.0),
            )
            for row in rows
        ]

    def listing(self, which: MemoryFilter, limit: int, order_by: ListOrder) -> list[MemoryRecord]:
        where, params = filter_sql(which)
        query = sql.SQL(
            "SELECT {columns} FROM memories WHERE {where} ORDER BY {order} LIMIT %(limit)s"
        )
        query = query.format(columns=MEMORY_COLUMNS, where=where, order=_LIST_ORDER[order_by])
        with self._conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(query, {**params, "limit": limit}).fetchall()
        return [MemoryRecord.model_validate(row) for row in rows]

    def get_memory(self, memory_id: UUID) -> MemoryRecord | None:
        query = sql.SQL("SELECT {columns} FROM memories WHERE id = %s").format(
            columns=MEMORY_COLUMNS
        )
        with self._conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(query, (memory_id,)).fetchone()
        return MemoryRecord.model_validate(row) if row else None

    def version_chain(self, memory_id: UUID) -> list[MemoryRecord]:
        query = sql.SQL(
            """
            WITH RECURSIVE
                back (id, previous_version_id) AS (
                    SELECT id, previous_version_id FROM memories WHERE id = %(id)s
                    UNION
                    SELECT m.id, m.previous_version_id
                    FROM memories m JOIN back b ON m.id = b.previous_version_id
                ),
                forward (id) AS (
                    SELECT %(id)s::uuid
                    UNION
                    SELECT m.id FROM memories m JOIN forward f ON m.previous_version_id = f.id
                )
            SELECT {columns} FROM memories
            WHERE id IN (SELECT id FROM back UNION SELECT id FROM forward)
            ORDER BY version, created_at
            """
        ).format(columns=MEMORY_COLUMNS)
        with self._conn.cursor(row_factory=dict_row) as cur:
            return [
                MemoryRecord.model_validate(row) for row in cur.execute(query, {"id": memory_id})
            ]

    def next_versions(self, memory_id: UUID) -> list[MemoryRecord]:
        query = sql.SQL(
            "SELECT {columns} FROM memories WHERE previous_version_id = %s ORDER BY created_at"
        ).format(columns=MEMORY_COLUMNS)
        with self._conn.cursor(row_factory=dict_row) as cur:
            return [MemoryRecord.model_validate(row) for row in cur.execute(query, (memory_id,))]

    def touch(self, memory_ids: list[UUID]) -> None:
        # Rows are locked in id order first. Concurrent searches often return the same
        # memories; updating them in whatever order each scan met them let two searches
        # each hold a row the other wanted, and Postgres ended one with a deadlock (500).
        self._conn.execute(
            """
            UPDATE memories
            SET access_count = access_count + 1, last_accessed_at = now()
            FROM (
                SELECT id FROM memories WHERE id = ANY(%s) ORDER BY id FOR UPDATE
            ) AS locked
            WHERE memories.id = locked.id
            """,
            (memory_ids,),
        )

    def sources_for(self, memory_id: UUID) -> list[Source]:
        with self._conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                """
                SELECT p.source_message_id, p.extra, p.source_excerpt, p.extractor_model,
                       p.prompt_version, p.relation, p.relation_reason, p.created_at,
                       c.id AS chunk_id, c.document_id, c.document_version_id AS version_id,
                       v.version, d.title, c.char_start, c.char_end
                FROM provenance p
                LEFT JOIN chunks c ON c.id = p.chunk_id
                LEFT JOIN document_versions v ON v.id = c.document_version_id
                LEFT JOIN documents d ON d.id = c.document_id
                WHERE p.memory_id = %s ORDER BY p.id
                """,
                (memory_id,),
            ).fetchall()
        sources = []
        for row in rows:
            fields = ("document_id", "version_id", "version", "title", "chunk_id")
            located = {key: row.pop(key) for key in (*fields, "char_start", "char_end")}
            document = SourceDocument(**located) if located["chunk_id"] is not None else None
            sources.append(Source(**row, document=document))
        return sources

    def insert_memory(
        self,
        *,
        scope: Scope,
        text: str,
        entities: list[str],
        embedding: np.ndarray,
        confidence: float,
        status: str = "active",
        version: int = 1,
        previous_version_id: UUID | None = None,
        kind: str = "fact",
        owed_by: str | None = None,
        due_date: date | None = None,
        metadata: dict | None = None,
        expires_at: datetime | None = None,
        trust: str = "user",
        valid_to: datetime | None = None,
        reconcile: bool = True,
        sensitivity: Collection[str] = (),
        valid_from: datetime | None = None,
    ) -> UUID:
        item_state = "open" if kind in LIFECYCLE_KINDS else None
        inserted = self._conn.execute(
            """
            INSERT INTO memories (user_id, agent_id, session_id, text, entities, embedding,
                                  confidence, status, version, previous_version_id,
                                  kind, item_state, owed_by, due_date,
                                  metadata, expires_at, trust, reconcile, sensitivity, valid_to,
                                  valid_until, valid_from)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    -- A temporary fact whose end had already passed when it was said lapses
                    -- at once (for a live fact, now).
                    CASE WHEN %s::timestamptz IS NULL THEN NULL
                         ELSE greatest(%s::timestamptz, coalesce(%s::timestamptz, now())) END,
                    -- Its own end, kept when closing the memory moves valid_to earlier.
                    CASE WHEN %s::timestamptz IS NULL THEN NULL
                         ELSE greatest(%s::timestamptz, coalesce(%s::timestamptz, now())) END,
                    coalesce(%s::timestamptz, now()))
            RETURNING id
            """,
            (
                scope.user_id,
                scope.agent_id,
                scope.session_id,
                text,
                entities,
                embedding,
                confidence,
                status,
                version,
                previous_version_id,
                kind,
                item_state,
                owed_by if kind == "commitment" else None,
                due_date if kind == "commitment" else None,
                Jsonb(metadata or {}),
                expires_at,
                trust,
                reconcile,
                sorted(set(sensitivity)),
                *[valid_to, valid_to, valid_from] * 2,  # the two CASE expressions above
                valid_from,
            ),
        )
        return one(inserted)[0]

    def close_item(self, memory_id: UUID, note: str | None) -> bool:
        row = self._conn.execute(
            """
            UPDATE memories
            SET item_state = 'closed', closed_at = now(), closed_note = %s
            WHERE id = %s AND item_state = 'open' AND status IN ('active', 'conflicted')
            RETURNING id
            """,
            (note, memory_id),
        ).fetchone()
        return row is not None

    def close_memory(self, memory_id: UUID, status: str, at: datetime | None = None) -> None:
        self._conn.execute(
            "UPDATE memories SET status = %s, "
            "valid_to = greatest(valid_from, least(valid_to, coalesce(%s::timestamptz, now()))) "
            "WHERE id = %s",
            (status, at, memory_id),
        )

    def extend_valid_from(self, memory_id: UUID, said_at: datetime) -> None:
        self._conn.execute(
            "UPDATE memories SET valid_from = least(valid_from, %s) "
            "WHERE id = %s AND previous_version_id IS NULL",
            (said_at, memory_id),
        )

    def lock_memories(self, memory_ids: list[UUID]) -> None:
        self._conn.execute(
            "SELECT 1 FROM memories WHERE id = ANY(%s) ORDER BY id FOR UPDATE", (memory_ids,)
        )

    def lock_if_unchanged(self, memory_id: UUID, status: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM memories WHERE id = %s AND status = %s "
            "AND (valid_to IS NULL OR valid_to > now()) FOR UPDATE",
            (memory_id, status),
        ).fetchone()
        return row is not None

    def has_source(self, memory_id: UUID, source_message_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM provenance WHERE memory_id = %s AND source_message_id = %s LIMIT 1",
            (memory_id, source_message_id),
        ).fetchone()
        return row is not None

    def reinforce(self, memory_id: UUID, confidence: float) -> None:
        self._conn.execute(
            """
            UPDATE memories
            SET confidence = %s, access_count = access_count + 1, last_accessed_at = now()
            WHERE id = %s
            """,
            (confidence, memory_id),
        )

    def insert_provenance(
        self,
        *,
        memory_id: UUID,
        source_message_id: str,
        source_excerpt: str | None,
        extractor_model: str,
        prompt_version: str,
        relation: str,
        relation_reason: str | None,
        extra: dict | None = None,
        trust: str | None = None,
        chunk_id: UUID | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO provenance (memory_id, source_message_id, extra,
                                    source_excerpt, extractor_model, prompt_version, relation,
                                    relation_reason, trust, chunk_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                memory_id,
                source_message_id,
                Jsonb(extra or {}),
                source_excerpt,
                extractor_model,
                prompt_version,
                relation,
                relation_reason,
                trust,
                chunk_id,
            ),
        )

    def created_by(self, memory_ids: list[UUID]) -> dict[UUID, Relation | None]:
        rows = self._conn.execute(
            """
            SELECT DISTINCT ON (memory_id) memory_id, relation
            FROM provenance
            WHERE memory_id = ANY(%s) AND relation IS DISTINCT FROM 'CONFIRMS'
            ORDER BY memory_id, id
            """,
            (memory_ids,),
        ).fetchall()
        return {
            memory_id: Relation(relation) if relation in Relation.__members__ else None
            for memory_id, relation in rows
        }

    def forget_user_memories(self, user_id: str) -> list[UUID]:
        rows = self._conn.execute(
            _TOMBSTONE + "WHERE user_id = %s AND status <> 'forgotten' RETURNING id", (user_id,)
        ).fetchall()
        return sorted(row[0] for row in rows)

    def forget_memories(self, memory_ids: list[UUID]) -> list[UUID]:
        rows = self._conn.execute(
            _TOMBSTONE + "WHERE id = ANY(%s) AND status <> 'forgotten' RETURNING id",
            (memory_ids,),
        ).fetchall()
        return sorted(row[0] for row in rows)

    def purge_chunk_excerpts(self, document_ids: list[UUID]) -> int:
        return self._conn.execute(
            """
            UPDATE provenance SET source_excerpt = NULL, relation_reason = NULL, extra = '{}'
            WHERE chunk_id IN (SELECT id FROM chunks WHERE document_id = ANY(%s))
              AND (source_excerpt IS NOT NULL OR relation_reason IS NOT NULL OR extra <> '{}')
            """,
            (document_ids,),
        ).rowcount

    def unowned_in_session(self, session_id: str, agent_id: str | None) -> list[UUID]:
        """The session's memories stored with no user id (and this agent's, if given),
        not yet forgotten."""
        rows = self._conn.execute(
            """
            SELECT id FROM memories
            WHERE session_id = %(session)s AND user_id IS NULL
                  AND (%(agent)s::text IS NULL OR agent_id = %(agent)s) AND status <> 'forgotten'
            """,
            {"session": session_id, "agent": agent_id},
        ).fetchall()
        return sorted(row[0] for row in rows)

    def derived_from(self, memory_ids: list[UUID]) -> list[UUID]:
        """Observations (reflection) that cite any of these memories, not yet forgotten."""
        rows = self._conn.execute(
            """
            SELECT DISTINCT p.memory_id FROM provenance p JOIN memories m ON m.id = p.memory_id
            WHERE p.source_message_id = ANY(%s) AND m.status <> 'forgotten'
            """,
            ([f"memory:{i}" for i in memory_ids],),
        ).fetchall()
        return sorted(row[0] for row in rows)

    def source_messages(self, memory_ids: list[UUID]) -> list[str]:
        """The ids of the messages (turns) these memories were learned from: not
        document chunks or other memories."""
        rows = self._conn.execute(
            """
            SELECT DISTINCT source_message_id FROM provenance
            WHERE memory_id = ANY(%s)
              AND source_message_id NOT LIKE 'chunk:%%'
              AND source_message_id NOT LIKE 'memory:%%'
            """,
            (memory_ids,),
        ).fetchall()
        return sorted(row[0] for row in rows)

    def purge_provenance(self, memory_ids: list[UUID]) -> None:
        self._conn.execute(
            """
            UPDATE provenance SET source_excerpt = NULL, relation_reason = NULL, extra = '{}'
            WHERE memory_id = ANY(%s)
            """,
            (memory_ids,),
        )

    def mark_confirmed(self, memory_id: UUID, *, was: str = "unconfirmed") -> bool:
        row = self._conn.execute(
            "UPDATE memories SET status = 'active' WHERE id = %s AND status = %s RETURNING id",
            (memory_id, was),
        ).fetchone()
        return row is not None

    def embedding_of(self, memory_id: UUID) -> np.ndarray | None:
        row = self._conn.execute(
            "SELECT embedding FROM memories WHERE id = %s", (memory_id,)
        ).fetchone()
        return row[0] if row else None

    def become_version_of(
        self,
        memory_id: UUID,
        previous: UUID,
        version: int,
        relation: str,
        reason: str,
    ) -> None:
        self._conn.execute(
            "UPDATE memories SET previous_version_id = %s, version = %s WHERE id = %s",
            (previous, version, memory_id),
        )
        self._conn.execute(
            """
            UPDATE provenance SET relation = %s, relation_reason = %s
            WHERE id = (SELECT min(id) FROM provenance
                        WHERE memory_id = %s AND relation IS DISTINCT FROM 'CONFIRMS')
            """,
            (relation, reason, memory_id),
        )

    def conflict_partner(self, memory: MemoryRecord) -> UUID | None:
        if memory.status != "conflicted":
            return None
        if window_open(memory):  # the newer side: its partner is what it contradicted
            query = "SELECT id FROM memories WHERE id = %s AND status = 'conflicted'"
            params = (memory.previous_version_id,)
        else:  # the older side: its partner is the current version that contradicted it
            query = (
                "SELECT id FROM memories WHERE previous_version_id = %s "
                "AND status = 'conflicted' AND (valid_to IS NULL OR valid_to > now())"
            )
            params = (memory.id,)
        row = self._conn.execute(query, params).fetchone()
        return row[0] if row else None

    def reopen_memory(self, memory_id: UUID) -> None:
        self._conn.execute(
            "UPDATE memories SET status = 'active', valid_to = valid_until WHERE id = %s",
            (memory_id,),
        )

    def mark_rejected(self, memory_id: UUID) -> bool:
        row = self._conn.execute(
            "UPDATE memories SET status = 'rejected', valid_to = now() "
            "WHERE id = %s AND status IN ('unconfirmed', 'quarantined') RETURNING id",
            (memory_id,),
        ).fetchone()
        return row is not None

    def lock_if_current(self, memory_id: UUID) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM memories WHERE id = %s AND status IN ('active', 'conflicted') "
            "AND (valid_to IS NULL OR valid_to > now()) FOR UPDATE",
            (memory_id,),
        ).fetchone()
        return row is not None

    def patch_memory(
        self,
        memory_id: UUID,
        *,
        metadata: dict[str, Any] | None,
        set_expiry: bool,
        expires_at: datetime | None,
    ) -> bool:
        removed = [key for key, value in (metadata or {}).items() if value is None]
        added = {key: value for key, value in (metadata or {}).items() if value is not None}
        row = self._conn.execute(
            """
            UPDATE memories
            SET metadata = (metadata || %(added)s) - %(removed)s::text[],
                expires_at = CASE WHEN %(set_expiry)s THEN %(expires_at)s ELSE expires_at END
            WHERE id = %(id)s AND status <> 'forgotten'
            RETURNING id
            """,
            {
                "added": Jsonb(added),
                "removed": removed,
                "set_expiry": set_expiry,
                "expires_at": expires_at,
                "id": memory_id,
            },
        ).fetchone()
        return row is not None

    def expire_due(
        self, *, idle_days: int | None = None, session_days: int | None = None
    ) -> list[tuple[UUID, str | None, str]]:
        # Why each row goes, worked out before the tombstone clears what it depends on.
        rows = self._conn.execute(
            """
            WITH due AS (
                SELECT id,
                       CASE
                           WHEN expires_at <= now() THEN 'expired'
                           WHEN %(session)s::int IS NOT NULL AND session_id IS NOT NULL
                                AND created_at < now() - make_interval(days => %(session)s::int)
                               THEN 'session memory older than ' || %(session)s::int || ' days'
                           ELSE 'not returned by a search in ' || %(idle)s::int || ' days'
                       END AS why
                FROM memories
                WHERE status <> 'forgotten'
                  AND (expires_at <= now()
                       OR (%(session)s::int IS NOT NULL AND session_id IS NOT NULL
                           AND created_at < now() - make_interval(days => %(session)s::int))
                       OR (%(idle)s::int IS NOT NULL
                           AND coalesce(last_accessed_at, created_at)
                               < now() - make_interval(days => %(idle)s::int)))
                FOR UPDATE
            )
            UPDATE memories
            SET status = 'forgotten', text = NULL, entities = '{}', embedding = NULL,
                owed_by = NULL, closed_note = NULL, metadata = '{}',
                sensitivity = '{}', forgotten_at = now(), valid_to = coalesce(valid_to, now())
            FROM due WHERE memories.id = due.id
            RETURNING memories.id, memories.user_id, due.why
            """,
            {"idle": idle_days, "session": session_days},
        ).fetchall()
        return sorted(rows, key=lambda row: str(row[0]))

    def sensitivity_of(self, memory_ids: Collection[UUID]) -> set[str]:
        row = self._conn.execute(
            "SELECT coalesce(array_agg(DISTINCT label), '{}') FROM memories, unnest(sensitivity) "
            "AS label WHERE id = ANY(%s)",
            (list(memory_ids),),
        ).fetchone()
        return set(row[0]) if row else set()

    # --- Revert: what a set of sources taught, and undoing it --------------------------

    def matching_sources(
        self,
        user_id: str,
        *,
        message_ids: list[str] | None,
        session_id: str | None,
        since: datetime | None,
        until: datetime | None,
        trust: list[str] | None,
        document_ids: list[UUID] | None = None,
    ) -> list[tuple[int, UUID, str]]:
        clauses: list[sql.Composable] = [
            sql.SQL("m.user_id = %(user_id)s"),
            sql.SQL("p.reverted_at IS NULL"),
            sql.SQL("p.relation IS DISTINCT FROM 'CONFIRMS'"),
        ]
        params: dict = {"user_id": user_id}
        if message_ids is not None:
            clauses.append(sql.SQL("p.source_message_id = ANY(%(ids)s)"))
            params["ids"] = message_ids
        if session_id is not None:
            clauses.append(sql.SQL("m.session_id = %(session_id)s"))
            params["session_id"] = session_id
        if since is not None:
            clauses.append(sql.SQL("p.created_at >= %(since)s"))
            params["since"] = since
        if until is not None:
            clauses.append(sql.SQL("p.created_at < %(until)s"))
            params["until"] = until
        if trust is not None:
            clauses.append(sql.SQL("coalesce(p.trust, m.trust) = ANY(%(trust)s)"))
            params["trust"] = trust
        if document_ids is not None:
            clauses.append(
                sql.SQL(
                    "p.chunk_id IN (SELECT id FROM chunks WHERE document_id = ANY(%(documents)s))"
                )
            )
            params["documents"] = document_ids
        return self._conn.execute(
            sql.SQL(
                """
            SELECT p.id, p.memory_id, p.source_message_id
            FROM provenance p JOIN memories m ON m.id = p.memory_id
            WHERE {where}
            """
            ).format(where=sql.SQL(" AND ").join(clauses)),
            params,
        ).fetchall()

    def sources_citing(self, user_id: str, memory_ids: list[UUID]) -> list[tuple[int, UUID, str]]:
        rows = self._conn.execute(
            """
            SELECT p.id, p.memory_id, p.source_message_id
            FROM provenance p JOIN memories m ON m.id = p.memory_id
            WHERE m.user_id = %s AND p.reverted_at IS NULL AND p.source_message_id = ANY(%s)
            """,
            (user_id, [f"memory:{memory_id}" for memory_id in memory_ids]),
        ).fetchall()
        return [tuple(row) for row in rows]

    def live_sources(self, memory_ids: list[UUID]) -> dict[UUID, set[int]]:
        rows = self._conn.execute(
            """
            SELECT memory_id, array_agg(id) FROM provenance
            WHERE memory_id = ANY(%s) AND reverted_at IS NULL
              AND relation IS DISTINCT FROM 'CONFIRMS'
            GROUP BY memory_id
            """,
            (memory_ids,),
        ).fetchall()
        return {memory_id: set(ids) for memory_id, ids in rows}

    def lock_statuses(self, memory_ids: list[UUID]) -> dict[UUID, str]:
        return dict(
            self._conn.execute(
                "SELECT id, status FROM memories WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
                (memory_ids,),
            ).fetchall()
        )

    def mark_sources_reverted(self, provenance_ids: list[int]) -> None:
        self._conn.execute(
            "UPDATE provenance SET reverted_at = now() WHERE id = ANY(%s)", (provenance_ids,)
        )

    def mark_reverted(self, memory_ids: list[UUID]) -> None:
        self._conn.execute(
            "UPDATE memories SET status = 'reverted', valid_to = least(valid_to, now()) "
            "WHERE id = ANY(%s)",
            (memory_ids,),
        )

    def previous_version(self, memory_id: UUID) -> UUID | None:
        row = self._conn.execute(
            "SELECT previous_version_id FROM memories WHERE id = %s", (memory_id,)
        ).fetchone()
        return row[0] if row else None

    def restore_version(self, memory_id: UUID, replaced_by: UUID) -> bool:
        row = self._conn.execute(
            """
            UPDATE memories AS old SET status = 'active', valid_to = old.valid_until
            WHERE old.id = %(old)s
              AND old.status IN ('superseded', 'conflicted')
              -- Nothing else still current has replaced it meanwhile.
              AND NOT EXISTS (
                  SELECT 1 FROM memories other
                  WHERE other.previous_version_id = old.id AND other.id <> %(replacer)s
                    AND other.status IN ('active', 'conflicted', 'unconfirmed')
              )
            RETURNING old.id
            """,
            {"old": memory_id, "replacer": replaced_by},
        ).fetchone()
        return row is not None

    def settle_disputes_with(self, reverted: list[UUID]) -> list[tuple[UUID, UUID]]:
        rows = self._conn.execute(
            """
            UPDATE memories SET status = 'active'
            WHERE previous_version_id = ANY(%(reverted)s) AND NOT (id = ANY(%(reverted)s))
              AND status = 'conflicted' AND (valid_to IS NULL OR valid_to > now())
            RETURNING id, previous_version_id
            """,
            {"reverted": reverted},
        ).fetchall()
        return [(memory_id, disputed) for memory_id, disputed in rows]

    # --- Listings beyond search: users, prefetch, profiles, jobs ------------------------

    def list_users(
        self,
        *,
        user_prefix: str | None,
        contains: str | None,
        limit: int,
        current: Collection[str],
        pending: Collection[str],
        before: tuple[datetime, str] | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[sql.Composable] = [sql.SQL("user_id IS NOT NULL")]
        params: dict[str, Any] = {
            "current": list(current),
            "pending": list(pending),
            "limit": limit,
            "before_at": before[0] if before else None,
            "before_user": before[1] if before else None,
        }
        if user_prefix is not None:
            # LIKE (escaped) for the index, starts_with for exactness (DB-005).
            clauses.append(
                sql.SQL(
                    "user_id LIKE %(user_prefix_like)s ESCAPE '\\' "
                    "AND starts_with(user_id, %(user_prefix)s)"
                )
            )
            params["user_prefix_like"] = prefix_pattern(user_prefix)
            params["user_prefix"] = user_prefix
        if contains:
            clauses.append(sql.SQL("strpos(lower(user_id), lower(%(contains)s)) > 0"))
            params["contains"] = contains
        query = sql.SQL(
            """
            SELECT user_id,
                   count(*) FILTER (WHERE status = ANY(%(current)s)) AS memories,
                   count(*) FILTER (WHERE status = ANY(%(pending)s)) AS pending,
                   max(created_at) AS last_activity
            FROM memories
            WHERE {where}
            GROUP BY user_id
            HAVING count(*) FILTER (WHERE status = ANY(%(current)s)) > 0
               AND (%(before_at)s::timestamptz IS NULL
                    OR max(created_at) < %(before_at)s
                    OR (max(created_at) = %(before_at)s AND user_id > %(before_user)s::text))
            ORDER BY max(created_at) DESC, user_id
            LIMIT %(limit)s
            """
        ).format(where=sql.SQL(" AND ").join(clauses))
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(query, params).fetchall()

    def prefetch_rows(
        self,
        user_id: str,
        *,
        limits: dict[str, int],
        deny: Collection[str],
        project: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                _PREFETCH,
                {
                    "user_id": user_id,
                    "commitments": limits["commitment"],
                    "complaints": limits["complaint"],
                    "to_confirm": limits["to_confirm"],
                    "facts": limits["fact"],
                    "deny": sorted(deny),
                    "project": project,
                },
            ).fetchall()

    def current_among(self, memory_ids: Collection[UUID]) -> set[UUID]:
        return {
            memory_id
            for (memory_id,) in self._conn.execute(
                """
                SELECT id FROM memories WHERE id = ANY(%s) AND status IN ('active', 'conflicted')
                  AND (valid_to IS NULL OR valid_to > now())
                  AND (expires_at IS NULL OR expires_at > now())
                """,
                (list(memory_ids),),
            )
        }

    def current_for_graph(self) -> Iterator[tuple[UUID, Scope, list[str]]]:
        for memory_id, user_id, agent_id, session_id, entities in self._conn.execute(
            CURRENT_MEMORIES
        ):
            yield (
                memory_id,
                Scope(user_id=user_id, agent_id=agent_id, session_id=session_id),
                entities,
            )

    def recently_active_users(self, within: timedelta) -> list[str]:
        return [row[0] for row in self._conn.execute(RECENT_USERS, (within,))]

    # --- Rescreening stored data (python -m memory_layer.screen --rescan) ----------------

    def users_to_rescan(self) -> list[str | None]:
        rows = self._conn.execute(
            """
            SELECT DISTINCT user_id FROM memories WHERE status <> 'forgotten'
            UNION SELECT DISTINCT user_id FROM turns WHERE forgotten_at IS NULL
            """
        ).fetchall()
        return [r[0] for r in rows]

    def rescan_rows(self, who: str | None) -> list[dict[str, Any]]:
        where, args = same_user(sql.Identifier("user_id"), who)
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                sql.SQL(
                    "SELECT id, text, entities, metadata, sensitivity FROM memories "
                    "WHERE status <> 'forgotten' AND {}"
                ).format(where),
                args,
            ).fetchall()

    def excerpts_for_rescan(self, who: str | None) -> list[dict[str, Any]]:
        owner, args = same_user(sql.Identifier("m", "user_id"), who)
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                sql.SQL(
                    "SELECT p.id, p.source_excerpt, p.extra FROM provenance p "
                    "JOIN memories m ON m.id = p.memory_id WHERE m.status <> 'forgotten' AND {}"
                ).format(owner),
                args,
            ).fetchall()

    def rewrite_screened(
        self,
        memory_id: UUID,
        *,
        text: str,
        entities: list[str],
        metadata: dict[str, Any],
        sensitivity: list[str],
        embedding: np.ndarray | None,
    ) -> None:
        self._conn.execute(
            """
            UPDATE memories SET text = %s, entities = %s,
                metadata = %s, sensitivity = %s, embedding = coalesce(%s, embedding)
            WHERE id = %s
            """,
            (text, entities, Jsonb(metadata), sensitivity, embedding, memory_id),
        )

    def rewrite_excerpt(self, provenance_id: int, *, excerpt: Any, extra: dict[str, Any]) -> None:
        self._conn.execute(
            "UPDATE provenance SET source_excerpt = %s, extra = %s WHERE id = %s",
            (excerpt, Jsonb(extra), provenance_id),
        )
