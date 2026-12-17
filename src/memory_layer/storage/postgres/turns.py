"""The turns table in Postgres: the messages memories were extracted from. Moved
from memory/store.py with the SQL unchanged."""

from collections.abc import Collection, Mapping
from typing import Any
from uuid import UUID

import numpy as np
import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from memory_layer.connections import one
from memory_layer.memory.models import MemoryFilter, Scope, TurnRecord
from memory_layer.memory.policy import trust_of
from memory_layer.memory.scoring import idf
from memory_layer.storage.base import TurnRepo
from memory_layer.storage.postgres.memories import owner_clauses, same_user, tsquery_lexeme

TURN_COLUMNS = sql.SQL(
    "id, user_id, agent_id, session_id, message_id, role, content, said_at, created_at, "
    "source, sensitivity"
)


class PostgresTurnRepo(TurnRepo):
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def insert_turns(
        self,
        scope: Scope,
        messages: list,
        embeddings: np.ndarray,
        labels: Mapping[str, Collection[str]] | None = None,
    ) -> None:
        """Keep the messages an add was given. messages: memory_layer Message objects, already
        screened; labels: each message id's sensitive-data categories.

        A message already kept in the same scope, with the same id and text, is skipped:
        a client retrying an add mustn't make the same words show up twice in search.
        Ids alone aren't enough, since some clients reuse "m1" for every conversation."""
        # Spelled "= value" or "IS NULL" per column (not IS NOT DISTINCT FROM) and limited
        # to unforgotten turns, so the check can use the turns indexes instead of reading
        # every turn of every user. Forgotten turns have no content, so they never matched.
        same_scope = sql.SQL(" AND ").join(
            sql.SQL("{} = {}").format(sql.Identifier(column), sql.Placeholder(column))
            if getattr(scope, column) is not None
            else sql.SQL("{} IS NULL").format(sql.Identifier(column))
            for column in ("user_id", "agent_id", "session_id")
        )
        query = sql.SQL(
            """
            INSERT INTO turns (user_id, agent_id, session_id, message_id, role, content,
                               said_at, embedding, source, sensitivity)
            SELECT %(user_id)s, %(agent_id)s, %(session_id)s, %(message_id)s, %(role)s,
                   %(content)s, %(said_at)s, %(embedding)s, %(source)s,
                   %(sensitivity)s
            WHERE NOT EXISTS (
                SELECT 1 FROM turns
                WHERE {same_scope}
                  AND forgotten_at IS NULL
                  AND message_id = %(message_id)s
                  AND content = %(content)s
            )
            -- Two adds of the same message at once both pass the check above; the
            -- unique index (migration 0042) stops the second (BE-010).
            ON CONFLICT DO NOTHING
            """
        ).format(same_scope=same_scope)
        with self._conn.cursor() as cur:
            cur.executemany(
                query,
                [
                    {
                        "user_id": scope.user_id,
                        "agent_id": scope.agent_id,
                        "session_id": scope.session_id,
                        "message_id": m.id,
                        "role": m.role,
                        "content": m.content,
                        "said_at": m.timestamp,
                        "embedding": vector,
                        "source": trust_of(m.role, m.source),
                        "sensitivity": sorted((labels or {}).get(m.id, ())),
                    }
                    for m, vector in zip(messages, embeddings, strict=True)
                ],
            )

    def nearest_turns(
        self,
        embedding: np.ndarray,
        which: MemoryFilter,
        limit: int,
        *,
        query: str | None = None,
        keyword_weight: float = 0.0,
        pool: int = 50,
        rare_limit: int = 100,
    ) -> list[tuple[TurnRecord, float, float]]:
        """Turns in the scope best matching the query: (turn, similarity, keyword), best
        first by (1 - keyword_weight) * similarity + keyword_weight * keyword. keyword is
        the idf-weighted share of the query's words the turn contains, as for memories.
        Candidates: the `pool` closest by embedding (exact per scope) plus turns with one of
        the query's rare words. Only scope and user_prefix apply: turns have no status."""
        clauses, params = owner_clauses(which.scope, which.user_prefix)
        if which.as_of is not None:
            clauses.append(sql.SQL("created_at <= %(as_of)s"))
            params["as_of"] = which.as_of
        # The same sensitive-data filters as for memories: a search that leaves out health
        # details mustn't return the turn they were said in.
        if which.sensitivity:
            clauses.append(sql.SQL("sensitivity && %(sensitivity)s::text[]"))
            params["sensitivity"] = list(which.sensitivity)
        if which.exclude_sensitivity:
            clauses.append(sql.SQL("NOT (sensitivity && %(exclude_sensitivity)s::text[])"))
            params["exclude_sensitivity"] = list(which.exclude_sensitivity)
        where = sql.SQL(" AND ").join(clauses)
        words, rare = self._turn_words(query, where, params, rare_limit) if query else ({}, [])
        rare_query = " | ".join(tsquery_lexeme(word) for word in rare) or None
        query_sql = sql.SQL(
            """
            WITH in_scope AS MATERIALIZED (
                SELECT id, embedding FROM turns
                WHERE forgotten_at IS NULL AND reverted_at IS NULL AND {where}
            ), candidates AS (
                (SELECT id FROM in_scope ORDER BY embedding <=> %(embedding)s LIMIT %(pool)s)
                UNION
                SELECT id FROM turns
                WHERE forgotten_at IS NULL AND reverted_at IS NULL AND {where}
                  AND %(rare)s::tsquery IS NOT NULL AND content_tsv @@ %(rare)s::tsquery
            ), scored AS (
                SELECT {columns},
                    1 - (embedding <=> %(embedding)s) AS similarity,
                    coalesce((
                        SELECT sum(q.w) FROM unnest(%(words)s::text[], %(word_w)s::float8[]) q(l, w)
                        WHERE content_tsv @@ format('%%L', q.l)::tsquery
                    ), 0) / %(word_total)s AS keyword
                FROM turns WHERE id IN (SELECT id FROM candidates)
            )
            SELECT * FROM scored
            ORDER BY (1 - %(kw)s) * similarity + %(kw)s * keyword DESC, similarity DESC
            LIMIT %(limit)s
            """
        ).format(columns=TURN_COLUMNS, where=where)
        values = {
            **params,
            "embedding": embedding,
            "words": list(words),
            "word_w": list(words.values()),
            "word_total": sum(words.values()) or 1.0,
            "rare": rare_query,
            "pool": max(pool, limit),
            "kw": keyword_weight,
            "limit": limit,
        }
        with self._conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(query_sql, values).fetchall()
        return [
            (TurnRecord.model_validate(row), row["similarity"], min(row["keyword"], 1.0))
            for row in rows
        ]

    def _turn_words(
        self,
        query: str,
        where: sql.Composable,
        params: dict[str, Any],
        rare_limit: int,
    ) -> tuple[dict[str, float], list[str]]:
        """The query's words with idf weights over the scope's turns, and the rare ones."""
        sql_query = sql.SQL(
            """
            WITH words AS (
                SELECT DISTINCT unnest(tsvector_to_array(to_tsvector('english', %(q)s))) AS t
            )
            SELECT 'n', '', count(*) FROM turns
            WHERE forgotten_at IS NULL AND reverted_at IS NULL AND {where}
            UNION ALL
            SELECT 'word', w.t, (
                SELECT count(*) FROM turns
                WHERE forgotten_at IS NULL AND reverted_at IS NULL AND {where}
                  AND content_tsv @@ format('%%L', w.t)::tsquery
            ) FROM words w
            """
        ).format(where=where)
        rows = self._conn.execute(sql_query, {**params, "q": query}).fetchall()
        n = next(count for kind, _, count in rows if kind == "n")
        found = {term: df for kind, term, df in rows if kind == "word" and df}
        return (
            {term: idf(n, df) for term, df in found.items()},
            [term for term, df in found.items() if df <= rare_limit],
        )

    def forget_user_turns(self, user_id: str) -> int:
        erased = self._conn.execute(
            """
            WITH erased AS (
                -- The role goes too: it can be a speaker's name ("Asha Rao").
                UPDATE turns SET content = NULL, embedding = NULL, sensitivity = '{}',
                                 role = 'forgotten', said_at = NULL, forgotten_at = now()
                WHERE user_id = %s AND forgotten_at IS NULL
                RETURNING 1
            )
            SELECT count(*) FROM erased
            """,
            (user_id,),
        )
        return one(erased)[0]

    def forget_turns(self, scope: Scope, message_ids: list[str]) -> int:
        """Erase these messages of exactly this scope, as forget does."""
        erased = self._conn.execute(
            """
            WITH erased AS (
                UPDATE turns SET content = NULL, embedding = NULL, sensitivity = '{}',
                                 role = 'forgotten', said_at = NULL, forgotten_at = now()
                WHERE message_id = ANY(%s) AND forgotten_at IS NULL
                  AND user_id IS NOT DISTINCT FROM %s
                  AND agent_id IS NOT DISTINCT FROM %s
                  AND session_id IS NOT DISTINCT FROM %s
                RETURNING 1
            )
            SELECT count(*) FROM erased
            """,
            (message_ids, scope.user_id, scope.agent_id, scope.session_id),
        )
        return one(erased)[0]

    def forget_session_turns(self, session_id: str, agent_id: str | None) -> int:
        """Erase the session's turns stored with no user id (and this agent's, if given)."""
        erased = self._conn.execute(
            """
            WITH erased AS (
                UPDATE turns SET content = NULL, embedding = NULL, sensitivity = '{}',
                                 role = 'forgotten', said_at = NULL, forgotten_at = now()
                WHERE session_id = %(session)s AND user_id IS NULL
                  AND (%(agent)s::text IS NULL OR agent_id = %(agent)s) AND forgotten_at IS NULL
                RETURNING 1
            )
            SELECT count(*) FROM erased
            """,
            {"session": session_id, "agent": agent_id},
        )
        return one(erased)[0]

    def expire_turns(self, older_than_days: int) -> list[tuple[str | None, int]]:
        rows = self._conn.execute(
            """
            WITH erased AS (
                UPDATE turns SET content = NULL, embedding = NULL, sensitivity = '{}',
                                 role = 'forgotten', said_at = NULL, forgotten_at = now()
                WHERE forgotten_at IS NULL
                  AND created_at < now() - make_interval(days => %s)
                RETURNING user_id
            )
            SELECT user_id, count(*) FROM erased GROUP BY user_id ORDER BY user_id NULLS LAST
            """,
            (older_than_days,),
        ).fetchall()
        return [(user_id, count) for user_id, count in rows]

    def hide_turns(
        self,
        user_id: str,
        *,
        session_id: str | None,
        trust: list[str] | None,
        message_ids: list[str] | None,
    ) -> int:
        clauses: list[sql.Composable] = [
            sql.SQL("user_id = %(user_id)s"),
            sql.SQL("reverted_at IS NULL"),
            sql.SQL("forgotten_at IS NULL"),
        ]
        params: dict = {"user_id": user_id}
        if session_id is not None:
            clauses.append(sql.SQL("session_id = %(session_id)s"))
            params["session_id"] = session_id
        if trust is not None:
            clauses.append(sql.SQL("source = ANY(%(trust)s)"))
            params["trust"] = trust
        if message_ids is not None:
            clauses.append(sql.SQL("message_id = ANY(%(ids)s)"))
            params["ids"] = message_ids
        hidden = self._conn.execute(
            sql.SQL(
                """
            WITH hidden AS (
                UPDATE turns SET reverted_at = now()
                WHERE {where}
                RETURNING 1
            )
            SELECT count(*) FROM hidden
            """
            ).format(where=sql.SQL(" AND ").join(clauses)),
            params,
        )
        return one(hidden)[0]

    # --- The conversation view (GET /scopes/{user_id}/turns) ---------------------------

    def conversation_rows(
        self, user_id: str, *, deny: Collection[str], limit: int, before_seq: int | None = None
    ) -> list[dict[str, Any]]:
        query = sql.SQL(
            """
            SELECT {columns}, seq,
                   coalesce(%(deny)s::text[] && sensitivity, false) AS denied
            FROM turns
            WHERE user_id = %(user_id)s AND forgotten_at IS NULL AND reverted_at IS NULL
              AND (%(before)s::bigint IS NULL OR seq < %(before)s)
            ORDER BY seq DESC
            LIMIT %(limit)s
            """
        ).format(columns=TURN_COLUMNS)
        params: dict[str, Any] = {
            "user_id": user_id,
            "deny": list(deny),
            "limit": limit,
            "before": before_seq,
        }
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(query, params).fetchall()

    def memories_for_turns(
        self, turn_ids: list[UUID], *, deny: Collection[str]
    ) -> list[tuple[UUID, UUID, str, str, str]]:
        rows = self._conn.execute(
            """
            SELECT t.id, m.id, m.status, m.kind, m.text
            FROM unnest(%(turn_ids)s::uuid[]) AS want(id)
            JOIN turns t ON t.id = want.id
            JOIN provenance p ON p.source_message_id = t.message_id
            JOIN memories m ON m.id = p.memory_id
                 AND m.user_id = t.user_id
                 AND m.agent_id IS NOT DISTINCT FROM t.agent_id
                 AND m.session_id IS NOT DISTINCT FROM t.session_id
            WHERE NOT (m.sensitivity && %(deny)s::text[])
            ORDER BY m.created_at
            """,
            {"turn_ids": turn_ids, "deny": list(deny)},
        ).fetchall()
        return [tuple(row) for row in rows]

    # --- Rescreening stored data ---------------------------------------------------------

    def rescan_rows(self, who: str | None) -> list[dict[str, Any]]:
        where, args = same_user(sql.Identifier("user_id"), who)
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                sql.SQL(
                    "SELECT id, role, content, said_at, sensitivity FROM turns "
                    "WHERE forgotten_at IS NULL AND {}"
                ).format(where),
                args,
            ).fetchall()

    def rewrite_screened(
        self,
        turn_id: UUID,
        *,
        content: str,
        sensitivity: list[str],
        embedding: np.ndarray | None,
    ) -> None:
        self._conn.execute(
            "UPDATE turns SET content = %s, sensitivity = %s, "
            "embedding = coalesce(%s, embedding) WHERE id = %s",
            (content, sensitivity, embedding, turn_id),
        )
