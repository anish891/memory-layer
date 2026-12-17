"""Measure conversation-start prefetch latency the way an agent backend sees it: over HTTP.

    MEMORY_LAYER_API_KEY=<admin key> uv run python -m evaluation.prefetch_latency --api ...

Gives a made-up user a long history directly in the database
(MEMORY_LAYER_DATABASE_URL), then times GET /scopes/{user_id}/prefetch end to end.
Run it against a throwaway database: it writes memories and audit entries, and
forgets the user at the end.
"""

import argparse
import os
import time
from uuid import uuid4

import httpx
import numpy as np
import psycopg
from pgvector.psycopg import register_vector

from memory_layer.config import get_settings
from memory_layer.embeddings import EMBEDDING_DIM


def main() -> None:
    args = _parse_args()
    key = os.environ.get("MEMORY_LAYER_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    user_id = f"latency-bench:{uuid4()}"
    with httpx.Client(base_url=args.api, timeout=10, headers=headers) as http:
        _give_history(user_id, args.memories)
        try:
            client_ms, server_ms = _time_prefetches(http, user_id, args.requests)
            _report(args, client_ms, server_ms)
        finally:
            # Forget writes one audit entry per memory, so a long history takes a while.
            started = time.perf_counter()
            http.post(
                f"/scopes/{user_id}/forget", json={"reason": "latency benchmark"}, timeout=600
            )
            print(f"clean-up: forgetting the user took {time.perf_counter() - started:.1f} s")


def _report(args, client_ms: list[float], server_ms: list[float]) -> None:
    print(f"user history: {args.memories} memories, {args.requests} prefetches")
    print(
        f"end to end (client):  p50 {_pct(client_ms, 50):6.1f} ms   "
        f"p95 {_pct(client_ms, 95):6.1f} ms   max {max(client_ms):6.1f} ms"
    )
    print(
        f"database (server):    p50 {_pct(server_ms, 50):6.1f} ms   "
        f"p95 {_pct(server_ms, 95):6.1f} ms"
    )


def _give_history(user_id: str, count: int) -> None:
    """Mostly facts, with some open complaints and commitments, like a regular customer.
    Vectors are zeros: prefetch never looks at them."""
    zero = np.zeros(EMBEDDING_DIM, dtype=np.float32)
    rows = []
    for i in range(count):
        kind = "complaint" if i % 40 == 0 else "commitment" if i % 40 == 1 else "fact"
        rows.append((user_id, f"Memory {i}.", zero, kind, None if kind == "fact" else "open"))
    with psycopg.connect(get_settings().database_url, autocommit=True) as conn:
        register_vector(conn)
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO memories (user_id, text, embedding, confidence, kind, item_state)"
                " VALUES (%s, %s, %s, 0.9, %s, %s)",
                rows,
            )


def _time_prefetches(
    http: httpx.Client, user_id: str, count: int
) -> tuple[list[float], list[float]]:
    path = f"/scopes/{user_id}/prefetch"
    for _ in range(5):  # warm up connections and query plans
        http.get(path)
    client_ms, server_ms = [], []
    for _ in range(count):
        started = time.perf_counter()
        response = http.get(path)
        client_ms.append((time.perf_counter() - started) * 1000)
        response.raise_for_status()
        server_ms.append(response.json()["took_ms"])
    return client_ms, server_ms


def _pct(values: list[float], percentile: int) -> float:
    return float(np.percentile(values, percentile))


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--memories", type=int, default=2000)
    parser.add_argument("--requests", type=int, default=200)
    return parser.parse_args()


if __name__ == "__main__":
    main()
