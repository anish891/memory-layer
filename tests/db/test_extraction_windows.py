"""Long adds: extraction in windows, turns kept before extraction, a size cap."""

from itertools import pairwise

import pytest
from fakes import HashingEmbedder, ScriptedLLM
from seeding import ASHA
from test_screening_gaps import NEW, bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.config import Settings
from memory_layer.llm.client import LLMError
from memory_layer.memory.models import ExtractedFact, Extraction, Message
from memory_layer.memory.write import MemoryWriter, extraction_windows
from memory_layer.routes.memories import MAX_ADD_CHARS
from memory_layer.storage.postgres import PostgresSession

WINDOW = 2_000  # the smallest allowed, so a few short messages make several windows


def said(n: int, chars: int = 600) -> list[Message]:
    return [
        Message(id=f"m{i}", role="user", content=f"message {i} " + "x" * chars) for i in range(n)
    ]


def fact(text: str, message_id: str) -> ExtractedFact:
    return ExtractedFact(text=text, confidence=0.9, source_message_id=message_id)


# --- Windows ----------------------------------------------------------------------------


def test_a_short_conversation_is_one_window():
    [(window, context)] = extraction_windows(said(3, chars=10), WINDOW)
    assert [m.id for m in window] == ["m0", "m1", "m2"] and context == set()


def test_a_long_one_is_split_with_the_last_message_carried_over():
    messages = said(7)
    windows = extraction_windows(messages, WINDOW)

    assert len(windows) > 1
    assert windows[0][1] == set()
    for (before, _), (window, context) in pairwise(windows):
        assert context == {before[-1].id} and window[0] is before[-1]
    for window, _ in windows:
        assert sum(len(m.content) + len(m.role) + len(m.id) + 40 for m in window) <= WINDOW
    # Every message is read as new exactly once, in order.
    new = [m.id for w, c in windows for m in w if m.id not in c]
    assert new == [m.id for m in messages]


def test_a_message_longer_than_a_window_is_still_read():
    messages = [*said(1), Message(id="big", role="user", content="y" * 5_000), *said(1)]
    messages[-1] = Message(id="last", role="user", content="z")

    windows = extraction_windows(messages, WINDOW)

    new = [m.id for w, c in windows for m in w if m.id not in c]
    assert new == ["m0", "big", "last"]
    assert all(len([m for m in w if m.id not in c]) >= 1 for w, c in windows)


def test_no_messages_no_windows():
    assert extraction_windows([], WINDOW) == []


# --- The write path ---------------------------------------------------------------------


def writer_for(model) -> MemoryWriter:
    return MemoryWriter(
        model, HashingEmbedder(), Settings(_env_file=None, extraction_window_chars=WINDOW)
    )


def test_a_long_add_is_extracted_window_by_window(conn):
    session = PostgresSession(conn)
    messages = said(7)
    windows = extraction_windows(messages, WINDOW)
    assert len(windows) == 3
    carried = sorted(windows[1][1])[0]
    first_new = next(m.id for m in windows[1][0] if m.id != carried)
    scripted = ScriptedLLM(
        Extraction(facts=[fact("User has a dog named Bruno.", "m0")]),
        # The carried message's fact: already read in the first window, so dropped.
        Extraction(
            facts=[fact("User's dog is two.", carried), fact("User lives in Pune.", first_new)]
        ),
        Extraction(facts=[fact("User works at Acme.", "m6")]),
        *[NEW] * 3,
    )

    result = writer_for(scripted).add(session, messages, ASHA, actor="t")

    assert scripted.calls_for(Extraction) == 3
    written = sorted(
        row[0]
        for row in conn.execute(
            "SELECT text FROM memories WHERE id = ANY(%s)", ([c.memory_id for c in result.changes],)
        )
    )
    assert written == ["User has a dog named Bruno.", "User lives in Pune.", "User works at Acme."]
    assert result.facts_extracted == 3


def test_a_failed_extraction_still_keeps_the_turns_and_a_retry_adds_them_once(conn):
    session = PostgresSession(conn)

    class Down(ScriptedLLM):
        def generate(self, *, system, user, schema):
            raise LLMError("reply cut off")

    with pytest.raises(LLMError):
        writer_for(Down()).add(session, said(4, chars=50), ASHA, actor="t")
    kept = conn.execute("SELECT count(*) FROM turns WHERE user_id = 'asha'").fetchone()
    assert kept == (4,)

    writer_for(ScriptedLLM(Extraction(facts=[]))).add(session, said(4, chars=50), ASHA, actor="t")
    assert conn.execute("SELECT count(*) FROM turns WHERE user_id = 'asha'").fetchone() == (4,)


# --- The size cap -----------------------------------------------------------------------


def too_long() -> list[dict]:
    each = 19_000
    return [
        {"id": f"m{i}", "role": "user", "content": "x" * each}
        for i in range(MAX_ADD_CHARS // each + 1)
    ]


def test_an_add_over_the_total_size_is_refused_before_any_work(client, conn, llm):  # noqa: F811
    sent = client.post(
        "/memories/add",
        json={"user_id": "asha", "messages": too_long()},
        headers=bearer(conn, "ops"),
    )

    assert sent.status_code == 422
    assert "several adds" in sent.text
    assert llm.calls == []


def test_an_import_over_the_total_size_is_refused(client, conn):  # noqa: F811
    sent = client.post(
        "/imports",
        json={
            "user_id": "asha",
            "source_id": "gmail:thread-1",
            "kind": "email",
            "version": "1",
            "messages": too_long(),
        },
        headers=bearer(conn, "ops"),
    )

    assert sent.status_code == 422
    assert "several adds" in sent.text  # refused for its size, not a malformed body
