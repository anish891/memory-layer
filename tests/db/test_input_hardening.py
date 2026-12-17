"""Input the database can't store, user ids with slashes, and size caps (an earlier audit
BUG-001, BUG-002, SEC-002, SEC-004)."""

import pytest
from fakes import HashingEmbedder, use_connection
from fastapi.testclient import TestClient
from seeding import seed

from memory_layer.main import create_app
from memory_layer.memory.models import Scope
from memory_layer.routes.memories import get_embedder, get_memory_writer


@pytest.fixture
def app(conn):
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    return app


class NoWrites:
    """Stands in for the LLM writer: any write that reaches it fails the test."""

    def add(self, *args, **kwargs):
        raise AssertionError("a request that must be refused reached the writer")

    add_facts = add


@pytest.fixture
def client(app):
    app.dependency_overrides[get_memory_writer] = NoWrites
    return TestClient(app, raise_server_exceptions=False)


# --- BUG-001: NUL characters and out-of-range numbers are 422, not 500 ----------------


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("POST", "/memories/search", {"json": {"user_id": "a\x00b"}}),
        ("POST", "/memories/search", {"json": {"user_id": "a", "query": "x\x00y"}}),
        ("GET", "/scopes/a%00b/prefetch", {}),
        ("GET", "/scopes/a%00b/turns", {}),
        ("POST", "/scopes/a%00b/forget", {"json": {"reason": "test"}}),
        ("GET", "/scopes", {"params": {"contains": "a\x00"}}),
        ("GET", "/audit/entries", {"params": {"user_id": "a\x00"}}),
        ("GET", "/audit/entries", {"params": {"user_id": "a", "action": "A\x00"}}),
        ("POST", "/audit/events", {"json": {"action": "APP_X", "actor": "a", "user_id": "a\x00"}}),
        ("GET", "/audit/entries", {"params": {"user_id": "a", "after_seq": 2**70}}),
        ("GET", "/audit/verify", {"params": {"since_seq": 2**70, "since_hash": "0" * 64}}),
    ],
)
def test_values_the_database_cannot_hold_are_a_422(client, method, path, kwargs):
    response = client.request(method, path, **kwargs)

    assert response.status_code == 422, response.text


def test_nul_in_a_message_is_refused_before_the_llm_is_called(client):
    response = client.post(
        "/memories/add",
        json={"user_id": "asha", "messages": [{"role": "user", "content": "hi\x00there"}]},
    )

    assert response.status_code == 422


def test_nul_in_a_client_fact_is_a_422(client):
    fact = {"text": "x\x00y", "kind": "fact", "confidence": 0.9, "source_message_id": "m1"}

    response = client.post("/memories/add", json={"user_id": "asha", "facts": [fact]})

    assert response.status_code == 422


# --- BUG-002: user ids with a slash reach every /scopes/{user_id} route ---------------


def test_a_user_id_with_a_slash_can_be_read_and_forgotten(client, conn):
    seed(conn, "Likes tea.", scope=Scope(user_id="acme/123"))

    prefetch = client.get("/scopes/acme%2F123/prefetch")
    turns = client.get("/scopes/acme%2F123/turns")
    forget = client.post("/scopes/acme%2F123/forget", json={"reason": "erasure request"})

    assert prefetch.status_code == 200
    assert [m["text"] for m in prefetch.json()["recent_facts"]] == ["Likes tea."]
    assert turns.status_code == 200
    assert forget.status_code == 200
    assert forget.json()["memories_forgotten"] == 1


def test_routes_still_tell_a_user_id_from_the_route_suffix(client, conn):
    # "a/profile" is a user id; /scopes/a/profile/refresh is still the refresh route
    # for user "a", not a profile read for "a/profile/refresh".
    seed(conn, "Likes tea.", scope=Scope(user_id="team/profile"))

    response = client.get("/scopes/team%2Fprofile/prefetch")

    assert response.status_code == 200
    assert [m["text"] for m in response.json()["recent_facts"]] == ["Likes tea."]


def test_an_empty_user_id_in_the_path_is_refused(client):
    assert client.post("/scopes//forget", json={"reason": "x"}).status_code in (404, 422)


def test_agent_key_prefix_still_applies_to_slashed_ids(app, conn):
    from memory_layer.auth import Principal
    from memory_layer.db import get_principal

    seed(conn, "Likes tea.", scope=Scope(user_id="other/1"))
    app.dependency_overrides[get_principal] = lambda: Principal(
        name="agent", role="agent", user_prefix="acme/"
    )
    client = TestClient(app)

    response = client.post("/scopes/other%2F1/forget", json={"reason": "x"})

    assert response.status_code == 403


# --- SEC-002 / SEC-004: sizes ---------------------------------------------------------


def test_search_query_length_is_capped(client):
    response = client.post("/memories/search", json={"user_id": "a", "query": "w" * 20_001})

    assert response.status_code == 422


def test_scope_ids_are_capped(client):
    response = client.post("/memories/search", json={"user_id": "u" * 201})

    assert response.status_code == 422


def test_fact_metadata_size_is_capped(client):
    fact = {
        "text": "big",
        "kind": "fact",
        "confidence": 0.9,
        "source_message_id": "m1",
        "metadata": {"x": "y" * 70_000},
    }

    response = client.post("/memories/add", json={"user_id": "asha", "facts": [fact]})

    assert response.status_code == 422


def test_patch_metadata_size_is_capped(client, conn):
    memory_id = seed(conn, "Likes tea.")

    response = client.patch(f"/memories/{memory_id}", json={"metadata": {"x": "y" * 70_000}})

    assert response.status_code == 422
