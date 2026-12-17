"""Per-project memory for coding agents: inside a project (the X-Memory-Layer-Project
header the hook script sends), the brief and recall show that project's memories and
those in no project, saved prompts are tagged with it, and their facts are compared only
within it, so one repository can't overwrite another's. Only the LLM and the embedding
model are fakes."""

import pytest
from fakes import HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient

from memory_layer.auth import create_key
from memory_layer.config import Settings, get_settings
from memory_layer.main import create_app
from memory_layer.memory.models import (
    Classification,
    ExtractedFact,
    Extraction,
    Message,
    Relation,
    Scope,
)
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.memories import get_embedder, get_memory_writer
from memory_layer.storage.postgres import PostgresSession

_embed = HashingEmbedder()
A, B = "github.com/team/web", "github.com/team/api"


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def client(conn, llm, monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_AUTH_REQUIRED", "true")
    get_settings.cache_clear()
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = lambda: _embed
    app.dependency_overrides[get_memory_writer] = lambda: MemoryWriter(
        llm, _embed, Settings(_env_file=None)
    )
    return TestClient(app)


@pytest.fixture
def token(conn):
    return create_key(
        PostgresSession(conn), name="laptop", role="admin", user_prefix=None, actor="test"
    ).key


def headers(token, project=None):
    sent = {"Authorization": f"Bearer {token}", "X-Memory-Layer-User-Id": "ani"}
    return sent | ({"X-Memory-Layer-Project": project} if project else {})


def put(conn, text, project=None):
    return PostgresSession(conn).memories.insert_memory(
        scope=Scope(user_id="ani"),
        text=text,
        entities=[],
        embedding=_embed.embed([text])[0],
        confidence=0.9,
        metadata={"project": project} if project else None,
    )


@pytest.fixture
def three_kinds(conn):
    put(conn, "User prefers short commit messages.")  # in no project: seen everywhere
    put(conn, "The web app is deployed on Vercel.", A)
    put(conn, "The api runs on Fly.io.", B)


def context(response):
    assert response.status_code == 200, response.text
    return response.json()["hookSpecificOutput"]["additionalContext"]


def test_the_brief_in_a_project_leaves_other_projects_out(client, token, three_kinds):
    text = context(client.post("/hooks/session-start", json={}, headers=headers(token, A)))

    assert f"Project: {A}" in text
    assert "short commit messages" in text
    assert "Vercel" in text
    assert "Fly.io" not in text


def test_without_a_project_the_brief_shows_everything(client, token, three_kinds):
    text = context(client.post("/hooks/session-start", json={}, headers=headers(token)))

    assert "Project:" not in text
    assert all(word in text for word in ("short commit messages", "Vercel", "Fly.io"))


def test_prompt_recall_in_a_project_leaves_other_projects_out(client, token, three_kinds):
    text = context(
        client.post(
            "/hooks/prompt", json={"prompt": "where is this deployed?"}, headers=headers(token, B)
        )
    )

    assert "Fly.io" in text
    assert "Vercel" not in text


def test_a_saved_prompt_is_tagged_with_its_project(client, conn, llm, token):
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(
                    text="The api uses Postgres.", confidence=0.9, source_message_id="hook-p1"
                )
            ]
        )
    )

    client.post(
        "/hooks/prompt/save",
        json={"prompt": "the api uses postgres", "prompt_id": "p1"},
        headers=headers(token, B),
    )

    rows = conn.execute("SELECT text, metadata FROM memories WHERE user_id = 'ani'").fetchall()
    assert rows == [("The api uses Postgres.", {"project": B})]


# --- reconciliation stays inside the project -------------------------------------------


def writer(llm):
    return MemoryWriter(llm, _embed, Settings(_env_file=None))


def learn(session, llm, text, project, message_id):
    llm.queue(
        Extraction(facts=[ExtractedFact(text=text, confidence=0.9, source_message_id=message_id)])
    )
    message = Message(id=message_id, role="user", content=text)
    return writer(llm).add(
        session, [message], Scope(user_id="ani"), actor="test", metadata={"project": project}
    )


def test_another_projects_fact_is_never_compared_or_replaced(session, llm, conn):
    learn(session, llm, "User uses pnpm.", A, "m1")

    result = learn(session, llm, "User uses npm.", B, "m2")

    assert [c.relation for c in result.changes] == [Relation.NEW]
    assert llm.calls_for(Classification) == 0  # nothing from project A was a candidate
    rows = conn.execute(
        "SELECT text, status, metadata->>'project' FROM memories ORDER BY created_at"
    ).fetchall()
    assert rows == [("User uses pnpm.", "active", A), ("User uses npm.", "active", B)]


def test_the_same_projects_fact_is_compared_with_it(session, llm, conn):
    first = learn(session, llm, "User uses pnpm.", A, "m1").changes[0].memory_id
    llm.queue(
        Classification(relation=Relation.CONTRADICTS, target_memory_id=first, reason="switched")
    )

    result = learn(session, llm, "User uses npm.", A, "m2")

    assert llm.calls_for(Classification) == 1
    assert result.changes[0].relation == Relation.CONTRADICTS
    status = conn.execute("SELECT status FROM memories WHERE id = %s", (first,)).fetchone()[0]
    assert status == "conflicted"  # equal confidences: held for the user to settle


def test_a_fact_in_no_project_is_compared_with_every_project(session, llm):
    learn(session, llm, "User uses pnpm.", A, "m1")
    llm.queue(
        Extraction(
            facts=[ExtractedFact(text="User uses npm.", confidence=0.9, source_message_id="m2")]
        )
    )
    llm.queue(Classification(relation=Relation.NEW, reason="different"))

    writer(llm).add(
        session,
        [Message(id="m2", role="user", content="User uses npm.")],
        Scope(user_id="ani"),
        actor="test",
    )

    assert llm.calls_for(Classification) == 1


# --- the API: add, search and prefetch take a project ----------------------------------


def as_key(token):
    return {"Authorization": f"Bearer {token}"}


def test_add_with_a_project_tags_the_facts_and_compares_within_it(client, conn, llm, token):
    put(conn, "User uses pnpm.", A)
    llm.queue(
        Extraction(
            facts=[ExtractedFact(text="User uses npm.", confidence=0.9, source_message_id="m1")]
        )
    )

    response = client.post(
        "/memories/add",
        json={
            "user_id": "ani",
            "project": B,
            "messages": [{"id": "m1", "role": "user", "content": "we use npm"}],
        },
        headers=as_key(token),
    )

    assert response.status_code == 200, response.text
    assert llm.calls_for(Classification) == 0  # project A's fact was never a candidate
    rows = conn.execute("SELECT text, metadata->>'project' FROM memories ORDER BY created_at")
    assert rows.fetchall() == [("User uses pnpm.", A), ("User uses npm.", B)]


def test_client_facts_take_the_project_unless_they_name_their_own(client, conn, token):
    fact = {"confidence": 0.9, "source_message_id": "m1", "reconcile": False}
    response = client.post(
        "/memories/add",
        json={"user_id": "ani", "project": B, "facts": [fact | {"text": "The api uses Go."}]},
        headers=as_key(token),
    )
    assert response.status_code == 200, response.text
    assert conn.execute("SELECT metadata->>'project' FROM memories").fetchone()[0] == B

    clash = fact | {"text": "x", "metadata": {"project": A}}
    response = client.post(
        "/memories/add",
        json={"user_id": "ani", "project": B, "facts": [clash]},
        headers=as_key(token),
    )
    assert response.status_code == 422


def test_search_and_prefetch_take_a_project(client, token, three_kinds):
    found = client.post(
        "/memories/search",
        json={"user_id": "ani", "query": "where is it deployed", "project": A},
        headers=as_key(token),
    ).json()
    texts = {hit["memory"]["text"] for hit in found["hits"]}
    assert "The web app is deployed on Vercel." in texts
    assert "The api runs on Fly.io." not in texts

    brief = client.get("/scopes/ani/prefetch", params={"project": B}, headers=as_key(token)).json()
    facts = {item["text"] for item in brief["recent_facts"]}
    assert facts == {"User prefers short commit messages.", "The api runs on Fly.io."}


def test_a_project_and_a_where_both_apply(client, conn, token):
    put(conn, "Web: tracked task one.", A)
    conn.execute(
        "UPDATE memories SET metadata = metadata || '{\"priority\": 2}' WHERE text LIKE 'Web:%'"
    )
    put(conn, "Web: an ordinary fact.", A)
    put(conn, "Api: tracked task.", B)
    conn.execute(
        "UPDATE memories SET metadata = metadata || '{\"priority\": 2}' WHERE text LIKE 'Api:%'"
    )

    found = client.post(
        "/memories/search",
        json={"user_id": "ani", "project": A, "where": {"priority": {"gte": 2}}},
        headers=as_key(token),
    ).json()

    assert [hit["memory"]["text"] for hit in found["hits"]] == ["Web: tracked task one."]
