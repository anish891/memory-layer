"""Forget, checked across the whole schema: a marker goes in through every write path,
the user is forgotten, and every text, JSON and array column of every table is
searched for it. A table or column added later that keeps user text after a forget
fails here without anyone having to remember to extend a per-table test."""

from test_imports import THREAD, facts, post, thread
from test_screening_gaps import NEW, bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.memory.models import (
    Classification,
    ExtractedFact,
    Extraction,
    Observation,
    ProfileDraft,
    ProfileLine,
    Reflection,
    Relation,
)

USER = "acme:zed"
MARK = "zqxmarker"  # appears nowhere but in what this user told us

# Kept on purpose, and documented: the audit log is never edited (it holds ids, counts
# and the reasons callers give, which they are told not to fill with personal data);
# key and migration records hold no user content; forgotten imports keep only hashes.
NOT_ERASED = {"audit_log", "schema_migrations", "api_keys", "forgotten_import_messages"}


def columns(conn):
    return conn.execute(
        """
        SELECT table_name, column_name FROM information_schema.columns
        WHERE table_schema = 'public'
          AND (data_type IN ('text', 'character varying', 'json', 'jsonb', 'ARRAY'))
          AND table_name <> ALL(%s)
        ORDER BY 1, 2
        """,
        (sorted(NOT_ERASED),),
    ).fetchall()


def holding_the_mark(conn):
    found = []
    for table, column in columns(conn):
        (n,) = conn.execute(
            f'SELECT count(*) FROM "{table}" WHERE "{column}"::text ILIKE %s',
            (f"%{MARK}%",),
        ).fetchone()
        if n:
            found.append(f"{table}.{column}")
    return found


def classify_new(n=6):
    return [Classification(relation=Relation.NEW, reason="new") for _ in range(n)]


def test_forget_leaves_no_user_text_in_any_column(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    send = lambda path, body: client.post(path, json=body, headers=admin)  # noqa: E731

    # A conversation, with the speaker's name as the role.
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(
                    text=f"User's code word is {MARK}.", confidence=0.9, source_message_id="m1"
                )
            ]
        ),
        *classify_new(),
    )
    said = send(
        "/memories/add",
        {
            "user_id": USER,
            "messages": [
                {"id": "m1", "role": f"Zed {MARK}", "content": f"My code word is {MARK}."}
            ],
        },
    )
    assert said.status_code == 200, said.text
    # An application's own facts, with metadata and an excerpt.
    told = send(
        "/memories/add",
        {
            "user_id": USER,
            "facts": [
                {
                    "text": f"User's locker is {MARK}-7.",
                    "confidence": 0.9,
                    "source_message_id": "app:1",
                    "source_excerpt": f"locker {MARK}-7",
                    "metadata": {"note": f"from {MARK}"},
                }
            ],
        },
    )
    assert told.status_code == 200, told.text
    # A document, titled.
    document = send(
        "/documents",
        {
            "user_id": USER,
            "title": f"{MARK} lease",
            "text": f"The {MARK} lease ends in March.",
            "extract_facts": False,
        },
    )
    assert document.status_code == 200, document.text
    # An email thread.
    llm.queue(facts((f"User wrote about {MARK}.", f"{THREAD}#g1")), *classify_new())
    imported = post(client, admin, thread(("g1", "user", f"About {MARK}, thanks."), user_id=USER))
    assert imported.status_code == 200, imported.text
    memory_ids = [
        row[0] for row in conn.execute("SELECT id FROM memories WHERE user_id = %s", (USER,))
    ]
    # A profile and a reflection, both written by the LLM from those memories.
    llm.queue(ProfileDraft(lines=[ProfileLine(text=f"Uses {MARK}.", memory_ids=memory_ids[:1])]))
    assert send(f"/scopes/{USER}/profile/refresh", {}).status_code == 200
    llm.queue(
        Reflection(
            observations=[
                Observation(
                    text=f"User often mentions {MARK}.", confidence=0.9, memory_ids=memory_ids[:2]
                )
            ]
        ),
        *classify_new(),
    )
    assert send(f"/scopes/{USER}/reflect", {}).status_code == 200
    # A coding agent's prompt, saved by the hook.
    llm.queue(Extraction(facts=[]))
    saved = client.post(
        "/hooks/prompt/save",
        json={"prompt": f"remember {MARK} please"},
        headers={**admin, "X-Memory-Layer-User-Id": USER},
    )
    assert saved.status_code == 202, saved.text
    assert len(holding_the_mark(conn)) >= 8  # the marker really went everywhere

    forgot = send(f"/scopes/{USER}/forget", {"reason": "ticket 9"})

    assert forgot.status_code == 200, forgot.text
    assert holding_the_mark(conn) == []
