import uuid

import pytest
from fakes import HashingEmbedder, use_connection
from fastapi.testclient import TestClient
from seeding import seed

from memory_layer.main import create_app
from memory_layer.routes.memories import get_embedder


@pytest.fixture
def client(conn):
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    return TestClient(app)


def test_search_returns_hits_with_breakdown(client, conn):
    memory_id = seed(conn, "User lives in Pune.")

    response = client.post("/memories/search", json={"user_id": "asha", "query": "user lives"})

    assert response.status_code == 200
    body = response.json()
    assert body["hits"][0]["memory"]["id"] == str(memory_id)
    assert set(body["hits"][0]["breakdown"]) == {
        "cosine",
        "recency",
        "confidence",
        "graph",
        "keyword",
        "entity",
        "rerank",
        "score",
    }
    assert body["weights"] == {
        "cosine": 0.45,
        "recency": 0.1,
        "confidence": 0.1,
        "graph": 0.05,
        "keyword": 0.25,
        "entity": 0.05,
        "rerank": 0.0,
    }


def test_search_works_without_an_llm_key(client, conn):
    seed(conn, "User lives in Pune.")

    response = client.post("/memories/search", json={"user_id": "asha", "query": "pune"})

    assert response.status_code == 200


def test_search_needs_a_scope(client):
    response = client.post("/memories/search", json={"query": "anything"})

    assert response.status_code == 422


def test_explain_and_history_endpoints(client, conn):
    memory_id = seed(conn, "User lives in Pune.")

    explained = client.get(f"/memories/{memory_id}/explain")
    hist = client.get(f"/memories/{memory_id}/history")

    assert explained.status_code == 200
    assert explained.json()["memory"]["text"] == "User lives in Pune."
    assert hist.status_code == 200
    assert [v["id"] for v in hist.json()["versions"]] == [str(memory_id)]


@pytest.mark.parametrize("view", ["explain", "history"])
def test_unknown_memory_is_404(client, view):
    response = client.get(f"/memories/{uuid.uuid4()}/{view}")

    assert response.status_code == 404
