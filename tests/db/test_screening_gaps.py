"""Where sensitive-data labels must reach beyond the memory itself: conversation turns,
observations and profile lines built from labelled memories, keys that may never read a
category, and data stored before screening existed (the rescan command)."""

import pytest
from fakes import HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from memory_layer.auth import create_key
from memory_layer.config import Settings, get_settings
from memory_layer.main import create_app
from memory_layer.memory.models import (
    Classification,
    ExtractedFact,
    Extraction,
    Message,
    ProfileDraft,
    ProfileLine,
    Relation,
    Scope,
)
from memory_layer.memory.sensitive import SensitiveDataPolicy
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.memories import get_embedder, get_memory_writer
from memory_layer.screen import rescan
from memory_layer.storage.postgres import PostgresSession

CARD = "4111 1111 1111 1111"
NEW = Classification(relation=Relation.NEW, reason="unrelated")
_embed = HashingEmbedder()


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def client(conn, llm, monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_AUTH_REQUIRED", "true")
    get_settings.cache_clear()
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    app.dependency_overrides[get_memory_writer] = lambda: MemoryWriter(
        llm, HashingEmbedder(), Settings(_env_file=None)
    )
    return TestClient(app)


def bearer(conn, name, *, prefix=None, deny=(), access=None):
    session = PostgresSession(conn)
    role = "agent" if prefix else "admin"
    key = create_key(
        session,
        name=name,
        role=role,
        user_prefix=prefix,
        actor="test",
        deny_sensitivity=deny,
        access=access,
    ).key
    return {"Authorization": f"Bearer {key}"}


def put(conn, text, user_id="acme:asha", *, labels=(), status="active", excerpt=None):
    session = PostgresSession(conn)
    memory_id = session.memories.insert_memory(
        scope=Scope(user_id=user_id),
        text=text,
        entities=[],
        embedding=_embed.embed([text])[0],
        confidence=0.9,
        status=status,
        sensitivity=labels,
    )
    if excerpt is not None:
        session.memories.insert_provenance(
            memory_id=memory_id,
            source_message_id="m1",
            source_excerpt=excerpt,
            extractor_model="test",
            prompt_version="test",
            relation="NEW",
            relation_reason=None,
        )
    return memory_id


def keep_turn(conn, content, user_id="acme:asha", labels=()):
    session = PostgresSession(conn)
    message = Message(id=f"t{abs(hash(content))}", role="user", content=content)
    session.turns.insert_turns(
        Scope(user_id=user_id), [message], _embed.embed([content]), {message.id: labels}
    )


def search(client, headers, **body):
    response = client.post(
        "/memories/search", json={"user_id": "acme:asha", **body}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


# --- 1. turns -------------------------------------------------------------------------


def test_turns_are_labelled_and_filtered_like_memories(client, conn, llm):
    admin = bearer(conn, "ops")
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(text="Asha lives in Pune.", confidence=0.9, source_message_id="m1")
            ]
        )
    )
    added = client.post(
        "/memories/add",
        json={
            "user_id": "acme:asha",
            "messages": [
                {"id": "m1", "role": "user", "content": "I have diabetes and I live in Pune."}
            ],
        },
        headers=admin,
    )
    assert added.status_code == 200, added.text

    everything = search(client, admin, query="pune diabetes", turns_k=5)
    filtered = search(
        client, admin, query="pune diabetes", turns_k=5, exclude_sensitivity=["health"]
    )

    assert [t["turn"]["sensitivity"] for t in everything["turns"]] == [["health"]]
    assert filtered["turns"] == []
    assert [h["memory"]["text"] for h in filtered["hits"]] == ["Asha lives in Pune."]


# --- 2. observations and profile lines --------------------------------------------------


def test_an_observation_inherits_the_labels_of_what_it_cites(conn, llm, session):
    health = put(conn, "Asha has diabetes.", labels=["health"])
    walks = put(conn, "Asha walks every morning.")
    llm.queue(NEW)
    writer = MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))

    [change] = writer.add_derived(
        session,
        [("Asha keeps a steady daily routine.", 0.7, [health, walks])],
        Scope(user_id="acme:asha"),
        actor="test",
        prompt_version="reflect-test",
    )

    assert session.memories.get_memory(change.memory_id).sensitivity == ["health"]


def test_profile_lines_carry_their_memories_labels_and_denied_keys_dont_see_them(client, conn, llm):
    admin = bearer(conn, "ops")
    billing = bearer(conn, "billing", prefix="acme:", deny=["health"])
    health = put(conn, "Asha has diabetes.", labels=["health"])
    city = put(conn, "Asha lives in Pune.")
    llm.queue(
        ProfileDraft(
            lines=[
                ProfileLine(text="Manages diabetes.", memory_ids=[health]),
                ProfileLine(text="Lives in Pune.", memory_ids=[city]),
                ProfileLine(text=f"Pays with {CARD}.", memory_ids=[city]),
            ]
        )
    )

    refreshed = client.post("/scopes/acme:asha/profile/refresh", headers=admin).json()
    hidden = client.get("/scopes/acme:asha/profile", headers=billing).json()

    assert [(line["text"], line["sensitivity"]) for line in refreshed["lines"]] == [
        ("Manages diabetes.", ["health"]),
        ("Lives in Pune.", []),
        ("Pays with [payment card ending 1111].", ["payment_card"]),
    ]
    assert [line["text"] for line in hidden["lines"]] == [
        "Lives in Pune.",
        "Pays with [payment card ending 1111].",
    ]


# --- 3. keys that may never read a category ---------------------------------------------


def test_a_denying_key_never_sees_the_category_whatever_it_asks(client, conn):
    key = bearer(conn, "billing", prefix="acme:", deny=["health"])
    health = put(conn, "Asha has diabetes.", labels=["health"])
    city = put(conn, "Asha lives in Pune.", excerpt="I have diabetes and I live in Pune.")
    keep_turn(conn, "I have diabetes.", labels=["health"])
    keep_turn(conn, "I live in Pune.")

    plain = search(client, key, query="diabetes pune", turns_k=5)
    asked = search(client, key, sensitivity=["health"])
    batch = client.post(
        "/memories/batch-search",
        json={"queries": [{"name": "all", "user_id": "acme:asha"}]},
        headers=key,
    ).json()

    assert [h["memory"]["id"] for h in plain["hits"]] == [str(city)]
    assert [t["turn"]["content"] for t in plain["turns"]] == ["I live in Pune."]
    assert asked["hits"] == []
    assert [h["memory"]["id"] for h in batch["results"]["all"]["hits"]] == [str(city)]
    for path in (f"/memories/{health}/explain", f"/memories/{health}/history"):
        assert client.get(path, headers=key).status_code == 404
    assert client.post(f"/memories/{health}/reject", json={}, headers=key).status_code == 404
    prefetched = client.get("/scopes/acme:asha/prefetch", headers=key).json()
    assert [i["id"] for i in prefetched["recent_facts"]] == [str(city)]


def test_an_excerpt_mentioning_a_denied_category_is_withheld(client, conn):
    key = bearer(conn, "billing", prefix="acme:", deny=["health"])
    admin = bearer(conn, "ops")
    city = put(conn, "Asha lives in Pune.", excerpt="I have diabetes and I live in Pune.")

    denied = client.get(f"/memories/{city}/explain", headers=key).json()
    full = client.get(f"/memories/{city}/explain", headers=admin).json()

    assert denied["sources"][0]["source_excerpt"] is None
    assert full["sources"][0]["source_excerpt"] == "I have diabetes and I live in Pune."


def test_a_denied_version_drops_out_of_history_and_explain(client, conn, session):
    key = bearer(conn, "billing", prefix="acme:", deny=["health"])
    old = put(conn, "Asha takes insulin.", labels=["health"], status="superseded")
    new = session.memories.insert_memory(
        scope=Scope(user_id="acme:asha"),
        text="Asha changed her medication plan.",
        entities=[],
        embedding=_embed.embed(["x"])[0],
        confidence=0.9,
        version=2,
        previous_version_id=old,
    )

    explained = client.get(f"/memories/{new}/explain", headers=key).json()
    versions = client.get(f"/memories/{new}/history", headers=key).json()["versions"]

    assert explained["previous_version"] is None
    assert [v["id"] for v in versions] == [str(new)]


def test_unknown_categories_are_refused_when_making_a_key(conn, session):
    with pytest.raises(ValueError, match="unknown sensitive-data categories"):
        create_key(
            session, name="x", role="admin", user_prefix=None, actor="t", deny_sensitivity=["helth"]
        )


# --- 4. rescanning what was stored before ------------------------------------------------


def seed_unscreened(conn):
    """What a database written before screening holds: raw values everywhere."""
    memory = put(conn, f"Asha's card is {CARD}.", excerpt=f"My card is {CARD}.")
    health = put(conn, "Asha has asthma.")
    keep_turn(conn, f"My card is {CARD}. I have asthma.")
    conn.execute(
        "INSERT INTO profiles (user_id, version, lines, model, prompt_version, memories_read) "
        "VALUES ('acme:asha', 1, %s, 'm', 'p', 2)",
        (Jsonb([{"text": f"Card {CARD} on file.", "memory_ids": [str(memory)]}]),),
    )
    return memory, health


def stored_raw(conn):
    return conn.execute(
        """
        SELECT exists(SELECT 1 FROM memories WHERE text LIKE '%%4111 1111%%')
            OR exists(SELECT 1 FROM turns WHERE content LIKE '%%4111 1111%%')
            OR exists(SELECT 1 FROM provenance WHERE source_excerpt LIKE '%%4111 1111%%')
            OR exists(SELECT 1 FROM profiles WHERE lines::text LIKE '%%4111 1111%%')
        """
    ).fetchone()[0]


def test_a_dry_run_reports_and_changes_nothing(conn, session):
    seed_unscreened(conn)

    [report] = rescan(session, SensitiveDataPolicy(), None, actor="test", dry_run=True)

    assert len(report.memories_changed) == 2  # the card redacted, the asthma labelled
    assert report.turns_changed == 1 and report.excerpts_changed == 1
    assert report.profile_lines_changed == 1
    assert report.values_removed["payment_card"] == 4
    assert stored_raw(conn)
    assert conn.execute("SELECT count(*) FROM audit_log WHERE action = 'SCREEN'").fetchone()[0] == 0


def test_rescan_redacts_labels_reembeds_and_audits_once_per_user(conn, session):
    memory, health = seed_unscreened(conn)
    before = conn.execute("SELECT embedding FROM memories WHERE id = %s", (memory,)).fetchone()[0]

    rescan(session, SensitiveDataPolicy(), HashingEmbedder(), actor="test")

    assert not stored_raw(conn)
    after = session.memories.get_memory(memory)
    assert after.text == "Asha's card is [payment card ending 1111]."
    assert after.sensitivity == ["payment_card"]
    assert session.memories.get_memory(health).sensitivity == ["health"]
    embedding = conn.execute("SELECT embedding FROM memories WHERE id = %s", (memory,)).fetchone()[
        0
    ]
    assert embedding.to_list() != before.to_list()
    turn_labels = conn.execute("SELECT sensitivity FROM turns").fetchone()[0]
    assert sorted(turn_labels) == ["health", "payment_card"]
    lines = conn.execute("SELECT lines FROM profiles").fetchone()[0]
    assert lines[0]["sensitivity"] == ["payment_card"]
    [(payload,)] = conn.execute(
        "SELECT payload_json FROM audit_log WHERE action = 'SCREEN'"
    ).fetchall()
    assert payload["rescan"] is True and "4111 1111" not in str(payload)
    assert sorted(payload["memory_ids"]) == sorted([str(memory), str(health)])

    again = rescan(session, SensitiveDataPolicy(), HashingEmbedder(), actor="test")
    assert not again[0].changed  # nothing left to do


def test_rescan_leaves_newly_blocked_memories_for_a_person_to_decide(conn, session):
    _, health = seed_unscreened(conn)

    [report] = rescan(session, SensitiveDataPolicy(health="block"), HashingEmbedder(), actor="test")

    assert report.would_refuse == [health]
    assert session.memories.get_memory(health).text == "Asha has asthma."
    assert session.memories.get_memory(health).status == "active"
