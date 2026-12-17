"""The audit_log table in Postgres. Entries are sealed by audit.chain; this stores and
reads them. Appends are serialised with a transaction-scoped advisory lock."""

from collections.abc import Generator
from typing import Any
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from memory_layer.audit.chain import GENESIS_HASH, AuditEntry, NewEntry, seal_entries

# Serialises appends so two writers can't both chain onto the same head.
_APPEND_LOCK_ID = 7_412_002

_ENTRY_COLUMNS = sql.SQL(
    """seq, memory_id, action, actor, reason, payload_json, created_at,
    prev_hash, hash, user_id"""
)


class PostgresAuditRepo:
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def append(self, new: list[NewEntry]) -> list[AuditEntry]:
        """One lock, one read of the chain's head, one bulk insert: forgetting a user
        with 20,000 memories went from ~11 s (one append each) to well under one."""
        if not new:
            return []
        conn = self._conn
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_APPEND_LOCK_ID,))
            last_seq, prev_hash = self._head()
            entries = seal_entries(new, last_seq=last_seq, prev_hash=prev_hash)
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO audit_log (seq, memory_id, action, actor, reason, payload_json,
                                           created_at, prev_hash, hash, user_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    [
                        (
                            e.seq,
                            e.memory_id,
                            str(e.action),
                            e.actor,
                            e.reason,
                            Jsonb(e.payload),
                            e.created_at,
                            e.prev_hash,
                            e.hash,
                            e.user_id,
                        )
                        for e in entries
                    ],
                )
        return entries

    def iter_entries(self, *, from_seq: int = 1, batch_size: int = 1000) -> Generator[AuditEntry]:
        with self._conn.transaction(), self._conn.cursor(name="audit_log_scan") as cur:
            cur.itersize = batch_size
            cur.execute(
                sql.SQL("SELECT {} FROM audit_log WHERE seq >= %s ORDER BY seq").format(
                    _ENTRY_COLUMNS
                ),
                (from_seq,),
            )
            for row in cur:
                yield _to_entry(row)

    def entries_for(
        self, memory_ids: list[UUID], *, accesses: int | None = None
    ) -> tuple[list[AuditEntry], bool]:
        # Changes: entries about the memories themselves, other than reads. Reads: a
        # search that returned them (migration 0034), or, from before, an ACCESS entry
        # about one alone. Only the newest `accesses` reads, plus one to tell if more.
        probes = [Jsonb([{"memory_id": str(i)}]) for i in memory_ids]
        changes = self._conn.execute(
            sql.SQL(
                "SELECT {} FROM audit_log "
                "WHERE memory_id = ANY(%s) AND action <> 'ACCESS' ORDER BY seq"
            ).format(_ENTRY_COLUMNS),
            (memory_ids,),
        ).fetchall()
        reads = self._conn.execute(
            sql.SQL(
                """
            SELECT {} FROM audit_log
            WHERE action = 'ACCESS'
              AND (memory_id = ANY(%s) OR payload_json -> 'memories' @> ANY(%s::jsonb[]))
            ORDER BY seq DESC
            LIMIT %s
            """
            ).format(_ENTRY_COLUMNS),
            (memory_ids, probes, None if accesses is None else accesses + 1),
        ).fetchall()
        more = accesses is not None and len(reads) > accesses
        if more:
            reads = reads[:accesses]
        entries = sorted([*changes, *reads], key=lambda row: row[0])
        return [_to_entry(row) for row in entries], more

    def latest_ranking(self, memory_id: UUID) -> AuditEntry | None:
        # A search's entry listing this memory with a score (0034), or, from before,
        # an entry about this memory alone.
        row = self._conn.execute(
            sql.SQL(
                """
            SELECT {} FROM audit_log
            WHERE action = 'ACCESS' AND (
                (memory_id = %(id)s AND payload_json ? 'score')
                OR (payload_json -> 'memories' @> %(probe)s
                    AND jsonb_path_exists(payload_json -> 'memories',
                        '$[*] ? (@.memory_id == $id && exists(@.score))',
                        jsonb_build_object('id', %(id)s::text)))
            )
            ORDER BY seq DESC LIMIT 1
            """
            ).format(_ENTRY_COLUMNS),
            {"id": memory_id, "probe": Jsonb([{"memory_id": str(memory_id)}])},
        ).fetchone()
        return _to_entry(row) if row else None

    def entries_for_document(self, document_id: UUID) -> list[AuditEntry]:
        rows = self._conn.execute(
            sql.SQL(
                "SELECT {} FROM audit_log WHERE payload_json ? 'document_id' "
                "AND payload_json ->> 'document_id' = %s ORDER BY seq"
            ).format(_ENTRY_COLUMNS),
            (str(document_id),),
        ).fetchall()
        return [_to_entry(row) for row in rows]

    def entries_for_user(
        self,
        user_id: str,
        *,
        action: str | None = None,
        limit: int = 100,
        after_seq: int | None = None,
        exclude_action: str | None = None,
        before_seq: int | None = None,
    ) -> list[AuditEntry]:
        rows = self._conn.execute(
            sql.SQL(
                """
            SELECT {} FROM audit_log
            WHERE user_id = %(user_id)s
              AND (%(action)s::text IS NULL OR action = %(action)s)
              AND (%(exclude)s::text IS NULL OR action <> %(exclude)s)
              AND (%(after)s::bigint IS NULL OR seq > %(after)s)
              AND (%(before)s::bigint IS NULL OR seq < %(before)s)
            ORDER BY seq DESC LIMIT %(limit)s
            """
            ).format(_ENTRY_COLUMNS),
            {
                "user_id": user_id,
                "action": action,
                "exclude": exclude_action,
                "before": before_seq,
                "after": after_seq,
                "limit": limit,
            },
        ).fetchall()
        return [_to_entry(row) for row in rows]

    def forgotten_after(self, user_id: str, seq: int) -> bool:
        row = self._conn.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM audit_log
                WHERE user_id = %s AND seq > %s AND action = 'FORGET' AND memory_id IS NULL
            )
            """,
            (user_id, seq),
        ).fetchone()
        return bool(row and row[0])

    def entry_at(self, seq: int) -> AuditEntry | None:
        row = self._conn.execute(
            sql.SQL("SELECT {} FROM audit_log WHERE seq = %s").format(_ENTRY_COLUMNS), (seq,)
        ).fetchone()
        return _to_entry(row) if row else None

    def forget_summaries(self, *, after_seq: int = 0) -> list[AuditEntry]:
        # The summary is the FORGET entry about no single memory; its payload carries
        # the receipt's counts (memory/forget.py).
        rows = self._conn.execute(
            sql.SQL(
                """
            SELECT {} FROM audit_log
            WHERE action = 'FORGET' AND memory_id IS NULL AND seq > %s
              AND payload_json ? 'receipt_id' AND payload_json ? 'memories_forgotten'
            ORDER BY seq
            """
            ).format(_ENTRY_COLUMNS),
            (after_seq,),
        ).fetchall()
        return [_to_entry(row) for row in rows]

    def memory_forget_summaries(self, *, after_seq: int = 0) -> list[AuditEntry]:
        # One memory's forget (MEMORY_FORGET, migration 0038): its summary is the entry
        # about no single memory, carrying the receipt's ids.
        rows = self._conn.execute(
            sql.SQL(
                """
            SELECT {} FROM audit_log
            WHERE action = 'MEMORY_FORGET' AND memory_id IS NULL AND seq > %s
              AND payload_json ? 'receipt_id'
            ORDER BY seq
            """
            ).format(_ENTRY_COLUMNS),
            (after_seq,),
        ).fetchall()
        return [_to_entry(row) for row in rows]

    def session_forget_summaries(self, *, after_seq: int = 0) -> list[AuditEntry]:
        # A session's anonymous rows forgotten (SESSION_FORGET, migration 0039).
        rows = self._conn.execute(
            sql.SQL(
                """
            SELECT {} FROM audit_log
            WHERE action = 'SESSION_FORGET' AND memory_id IS NULL AND seq > %s
              AND payload_json ? 'receipt_id'
            ORDER BY seq
            """
            ).format(_ENTRY_COLUMNS),
            (after_seq,),
        ).fetchall()
        return [_to_entry(row) for row in rows]

    def head(self) -> tuple[int, str]:
        return self._head()

    def _head(self) -> tuple[int, str]:
        row = self._conn.execute(
            "SELECT seq, hash FROM audit_log ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        return (row[0], row[1]) if row else (0, GENESIS_HASH)


def _to_entry(row: tuple) -> AuditEntry:
    seq, memory_id, action, actor, reason, payload, created_at, prev_hash, hash_, user_id = row
    return AuditEntry(
        seq=seq,
        action=action,
        actor=actor,
        created_at=created_at,
        prev_hash=prev_hash,
        hash=hash_,
        memory_id=memory_id,
        reason=reason,
        payload=payload,
        user_id=user_id,
    )
