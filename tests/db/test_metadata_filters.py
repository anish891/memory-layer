"""`where` on /memories/search, against real Postgres JSONB."""

import json

import pytest
from fakes import HashingEmbedder, use_connection
from fastapi.testclient import TestClient
from seeding import seed

from memory_layer.main import create_app
from memory_layer.routes.memories import get_embedder

TICKETS = {
    "open-high": {"status": "open", "priority": 3, "due_at": "2026-12-10", "tags": ["vip"]},
    "open-low": {"status": "open", "priority": 1, "due_at": "2027-01-05"},
    "closed": {"status": "closed", "priority": 2, "customer": {"tier": "gold"}},
    "odd-priority": {"status": "open", "priority": "high", "note": "Call back VIP"},
    "bare": {},
}


@pytest.fixture
def client(conn):
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    for name, metadata in TICKETS.items():
        memory_id = seed(conn, f"Ticket {name}.")
        conn.execute(
            "UPDATE memories SET metadata = %s::jsonb WHERE id = %s",
            (json.dumps(metadata), memory_id),
        )
    return TestClient(app)


def names(client, where, query=None):
    body = {"user_id": "asha", "where": where, "k": 50}
    if query:
        body["query"] = query
    response = client.post("/memories/search", json=body)
    assert response.status_code == 200, response.text
    return sorted(
        hit["memory"]["text"].removeprefix("Ticket ").rstrip(".") for hit in response.json()["hits"]
    )


@pytest.mark.parametrize(
    ("where", "expected"),
    [
        ({"status": "open"}, ["odd-priority", "open-high", "open-low"]),
        ({"status": {"ne": "open"}}, ["bare", "closed"]),  # ne includes a missing key
        ({"priority": {"gte": 2}}, ["closed", "open-high"]),  # "high" is a string: skipped
        ({"priority": {"gt": "a"}}, ["odd-priority"]),  # strings compare with strings
        ({"priority": {"in": [1, 3]}}, ["open-high", "open-low"]),
        ({"priority": {"nin": [1, 3]}}, ["bare", "closed", "odd-priority"]),
        ({"due_at": {"lt": "2027-01-01"}}, ["open-high"]),  # ISO dates as strings
        ({"due_at": {"gte": "2026-12-01", "lte": "2027-12-31"}}, ["open-high", "open-low"]),
        ({"tags": {"contains": "vip"}}, ["open-high"]),  # array element
        ({"note": {"contains": "VIP"}}, ["odd-priority"]),  # substring
        ({"note": {"icontains": "vip"}}, ["odd-priority"]),
        ({"customer.tier": "gold"}, ["closed"]),  # dotted path
        ({"due_at": {"exists": False}}, ["bare", "closed", "odd-priority"]),
        ({"or": [{"status": "closed"}, {"priority": 1}]}, ["closed", "open-low"]),
        ({"status": "open", "not": {"priority": {"gte": 2}}}, ["odd-priority", "open-low"]),
        (
            {"and": [{"status": "open"}, {"or": [{"tags": {"exists": True}}, {"priority": 1}]}]},
            ["open-high", "open-low"],
        ),
    ],
)
def test_listing_with_where(client, where, expected):
    assert names(client, where) == expected


def test_ranked_search_applies_where_too(client):
    assert names(client, {"status": "closed"}, query="ticket") == ["closed"]


def test_where_and_metadata_combine(client):
    body = {"user_id": "asha", "metadata": {"status": "open"}, "where": {"priority": {"lt": 2}}}
    hits = client.post("/memories/search", json=body).json()["hits"]
    assert [hit["memory"]["text"] for hit in hits] == ["Ticket open-low."]


def test_batch_search_takes_where(client):
    response = client.post(
        "/memories/batch-search",
        json={
            "queries": [{"name": "due", "user_id": "asha", "where": {"due_at": {"exists": True}}}]
        },
    )
    assert response.status_code == 200
    assert len(response.json()["results"]["due"]["hits"]) == 2


@pytest.mark.parametrize(
    "where", [{"priority": {"like": "%"}}, {"or": []}, {"priority": {"gt": [1]}}]
)
def test_invalid_where_is_a_422_naming_the_problem(client, where):
    response = client.post("/memories/search", json={"user_id": "asha", "where": where})
    assert response.status_code == 422
    assert "where:" in response.text


def test_hostile_keys_are_just_keys(client, conn):
    hostile = {"x' OR 1=1 --": "y", "status": {"in": ["open'); DROP TABLE memories; --"]}}
    assert names(client, hostile) == []
    assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == len(TICKETS)
