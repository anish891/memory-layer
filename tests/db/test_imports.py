"""POST /imports: what other systems know about a person, through the normal write path,
one source version at a time, and undone source by source."""

from test_screening_gaps import NEW, bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.memory.imports import PART_CHARS, document_parts
from memory_layer.memory.models import ExtractedFact, Extraction

THREAD = "gmail:3f2a9c:18c1"


def thread(*messages, version="100", user_id="acme:asha"):
    return {
        "user_id": user_id,
        "source_id": THREAD,
        "kind": "gmail",
        "version": version,
        "messages": [
            {"id": mid, "role": role, "content": text, "timestamp": "2023-03-14 10:30 +05:30"}
            for mid, role, text in messages
        ],
    }


FIRST = ("g1", "user", "I've moved to Bengaluru, please update my address.")
REPLY = ("g2", "assistant", "Done, we'll send the invoice by Friday.")
LATER = ("g3", "user", "Also my plan should be Pro from next month.")


def facts(*pairs):
    return Extraction(
        facts=[ExtractedFact(text=t, confidence=0.9, source_message_id=m) for t, m in pairs]
    )


def post(api, headers, body):
    return api.post("/imports", json=body, headers=headers)


def memories(api, headers, **extra):
    body = {"user_id": "acme:asha", "include_unconfirmed": True, "k": 50, **extra}
    hits = api.post("/memories/search", json=body, headers=headers).json()["hits"]
    return {h["memory"]["text"]: h["memory"]["status"] for h in hits}


def test_a_thread_is_imported_through_the_write_path_and_audited(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    llm.queue(facts(("User lives in Bengaluru.", f"{THREAD}#g1")))

    body = post(client, admin, thread(FIRST, REPLY)).json()

    assert body["status"] == "imported" and body["new_messages"] == 2
    assert memories(client, admin) == {"User lives in Bengaluru.": "active"}
    sources = conn.execute("SELECT source_message_id FROM provenance").fetchall()
    assert sources == [(f"{THREAD}#g1",)]
    listed = client.get("/imports", params={"user_id": "acme:asha"}, headers=admin).json()
    assert [(i["source_id"], i["version"], i["facts_extracted"]) for i in listed] == [
        (THREAD, "100", 1)
    ]
    payload = conn.execute("SELECT payload_json FROM audit_log WHERE action = 'IMPORT'").fetchone()[
        0
    ]
    assert payload["kind"] == "gmail" and payload["messages"] == 2


def test_the_same_version_again_is_skipped_without_the_llm(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    llm.queue(facts(("User lives in Bengaluru.", f"{THREAD}#g1")))
    first = post(client, admin, thread(FIRST)).json()

    again = post(client, admin, thread(FIRST)).json()

    assert again == {**again, "status": "unchanged", "import_id": first["import_id"]}
    assert len(llm.calls) == 1


def test_a_new_version_extracts_only_the_new_messages(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    llm.queue(facts(("User lives in Bengaluru.", f"{THREAD}#g1")))
    post(client, admin, thread(FIRST, REPLY))
    llm.queue(facts(("User's plan will be Pro.", f"{THREAD}#g3")), NEW)

    body = post(client, admin, thread(FIRST, REPLY, LATER, version="140")).json()

    assert body["status"] == "imported" and body["new_messages"] == 1
    prompt = llm.calls[-2][1]  # the extraction call, before the classifier's
    assert "Pro from next month" in prompt and "Bengaluru" not in prompt


def test_a_version_with_nothing_new_is_recorded_without_the_llm(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    llm.queue(facts())
    post(client, admin, thread(FIRST))

    body = post(client, admin, thread(FIRST, version="101")).json()

    assert body["status"] == "nothing_new" and len(llm.calls) == 1


def test_a_document_is_external_so_its_facts_wait_for_confirmation(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    llm.queue(facts(("User's account manager is Ravi.", "notes:7#part1")))
    doc = {
        "user_id": "acme:asha",
        "source_id": "notes:7",
        "kind": "notion",
        "version": "2023-03-14T10:00",
        "document": "Account notes.\n\nAccount manager: Ravi.",
    }

    assert post(client, admin, doc).status_code == 200

    assert memories(client, admin) == {"User's account manager is Ravi.": "unconfirmed"}


def test_reverting_a_source_undoes_what_it_taught_and_allows_a_reimport(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    llm.queue(facts(("User lives in Bengaluru.", f"{THREAD}#g1")))
    post(client, admin, thread(FIRST))
    undo = {"user_id": "acme:asha", "source_id": THREAD, "reason": "ticket 9"}

    dry = client.post("/imports/revert", json=undo, headers=admin).json()
    assert dry["dry_run"] is True and memories(client, admin) == {
        "User lives in Bengaluru.": "active"
    }
    done = client.post("/imports/revert", json={**undo, "dry_run": False}, headers=admin)

    assert done.status_code == 200 and len(done.json()["reverted"]) == 1
    assert memories(client, admin) == {}
    listed = client.get("/imports", params={"user_id": "acme:asha"}, headers=admin).json()
    assert listed[0]["reverted_at"] is not None
    assert client.post("/imports/revert", json=undo, headers=admin).status_code == 404
    llm.queue(facts())
    assert post(client, admin, thread(FIRST)).json()["status"] == "imported"


def test_keys_are_limited_to_their_users_and_forget_removes_imports(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    other = bearer(conn, "other", prefix="other:")
    llm.queue(facts())

    assert post(client, other, thread(FIRST)).status_code == 403
    post(client, admin, thread(FIRST))
    client.post("/scopes/acme:asha/forget", json={"reason": "ticket 1"}, headers=admin)

    assert client.get("/imports", params={"user_id": "acme:asha"}, headers=admin).json() == []


def test_a_forgotten_users_messages_stay_forgotten_when_the_thread_comes_back(
    client,  # noqa: F811
    conn,
    llm,  # noqa: F811
):
    # The Gmail case: a person asks to be forgotten, replies to the thread (which gives
    # it a new historyId), and the next sync sends the whole thread again.
    admin = bearer(conn, "ops")
    llm.queue(facts(("User lives in Bengaluru.", f"{THREAD}#g1")))
    post(client, admin, thread(FIRST, REPLY))
    forgot = client.post("/scopes/acme:asha/forget", json={"reason": "ticket 1"}, headers=admin)
    assert forgot.status_code == 200
    llm.queue(facts(("User's plan will be Pro.", f"{THREAD}#g3")))

    body = post(client, admin, thread(FIRST, REPLY, LATER, version="140")).json()

    assert body["status"] == "imported"
    assert (body["new_messages"], body["forgotten_messages"]) == (1, 2)
    prompt = llm.calls[-1][1]
    assert "Pro from next month" in prompt and "Bengaluru" not in prompt
    assert memories(client, admin) == {"User's plan will be Pro.": "active"}
    turns = conn.execute(
        "SELECT message_id FROM turns WHERE user_id = 'acme:asha' AND forgotten_at IS NULL"
    ).fetchall()
    assert turns == [(f"{THREAD}#g3",)]
    # Only hashes are kept: no user id or message id in clear.
    kept = [row[0] for row in conn.execute("SELECT message_hash FROM forgotten_import_messages")]
    assert len(kept) == 2 and not any("asha" in h or "g1" in h for h in kept)


def test_only_the_forgotten_users_messages_are_skipped(client, conn, llm):  # noqa: F811
    # The same thread for another person is that person's, not forgotten.
    admin = bearer(conn, "ops")
    llm.queue(facts(), facts())
    post(client, admin, thread(FIRST))
    client.post("/scopes/acme:asha/forget", json={"reason": "ticket 1"}, headers=admin)

    body = post(client, admin, thread(FIRST, user_id="acme:ravi")).json()

    assert (body["new_messages"], body["forgotten_messages"]) == (1, 0)


def test_bad_requests_are_refused(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")
    no_id = thread(FIRST)
    del no_id["messages"][0]["id"]
    email_id = {**thread(FIRST), "source_id": "gmail:asha@example.com:1"}
    both = {**thread(FIRST), "document": "x"}

    for body in (no_id, email_id, both):
        assert post(client, admin, body).status_code == 422
    undo = {"user_id": "acme:asha", "reason": "x"}  # neither source_id nor kind
    assert client.post("/imports/revert", json=undo, headers=admin).status_code == 422


def test_documents_are_cut_at_paragraphs():
    short = "a" * 10
    long = "b" * (PART_CHARS + 5)

    parts = document_parts(f"{short}\n\n{short}\n\n{long}")

    assert parts == [f"{short}\n\n{short}", "b" * PART_CHARS, "b" * 5]
