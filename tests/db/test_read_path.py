"""Listing without a query, metadata filters, and batch search."""

from datetime import date

import pytest
from fakes import HashingEmbedder, use_connection
from fastapi.testclient import TestClient

from memory_layer.config import Settings
from memory_layer.main import create_app
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.models import Scope
from memory_layer.memory.search import MemorySearcher, SearchSpec
from memory_layer.routes.memories import get_embedder
from memory_layer.storage.postgres import PostgresSession

CALLER = Scope(user_id="caller-1")
_embed = HashingEmbedder()


class CountingEmbedder(HashingEmbedder):
    def __init__(self):
        self.calls = []

    def embed(self, texts):
        self.calls.append(list(texts))
        return super().embed(texts)


def put(conn, text, *, kind="fact", metadata=None, due=None, status="active", minutes_ago=0):
    session = PostgresSession(conn)
    memory_id = session.memories.insert_memory(
        scope=CALLER,
        text=text,
        entities=[],
        embedding=_embed.embed([text])[0],
        confidence=0.9,
        kind=kind,
        metadata=metadata,
        due_date=due,
        status=status,
    )
    if minutes_ago:
        conn.execute(
            "UPDATE memories SET created_at = now() - make_interval(mins => %s) WHERE id = %s",
            (minutes_ago, memory_id),
        )
    return memory_id


@pytest.fixture
def searcher():
    return MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))


def texts(result):
    return [hit.memory.text for hit in result.hits]


# --- Listing --------------------------------------------------------------------------


def test_listing_without_a_query_is_newest_first_and_unscored(conn, searcher, session):
    put(conn, "Older fact.", minutes_ago=10)
    put(conn, "Newer fact.", minutes_ago=1)

    result = searcher.search(session, None, CALLER, actor="t")

    assert texts(result) == ["Newer fact.", "Older fact."]
    assert result.ranked is False
    assert all(hit.breakdown is None for hit in result.hits)


def test_listing_by_due_date_uses_metadata_or_due_date(conn, searcher, session):
    put(conn, "Call back.", kind="commitment", metadata={"due_at": "2024-03-20"})
    put(conn, "Send invoice.", kind="commitment", due=date(2024, 3, 18))
    put(conn, "Someday.", kind="commitment")

    result = searcher.search(
        session, None, CALLER, kinds=["commitment"], order_by="due_at", actor="t"
    )

    assert texts(result) == ["Send invoice.", "Call back.", "Someday."]


def test_metadata_filter_matches_by_containment(conn, searcher, session):
    put(conn, "Fan noise.", kind="issue", metadata={"status": "open", "area": "bedroom"})
    put(conn, "AC leak.", kind="issue", metadata={"status": "resolved"})

    listed = searcher.search(session, None, CALLER, metadata={"status": "open"}, actor="t")
    ranked = searcher.search(session, "noise", CALLER, metadata={"status": "open"}, actor="t")

    assert texts(listed) == texts(ranked) == ["Fan noise."]


def test_listings_include_unconfirmed_unless_told_not_to(conn, searcher, session):
    put(conn, "User lives in Andheri.", status="unconfirmed")

    assert texts(searcher.search(session, None, CALLER, actor="t")) == ["User lives in Andheri."]
    assert searcher.search(session, None, CALLER, include_unconfirmed=False, actor="t").hits == []


def test_listing_is_audited_but_not_counted_as_recent_use(conn, searcher, session):
    memory_id = put(conn, "User prefers email.")

    searcher.search(session, None, CALLER, actor="t")

    [(reason, payload)] = conn.execute("SELECT reason, payload_json FROM audit_log").fetchall()
    assert reason == "returned by listing"
    [item] = payload["memories"]
    assert item["listed"] is True and "score" not in item
    assert session.memories.get_memory(memory_id).access_count == 0


# --- Batch ----------------------------------------------------------------------------


def test_batch_embeds_every_query_text_in_one_call(conn, session):
    put(conn, "AC is broken.", kind="issue", metadata={"status": "open"})
    put(conn, "User prefers Hindi.", kind="preference")
    put(conn, "User lives in Powai.", kind="profile")
    embedder = CountingEmbedder()
    searcher = MemorySearcher(embedder, NoGraph(), Settings(_env_file=None))

    results = searcher.batch(
        session,
        {
            "open_issues": SearchSpec(scope=CALLER, kinds=["issue"], metadata={"status": "open"}),
            "profile": SearchSpec(scope=CALLER, kinds=["profile"]),
            "language": SearchSpec(scope=CALLER, query="which language"),
            "address": SearchSpec(scope=CALLER, query="where does the user live", k=1),
        },
        actor="t",
    )

    assert embedder.calls == [["which language", "where does the user live"]]
    assert texts(results["open_issues"]) == ["AC is broken."]
    assert texts(results["profile"]) == ["User lives in Powai."]
    assert results["language"].ranked and texts(results["address"]) == ["User lives in Powai."]


# --- HTTP -----------------------------------------------------------------------------


@pytest.fixture
def client(conn):
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    return TestClient(app)


def test_search_endpoint_lists_without_a_query(client, conn):
    put(conn, "Call back.", kind="commitment", metadata={"due_at": "2024-03-20"})

    body = client.post(
        "/memories/search",
        json={
            "user_id": "caller-1",
            "kinds": ["commitment"],
            "order_by": "due_at",
        },
    ).json()

    assert body["ranked"] is False
    assert body["hits"][0]["breakdown"] is None


def test_batch_search_endpoint(client, conn):
    put(conn, "AC is broken.", kind="issue")

    body = client.post(
        "/memories/batch-search",
        json={
            "queries": [
                {"name": "issues", "user_id": "caller-1", "kinds": ["issue"]},
                {"name": "anything", "user_id": "caller-1", "query": "broken"},
            ]
        },
    ).json()

    assert set(body["results"]) == {"issues", "anything"}
    assert body["results"]["issues"]["hits"][0]["memory"]["text"] == "AC is broken."


@pytest.mark.parametrize(
    "queries",
    [
        [{"name": "a", "user_id": "u"}, {"name": "a", "user_id": "u"}],
        [{"name": f"q{i}", "user_id": "u"} for i in range(21)],
        [{"name": "a"}],
    ],
)
def test_batch_search_rejects_bad_requests(client, queries):
    assert client.post("/memories/batch-search", json={"queries": queries}).status_code == 422
