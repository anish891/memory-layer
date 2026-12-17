"""ACCESS entries: one per search per owner (migration 0034), and the readers that
find a memory in them (explain's last ranking, history)."""

import pytest
from fakes import HashingEmbedder, use_connection
from fastapi.testclient import TestClient
from seeding import seed

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry, verify_log
from memory_layer.config import Settings
from memory_layer.main import create_app
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.inspect import explain, history
from memory_layer.memory.models import Scope
from memory_layer.memory.search import MemorySearcher, SearchSpec
from memory_layer.storage.postgres import PostgresSession


@pytest.fixture
def searcher():
    return MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))


def access_rows(conn):
    return conn.execute(
        "SELECT user_id, payload_json FROM audit_log WHERE action = 'ACCESS' ORDER BY seq"
    ).fetchall()


def test_a_sweep_across_users_writes_one_entry_per_owner(conn, searcher):
    session = PostgresSession(conn)
    for user in ("acme:asha", "acme:ravi"):
        for text in ("likes tea", "lives in Pune", "works at Acme"):
            seed(conn, f"User {text}.", scope=Scope(user_id=user, agent_id="bot"))

    searcher.search(session, "user", Scope(agent_id="bot"), actor="t", k=6)

    rows = access_rows(conn)
    assert sorted(user for user, _ in rows) == ["acme:asha", "acme:ravi"]  # not 6 rows
    assert all(len(payload["memories"]) == 3 for _, payload in rows)
    assert verify_log(session).ok


def test_explain_and_history_find_a_memory_in_a_searchs_entry(conn, searcher):
    session = PostgresSession(conn)
    pune = seed(conn, "User lives in Pune.")
    seed(conn, "User works at Acme.")

    result = searcher.search(session, "where does the user live", Scope(user_id="asha"), actor="t")
    why = explain(session, pune)
    hist = history(session, pune)

    hit = next(h for h in result.hits if h.memory.id == pune)
    assert why is not None and why.last_ranking is not None
    assert why.last_ranking.rank == hit.rank
    assert why.last_ranking.breakdown.score == pytest.approx(hit.breakdown.score)
    assert hist is not None
    assert [e.action for e in hist.audit if e.memory_id is None] == ["ACCESS"]


def test_rankings_written_one_per_memory_before_are_still_read(conn):
    # Entries from before migration 0034 stay as they were: explain still reads them.
    session = PostgresSession(conn)
    pune = seed(conn, "User lives in Pune.")
    parts = {
        "score": 0.8,
        "cosine": 0.7,
        "recency": 1.0,
        "confidence": 0.9,
        "graph": 0.0,
        "keyword": 0.5,
        "entity": 0.0,
    }
    append_entry(
        session,
        action=AuditAction.ACCESS,
        actor="old",
        user_id="asha",
        memory_id=pune,
        reason="returned by search",
        payload={"rank": 2, "k": 5, **parts},
    )

    why = explain(session, pune)

    assert why is not None and why.last_ranking is not None
    assert (why.last_ranking.rank, why.last_ranking.k) == (2, 5)


def test_a_listing_isnt_taken_for_a_ranking(conn, searcher):
    session = PostgresSession(conn)
    pune = seed(conn, "User lives in Pune.")
    searcher.search(session, "where does the user live", Scope(user_id="asha"), actor="t")
    searcher.batch(  # a listing after the search: no scores
        session, {"all": SearchSpec(scope=Scope(user_id="asha"), query=None)}, actor="t"
    )

    why = explain(session, pune)

    assert why is not None and why.last_ranking is not None  # the search's, not the listing's
    assert len(access_rows(conn)) == 2


def test_history_keeps_every_change_but_only_the_newest_reads(conn, searcher):
    session = PostgresSession(conn)
    memory_id = seed(conn, "User likes tea.")
    append_entry(session, action=AuditAction.UPDATE, actor="t", memory_id=memory_id, reason="edit")
    for _ in range(5):
        searcher.search(session, "tea", Scope(user_id="asha"), actor="t", k=3)
    append_entry(session, action=AuditAction.UPDATE, actor="t", memory_id=memory_id, reason="later")
    reads = [s for (s,) in conn.execute("SELECT seq FROM audit_log WHERE action = 'ACCESS'")]

    bounded = history(session, memory_id, accesses=2)
    everything = history(session, memory_id, accesses=None)
    none = history(session, memory_id, accesses=0)

    assert bounded is not None and everything is not None and none is not None
    kept = [e.seq for e in bounded.audit if e.action == "ACCESS"]
    assert kept == sorted(reads)[-2:] and bounded.more_accesses
    assert [e.reason for e in bounded.audit if e.action == "UPDATE"] == ["edit", "later"]
    assert [e.seq for e in bounded.audit] == sorted(e.seq for e in bounded.audit)
    assert len([e for e in everything.audit if e.action == "ACCESS"]) == 5
    assert not everything.more_accesses
    assert [e.action for e in none.audit] == ["UPDATE", "UPDATE"] and none.more_accesses
    exact = history(session, memory_id, accesses=5)
    assert exact is not None and not exact.more_accesses


def test_the_history_route_bounds_and_checks_accesses(conn):
    app = create_app()
    use_connection(app, conn)
    client = TestClient(app)
    memory_id = seed(conn, "User likes tea.")

    assert client.get(f"/memories/{memory_id}/history").json()["more_accesses"] is False
    assert client.get(f"/memories/{memory_id}/history?accesses=0").status_code == 200
    assert client.get(f"/memories/{memory_id}/history?accesses=501").status_code == 422
