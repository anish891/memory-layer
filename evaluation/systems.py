"""The three setups being compared. Each turns a question into a context string; the
runner then asks the same model the same way for every system.

(a) full context: the entire conversation, every time. The accuracy ceiling for a
    model with a big enough context window, and the cost ceiling too.
(b) naive vector: every turn embedded as-is; the top-k most similar turns. No LLM at
    write time, no deduplication, no updates.
(c) memory_layer: the real write path (extraction + reconciliation) and the real search.
"""

import time
from dataclasses import dataclass
from typing import Protocol

import psycopg

from evaluation.locomo import Conversation, transcript
from memory_layer.embeddings import Embedder
from memory_layer.memory.models import Message, Scope
from memory_layer.memory.search import MemorySearcher
from memory_layer.memory.write import MemoryWriter
from memory_layer.storage.postgres import PostgresSession


@dataclass(frozen=True)
class Retrieval:
    context: str
    search_ms: float | None  # None when there is no search step


class System(Protocol):
    name: str

    def ingest(self, conversation: Conversation) -> int:
        """Store whatever isn't stored yet; return how many sessions that was. Runs get
        interrupted (rate limits), so this must pick up where the last one stopped."""
        ...

    def retrieve(self, conversation: Conversation, question: str) -> Retrieval: ...


class FullContext:
    name = "full-context"

    def ingest(self, conversation: Conversation) -> int:
        return 0

    def retrieve(self, conversation: Conversation, question: str) -> Retrieval:
        return Retrieval(context=transcript(conversation), search_ms=None)


class NaiveVector:
    """Raw turns in a pgvector table, so its latency is measured the same way as
    memory_layer's: query embedding plus a Postgres round trip."""

    name = "naive-vector"

    def __init__(self, conn: psycopg.Connection, embedder: Embedder, k: int) -> None:
        self._conn = conn
        self._embedder = embedder
        self._k = k
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS eval_naive_turns (
                conversation_id text NOT NULL,
                dia_id          text NOT NULL,
                text            text NOT NULL,
                embedding       vector(384) NOT NULL,
                PRIMARY KEY (conversation_id, dia_id)
            )
            """
        )

    def ingest(self, conversation: Conversation) -> int:
        if self._conn.execute(
            "SELECT 1 FROM eval_naive_turns WHERE conversation_id = %s LIMIT 1",
            (conversation.id,),
        ).fetchone():
            return 0  # written in one transaction, so it's all there or none of it

        rows = [
            (turn.dia_id, f"({session.date}) {turn.speaker}: {turn.text}")
            for session in conversation.sessions
            for turn in session.turns
        ]
        vectors = self._embedder.embed([text for _, text in rows])
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO eval_naive_turns VALUES (%s, %s, %s, %s)",
                [
                    (conversation.id, dia_id, text, vec)
                    for (dia_id, text), vec in zip(rows, vectors, strict=True)
                ],
            )
        return len(conversation.sessions)

    def retrieve(self, conversation: Conversation, question: str) -> Retrieval:
        started = time.perf_counter()
        query = self._embedder.embed([question])[0]
        rows = self._conn.execute(
            """
            SELECT text FROM eval_naive_turns WHERE conversation_id = %s
            ORDER BY embedding <=> %s LIMIT %s
            """,
            (conversation.id, query, self._k),
        ).fetchall()
        elapsed = (time.perf_counter() - started) * 1000
        return Retrieval(context="\n".join(row[0] for row in rows), search_ms=elapsed)


class MemoryLayer:
    """with_excerpts adds each memory's source excerpt (kept for provenance anyway) to
    the context, so the answer model sees what was actually said, not only the fact
    extracted from it. turns_k adds that many of the closest stored conversation turns,
    for the details extraction left out. All variants read the same stored memories."""

    def __init__(
        self,
        conn: psycopg.Connection,
        writer: MemoryWriter,
        searcher: MemorySearcher,
        k: int,
        *,
        with_excerpts: bool = False,
        turns_k: int = 0,
        name: str | None = None,
    ) -> None:
        # The searcher decides whether the graph is used; the name just reports it.
        self.name = name or ("memory_layer+excerpts" if with_excerpts else "memory_layer")
        self._with_excerpts = with_excerpts
        self._turns_k = turns_k
        self._conn = conn
        self._writer = writer
        self._searcher = searcher
        self._k = k
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS eval_ingested_sessions (
                conversation_id text NOT NULL,
                session_index   integer NOT NULL,
                PRIMARY KEY (conversation_id, session_index)
            )
            """
        )

    def ingest(self, conversation: Conversation) -> int:
        done = {
            row[0]
            for row in self._conn.execute(
                "SELECT session_index FROM eval_ingested_sessions WHERE conversation_id = %s",
                (conversation.id,),
            )
        }
        ingested = 0
        # One add per session, the way an agent would call it after each chat.
        for session in conversation.sessions:
            if session.index in done:
                continue
            messages = [
                Message(id=t.dia_id, role=t.speaker, content=t.text, timestamp=session.date)
                for t in session.turns
            ]
            # One transaction per session (the writer's own become savepoints), so a run
            # stopped mid-session leaves nothing of it behind and resuming redoes it whole.
            with self._conn.transaction():
                self._writer.add(
                    PostgresSession(self._conn), messages, _scope(conversation), actor="eval"
                )
                self._conn.execute(
                    "INSERT INTO eval_ingested_sessions VALUES (%s, %s)",
                    (conversation.id, session.index),
                )
            ingested += 1
        return ingested

    def retrieve(self, conversation: Conversation, question: str) -> Retrieval:
        started = time.perf_counter()
        session = PostgresSession(self._conn)
        result = self._searcher.search(
            session,
            question,
            _scope(conversation),
            k=self._k,
            turns_k=self._turns_k,
            actor="eval",
        )
        lines = []
        shown_excerpts: set[str] = set()
        for hit in result.hits:
            flag = " (uncertain: conflicts with another memory)"
            lines.append(
                f"- {hit.memory.text}" + (flag if hit.memory.status == "conflicted" else "")
            )
            if self._with_excerpts:
                # Several memories often come from one message; quote it once.
                for source in session.memories.sources_for(hit.memory.id)[:1]:
                    excerpt = source.source_excerpt
                    if excerpt and excerpt not in shown_excerpts:
                        shown_excerpts.add(excerpt)
                        lines.append(f'  said: "{excerpt}"')
        if result.turns:
            lines.append("\nFrom the conversation:")
            lines += [f"({t.turn.said_at}) {t.turn.role}: {t.turn.content}" for t in result.turns]
        # Timed after the excerpt lookups too, so their cost shows in the latency.
        elapsed = (time.perf_counter() - started) * 1000
        return Retrieval(context="\n".join(lines), search_ms=elapsed)


def _scope(conversation: Conversation) -> Scope:
    return Scope(user_id=f"locomo:{conversation.id}")
