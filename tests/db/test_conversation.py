"""GET /scopes/{user_id}/turns (the conversation as kept, for the console), and how
add dates the messages it extracts from."""

from datetime import datetime

from test_screening_gaps import CARD, NEW, bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.memory.models import ExtractedFact, Extraction


def add(api, headers, user_id, messages):
    response = api.post(
        "/memories/add", json={"user_id": user_id, "messages": messages}, headers=headers
    )
    assert response.status_code == 200, response.text


def turns(api, headers, user_id="acme:asha", **params):
    return api.get(f"/scopes/{user_id}/turns", params=params, headers=headers)


def test_turns_come_oldest_first_screened_and_linked_to_their_memories(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(text="Asha lives in Pune.", confidence=0.9, source_message_id="m1"),
                ExtractedFact(text="Asha pays by card.", confidence=0.9, source_message_id="m2"),
            ]
        ),
        NEW,
        NEW,
    )
    add(
        client,
        admin,
        "acme:asha",
        [
            {"id": "m1", "role": "user", "content": "I live in Pune."},
            {"id": "m2", "role": "user", "content": f"Charge my card {CARD}."},
            {"id": "m3", "role": "assistant", "content": "Done."},
        ],
    )

    response = turns(client, admin)

    assert response.status_code == 200, response.text
    body = response.json()
    assert [t["message_id"] for t in body["turns"]] == ["m1", "m2", "m3"]
    m1, m2, m3 = body["turns"]
    assert [m["text"] for m in m1["memories"]] == ["Asha lives in Pune."]
    assert [m["text"] for m in m2["memories"]] == ["Asha pays by card."]
    assert m3["memories"] == []
    assert CARD not in m2["content"] and "[payment card ending 1111]" in m2["content"]
    assert m2["sensitivity"] == ["payment_card"]
    assert (body["truncated"], body["withheld"]) == (False, 0)


def test_reading_the_conversation_is_audited(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    llm.queue(Extraction(facts=[]))
    add(client, admin, "acme:asha", [{"id": "m1", "role": "user", "content": "Hello."}])

    turns(client, admin)

    reads = client.get(
        "/audit/entries",
        params={"user_id": "acme:asha", "action": "ACCESS"},
        headers=admin,
    ).json()
    assert [e["reason"] for e in reads] == ["conversation read"]
    assert len(reads[0]["payload"]["turn_ids"]) == 1


def test_a_denying_key_doesnt_get_those_turns_or_their_memories(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    billing = bearer(conn, "billing", prefix="acme:", deny=["health"])
    llm.queue(
        Extraction(
            facts=[ExtractedFact(text="Asha has diabetes.", confidence=0.9, source_message_id="m1")]
        ),
        NEW,
    )
    add(
        client,
        admin,
        "acme:asha",
        [
            {"id": "m1", "role": "user", "content": "I have diabetes."},
            {"id": "m2", "role": "user", "content": "Thanks."},
        ],
    )

    body = turns(client, billing).json()

    assert [t["message_id"] for t in body["turns"]] == ["m2"]
    assert body["withheld"] == 1


def test_limit_keeps_the_newest_and_says_so(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    llm.queue(Extraction(facts=[]))
    add(
        client,
        admin,
        "acme:asha",
        [{"id": f"m{i}", "role": "user", "content": f"Message {i}."} for i in range(3)],
    )

    body = turns(client, admin, limit=2).json()

    assert len(body["turns"]) == 2 and body["truncated"] is True


def test_forgotten_turns_are_gone_and_other_users_are_refused(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    other = bearer(conn, "other", prefix="other:")
    llm.queue(Extraction(facts=[]))
    add(client, admin, "acme:asha", [{"id": "m1", "role": "user", "content": "Hello."}])

    assert turns(client, other).status_code == 403
    forgot = client.post("/scopes/acme:asha/forget", json={"reason": "ticket 1"}, headers=admin)
    assert forgot.status_code == 200, forgot.text
    assert turns(client, admin).json()["turns"] == []


def test_observed_at_dates_an_imported_conversation_for_extraction_only(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    llm.queue(Extraction(facts=[]))

    response = client.post(
        "/memories/add",
        json={
            "user_id": "acme:asha",
            "observed_at": "2023-05-08T13:56:00+05:30",
            "messages": [{"id": "m1", "role": "user", "content": "I got back yesterday."}],
        },
        headers=admin,
    )

    assert response.status_code == 200, response.text
    prompt = llm.calls[0][1]
    assert "[m1] (Monday 2023-05-08 13:56 UTC+05:30) user: I got back yesterday." in prompt
    # What was sent is what's kept: the date was only for extraction.
    assert turns(client, admin).json()["turns"][0]["said_at"] is None


def test_live_messages_without_a_date_are_dated_now(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    llm.queue(Extraction(facts=[]))

    add(client, admin, "acme:asha", [{"id": "m1", "role": "user", "content": "Hi."}])

    today = datetime.now().astimezone().strftime("%A %Y-%m-%d")
    assert f"[m1] ({today} " in llm.calls[0][1]


def test_observed_at_is_refused_with_facts(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")
    fact = {"text": "User lives in Pune.", "confidence": 0.9, "source_message_id": "m1"}

    response = client.post(
        "/memories/add",
        json={"user_id": "acme:asha", "observed_at": "2023-05-08T13:56:00Z", "facts": [fact]},
        headers=admin,
    )

    assert response.status_code == 422
