"""Sensitive-data screening through the API: what reaches the LLM, what is stored,
what the audit log says, and how searches filter on the labels."""

import pytest
from fakes import HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient

from memory_layer.config import Settings
from memory_layer.main import create_app
from memory_layer.memory.models import Classification, ExtractedFact, Extraction, Relation
from memory_layer.memory.sensitive import SensitiveDataPolicy, verhoeff_check_digit
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.memories import get_memory_writer

CARD = "4111 1111 1111 1111"
NEW = Classification(relation=Relation.NEW, reason="unrelated")


@pytest.fixture
def llm():
    return ScriptedLLM()


def make_client(conn, llm, **policy):
    settings = Settings(_env_file=None, sensitive_data=SensitiveDataPolicy(**policy))
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_memory_writer] = lambda: MemoryWriter(
        llm, HashingEmbedder(), settings
    )
    return TestClient(app)


def add(client, content, *, mid="m1"):
    body = {"user_id": "asha", "messages": [{"id": mid, "role": "user", "content": content}]}
    response = client.post("/memories/add", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def stored(conn):
    rows = conn.execute(
        "SELECT text, sensitivity FROM memories WHERE user_id = 'asha' ORDER BY created_at"
    ).fetchall()
    return [(text, list(labels)) for text, labels in rows]


def database_holds(conn, needle):
    """Whether the value survives anywhere: memories, turns, provenance."""
    return conn.execute(
        """
        SELECT exists(SELECT 1 FROM memories WHERE text LIKE %(n)s OR metadata::text LIKE %(n)s)
            OR exists(SELECT 1 FROM turns WHERE content LIKE %(n)s)
            OR exists(SELECT 1 FROM provenance WHERE source_excerpt LIKE %(n)s
                      OR extra::text LIKE %(n)s)
        """,
        {"n": f"%{needle}%"},
    ).fetchone()[0]


def screen_entries(conn):
    return conn.execute(
        "SELECT payload_json FROM audit_log WHERE action = 'SCREEN' ORDER BY seq"
    ).fetchall()


def test_a_card_never_reaches_the_llm_turns_or_memories(conn, llm):
    client = make_client(conn, llm)
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(
                    text="Asha pays with the card [payment card ending 1111].",
                    confidence=0.9,
                    source_message_id="m1",
                )
            ]
        )
    )

    add(client, f"Charge my card {CARD} please.")

    sent = llm.calls[0][1]
    assert CARD not in sent and "[payment card ending 1111]" in sent
    assert not database_holds(conn, "4111 1111")
    assert stored(conn) == [
        ("Asha pays with the card [payment card ending 1111].", ["payment_card"])
    ]
    [(payload,)] = screen_entries(conn)
    assert payload["values_removed"] == {"payment_card": 1}
    assert payload["source_message_ids"] == ["m1"]
    assert "4111" not in str(payload)


def test_health_details_are_kept_and_labelled_on_the_fact_only(conn, llm):
    client = make_client(conn, llm)
    llm.queue(
        NEW,
        Extraction(
            facts=[
                ExtractedFact(text="Asha has diabetes.", confidence=0.9, source_message_id="m1"),
                ExtractedFact(text="Asha lives in Pune.", confidence=0.9, source_message_id="m1"),
            ]
        ),
    )

    add(client, "I have diabetes and I live in Pune.")

    assert sorted(stored(conn)) == [("Asha has diabetes.", ["health"]), ("Asha lives in Pune.", [])]
    assert screen_entries(conn) == []  # nothing was removed


def test_blocked_health_is_never_sent_or_stored(conn, llm):
    client = make_client(conn, llm, health="block")
    llm.queue(Extraction(facts=[]))

    body = add(client, "I was diagnosed with HIV last month.")

    assert "HIV" not in llm.calls[0][1]
    assert not database_holds(conn, "HIV")
    assert body["changes"] == []
    [(payload,)] = screen_entries(conn)
    assert payload["values_removed"] == {"health": 1}


def test_client_facts_with_a_blocked_value_are_refused_and_counted(conn, llm):
    client = make_client(conn, llm, aadhaar="block")
    llm.queue(NEW)
    number = "23412341234" + verhoeff_check_digit("23412341234")
    body = {
        "user_id": "asha",
        "facts": [
            {"text": f"Asha's Aadhaar is {number}.", "confidence": 0.9, "source_message_id": "c1"},
            {
                "text": "Asha lives in Pune.",
                "confidence": 0.9,
                "source_message_id": "c2",
                # The excerpt is cut, not used for labels; the metadata labels it.
                "source_excerpt": f"Pune. Aadhaar {number}",
                "metadata": {"pan": "ABCPE1234F"},
            },
        ],
    }

    response = client.post("/memories/add", json=body).json()

    assert response["facts_extracted"] == 2 and len(response["changes"]) == 1
    assert stored(conn) == [("Asha lives in Pune.", ["pan"])]
    assert not database_holds(conn, number)
    assert not database_holds(conn, "ABCPE1234F")
    [(payload,)] = screen_entries(conn)
    assert payload["facts_refused"] == {"aadhaar": 1}
    assert payload["values_removed"] == {"aadhaar": 2, "pan": 1}


def test_searches_filter_on_labels_and_the_add_entry_records_them(conn, llm):
    client = make_client(conn, llm)
    llm.queue(
        NEW,
        Extraction(
            facts=[
                ExtractedFact(
                    text="Asha is allergic to peanuts.", confidence=0.9, source_message_id="m1"
                ),
                ExtractedFact(text="Asha likes jazz.", confidence=0.9, source_message_id="m1"),
            ]
        ),
    )
    add(client, "I'm allergic to peanuts. I like jazz.")

    def texts(**filters):
        body = {"user_id": "asha", **filters}
        return sorted(
            h["memory"]["text"] for h in client.post("/memories/search", json=body).json()["hits"]
        )

    assert texts(exclude_sensitivity=["health"]) == ["Asha likes jazz."]
    assert texts(sensitivity=["health"]) == ["Asha is allergic to peanuts."]
    hit = client.post(
        "/memories/search", json={"user_id": "asha", "sensitivity": ["health"]}
    ).json()
    assert hit["hits"][0]["memory"]["sensitivity"] == ["health"]
    labelled = conn.execute(
        "SELECT payload_json->'sensitivity' FROM audit_log "
        "WHERE action = 'ADD' AND payload_json ? 'sensitivity'"
    ).fetchall()
    assert labelled == [(["health"],)]
    bad = client.post("/memories/search", json={"user_id": "asha", "sensitivity": ["ssn"]})
    assert bad.status_code == 422


def test_forget_clears_the_labels(conn, llm):
    client = make_client(conn, llm)
    llm.queue(
        Extraction(
            facts=[ExtractedFact(text="Asha is pregnant.", confidence=0.9, source_message_id="m1")]
        )
    )
    add(client, "I'm pregnant.")

    client.post("/scopes/asha/forget", json={"reason": "erasure request"})

    assert conn.execute("SELECT sensitivity FROM memories WHERE user_id = 'asha'").fetchall() == [
        ([],)
    ]


def test_turned_off_it_changes_nothing(conn, llm):
    client = make_client(conn, llm, payment_card="off", aadhaar="off", pan="off", health="off")
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(
                    text=f"Asha's card is {CARD}.", confidence=0.9, source_message_id="m1"
                )
            ]
        )
    )

    add(client, f"card {CARD}")

    assert CARD in llm.calls[0][1]
    assert stored(conn) == [(f"Asha's card is {CARD}.", [])]
    assert screen_entries(conn) == []


def test_a_paraphrased_placeholder_still_gets_its_label(conn, llm):
    # Real models rewrite "[payment card ending 1111]" as prose; the fact still cites the
    # message the card was cut from, and talks about a card.
    client = make_client(conn, llm)
    llm.queue(
        NEW,
        NEW,
        Extraction(
            facts=[
                ExtractedFact(
                    text="User has a payment card ending in 1111.",
                    confidence=0.9,
                    source_message_id="m1",
                ),
                ExtractedFact(text="User moved to Indore.", confidence=0.9, source_message_id="m1"),
                ExtractedFact(
                    text="User's PAN is on file.", confidence=0.9, source_message_id="m1"
                ),
            ]
        ),
    )

    add(client, f"Charge my card {CARD}. I moved to Indore.")

    assert sorted(stored(conn)) == [
        ("User has a payment card ending in 1111.", ["payment_card"]),
        ("User moved to Indore.", []),
        ("User's PAN is on file.", []),  # no PAN was cut from this message
    ]
