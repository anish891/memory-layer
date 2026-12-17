"""Many searches at once, on committed connections (QA-003 and search throughput):
their ACCESS entries are batched into shared appends, and the chain must still verify,
with exactly one entry per search, each under the right user."""

import threading
import uuid

import psycopg
from fakes import HashingEmbedder
from fastapi.testclient import TestClient
from seeding import seed

from memory_layer.audit.chain import Anchor
from memory_layer.audit.log import verify_log
from memory_layer.main import create_app
from memory_layer.memory.models import Scope
from memory_layer.routes.memories import get_embedder
from memory_layer.storage.postgres import PostgresSession, PostgresStorage, configure_connection

THREADS, EACH = 12, 8


def test_concurrent_searches_keep_the_chain_whole(fresh_database):
    database_url = fresh_database
    users = [f"conc:{uuid.uuid4().hex[:8]}" for _ in range(3)]
    with psycopg.connect(database_url, autocommit=True) as conn:
        configure_connection(conn)
        for user in users:
            for i in range(5):
                seed(conn, f"{user} fact {i} about travel.", scope=Scope(user_id=user))
        start = PostgresSession(conn).audit.head()

    app = create_app(PostgresStorage(database_url))
    app.dependency_overrides[get_embedder] = HashingEmbedder
    errors: list[BaseException] = []
    with TestClient(app) as client:

        def searcher(n: int) -> None:
            try:
                for i in range(EACH):
                    user = users[(n + i) % len(users)]
                    body = {"user_id": user, "query": f"travel {n} {i}", "k": 3}
                    response = client.post("/memories/search", json=body)
                    assert response.status_code == 200, response.text
            except BaseException as exc:  # reported below, from the test's thread
                errors.append(exc)

        threads = [threading.Thread(target=searcher, args=(n,)) for n in range(THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
    assert not errors, errors[0]

    with psycopg.connect(database_url, autocommit=True) as conn:
        session = PostgresSession(conn)
        since = Anchor(seq=start[0], hash=start[1]) if start[0] else None  # empty log
        report = verify_log(session, since=since)
        assert report.ok, report.first_break
        rows = conn.execute(
            "SELECT user_id, count(*) FROM audit_log WHERE seq > %s AND action = 'ACCESS' "
            "GROUP BY user_id",
            (start[0],),
        ).fetchall()
    per_user = dict(rows)
    assert sum(per_user.values()) == THREADS * EACH, "one ACCESS entry per search"
    assert set(per_user) == set(users)
