"""Time the database paths that indexes affect, on a synthetic history. No LLM, free.

    uv run python -m evaluation.db_latency                # 20k memories for one user
    uv run python -m evaluation.db_latency --memories 5000

Builds a throwaway database on the server in MEMORY_LAYER_DATABASE_URL, migrated to the
schema in this checkout, and drops it afterwards. One user gets a long history spread
over sessions; other users add bulk, so per-user filters matter. Vectors are random
unit vectors, texts random words: the numbers are about the database, not recall.

What it times:
- writing: the bulk load, and single memory inserts (every index is maintained)
- search for the big user (ranking reads every in-scope vector by design; it also
  touches the hits and appends an ACCESS entry), and search by session only
- explain's lookup of a memory's latest ranking, with a long ACCESS history
- the expiry job's scan for memories past expires_at
"""

import argparse
import statistics
import time
import uuid
from collections.abc import Callable

import numpy as np
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import NewEntry, append_entries, latest_ranking
from memory_layer.config import Settings, get_settings
from memory_layer.embeddings import EMBEDDING_DIM
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.models import Scope
from memory_layer.memory.search import MemorySearcher
from memory_layer.storage.postgres import PostgresSession, configure_connection
from memory_layer.storage.postgres.migrate import migrate

BIG_USER = "bench-big"
SESSIONS = 20


class RandomEmbedder:
    def __init__(self, rng: np.random.Generator) -> None:
        self._rng = rng

    def embed(self, texts: list[str]) -> np.ndarray:
        return _unit(self._rng.standard_normal((len(texts), EMBEDDING_DIM)))


def _unit(vectors: np.ndarray) -> np.ndarray:
    vectors = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors.astype(np.float32)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--memories", type=int, default=20_000, help="for the big user")
    parser.add_argument("--other-users", type=int, default=20)
    parser.add_argument("--per-other-user", type=int, default=1_000)
    parser.add_argument("--access-entries", type=int, default=5_000, help="for one memory")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    settings = get_settings()
    name = f"memory_layer_bench_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(settings.database_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        url = make_conninfo(settings.database_url, dbname=name)
        with psycopg.connect(url, autocommit=True) as conn:
            migrate(conn)
            configure_connection(conn)
            _run(conn, args)
    finally:
        with psycopg.connect(settings.database_url, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


def _run(conn: psycopg.Connection, args) -> None:
    rng = np.random.default_rng(args.seed)
    vocabulary = [f"w{i}" for i in range(3_000)]

    def text() -> str:
        return " ".join(rng.choice(vocabulary, size=int(rng.integers(8, 14))))

    applied = conn.execute("SELECT max(name) FROM schema_migrations").fetchone()[0]
    print(f"schema: migrations up to {applied}")

    started = time.perf_counter()
    rows = [(BIG_USER, f"s{i % SESSIONS}") for i in range(args.memories)]
    rows += [
        (f"bench-{u}", f"s{i % SESSIONS}")
        for u in range(args.other_users)
        for i in range(args.per_other_user)
    ]
    vectors = _unit(rng.standard_normal((len(rows), EMBEDDING_DIM)))
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO memories (user_id, session_id, text, entities, embedding, confidence)"
            " VALUES (%s, %s, %s, %s, %s, 0.9)",
            [
                (user, session, text(), list(rng.choice(vocabulary, size=2)), vector)
                for (user, session), vector in zip(rows, vectors, strict=True)
            ],
        )
    load_s = time.perf_counter() - started
    conn.execute("ANALYZE")
    each_ms = 1000 * load_s / len(rows)
    print(f"bulk load: {len(rows)} memories in {load_s:.1f} s ({each_ms:.2f} ms each)")

    session = PostgresSession(conn)
    embedder = RandomEmbedder(rng)
    big = Scope(user_id=BIG_USER)

    def insert_one() -> None:
        with conn.transaction():
            session.memories.insert_memory(
                scope=big,
                text=text(),
                entities=["bench"],
                embedding=embedder.embed(["x"])[0],
                confidence=0.9,
            )

    _report("insert one memory", _time(insert_one, 200))

    searcher = MemorySearcher(embedder, NoGraph(), Settings(_env_file=None))
    _report(
        "search, big user (k=10)",
        _time(lambda: searcher.search(session, text(), big, actor="bench", k=10), 50),
    )
    session_only = Scope(session_id="s3")
    _report(
        "search, one session (k=10)",
        _time(lambda: searcher.search(session, text(), session_only, actor="bench", k=10), 30),
    )

    hot = conn.execute("SELECT id FROM memories WHERE user_id = %s LIMIT 1", (BIG_USER,)).fetchone()
    entries = [
        NewEntry(
            action=AuditAction.ACCESS,
            actor="bench",
            user_id=BIG_USER,
            memory_id=hot[0],
            reason="bench",
            payload={"score": 0.5, "rank": 1},
        )
        for _ in range(args.access_entries)
    ]
    for start in range(0, len(entries), 1_000):
        append_entries(session, entries[start : start + 1_000])
    conn.execute("ANALYZE audit_log")
    _report(
        f"explain's latest ranking ({args.access_entries} ACCESS rows)",
        _time(lambda: latest_ranking(session, hot[0]), 200),
    )

    conn.execute(
        "UPDATE memories SET expires_at = now() - interval '1 day' "
        "WHERE id IN (SELECT id FROM memories WHERE user_id = 'bench-0' LIMIT 50)"
    )

    def expire_scan() -> None:
        with conn.transaction(force_rollback=True):
            session.memories.expire_due()

    _report("expiry job scan (50 due)", _time(expire_scan, 20))


def _time(step: Callable[[], object], repeat: int) -> list[float]:
    for _ in range(3):  # warm up caches and plans
        step()
    timings = []
    for _ in range(repeat):
        started = time.perf_counter()
        step()
        timings.append(1000 * (time.perf_counter() - started))
    return timings


def _report(label: str, ms: list[float]) -> None:
    p95 = statistics.quantiles(ms, n=20)[-1]
    print(f"{label:48} p50 {statistics.median(ms):8.2f} ms   p95 {p95:8.2f} ms")


if __name__ == "__main__":
    main()
