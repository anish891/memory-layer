"""A memory's validity follows when its source was said, not when it was stored: an
imported 2023 email is history from 2023, and older mail imported later doesn't
override newer facts."""

from datetime import UTC, datetime, timedelta

import pytest
from fakes import HashingEmbedder, ScriptedLLM

from memory_layer.config import Settings
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.models import (
    Classification,
    ClassificationV3,
    ExtractedFact,
    Extraction,
    Message,
    Relation,
    Scope,
)
from memory_layer.memory.search import MemorySearcher
from memory_layer.memory.write import MemoryWriter
from memory_layer.storage.postgres import PostgresSession

ASHA = Scope(user_id="asha")
MARCH = datetime(2023, 3, 14, 10, 30, tzinfo=UTC)
JUNE = datetime(2023, 6, 1, 9, 0, tzinfo=UTC)


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def writer(llm):
    return MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))


def say(conn, writer, llm, text, *, at=None, timestamp=None, classify=None, msg="m1"):
    session = PostgresSession(conn)
    llm.queue(Extraction(facts=[ExtractedFact(text=text, confidence=0.9, source_message_id=msg)]))
    if classify:
        llm.queue(classify)
    message = Message(id=msg, role="user", content=text, timestamp=timestamp)
    return writer.add(session, [message], ASHA, actor="test", observed_at=at).changes[0]


def window(conn, memory_id):
    session = PostgresSession(conn)
    m = session.memories.get_memory(memory_id)
    assert m is not None
    return m.status, m.valid_from, m.valid_to


def moved(target, update=True):
    return ClassificationV3(
        relation=Relation.CONTRADICTS, target_memory_id=target, reason="moved", update=update
    )


def valid_at(conn, when, **kwargs):
    session = PostgresSession(conn)
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))
    hits = searcher.search(session, None, ASHA, actor="t", k=20, valid_at=when, **kwargs).hits
    return sorted(h.memory.text for h in hits)


def test_an_imported_fact_is_valid_from_when_it_was_said(conn, writer, llm, session):
    change = say(conn, writer, llm, "User lives in Pune.", at=MARCH)

    status, valid_from, _ = window(conn, change.memory_id)
    assert (status, valid_from) == ("active", MARCH)
    created = session.memories.get_memory(change.memory_id).created_at  # type: ignore[union-attr]
    assert created > datetime.now(UTC) - timedelta(minutes=5)  # recorded now


def test_message_timestamps_are_read_too(conn, writer, llm):
    change = say(conn, writer, llm, "User lives in Pune.", timestamp="1:56 pm on 8 May, 2023")

    assert window(conn, change.memory_id)[1] == datetime(2023, 5, 8, 13, 56, tzinfo=UTC)


def test_live_chat_without_dates_is_valid_from_now(conn, writer, llm):
    change = say(conn, writer, llm, "User lives in Pune.")

    assert window(conn, change.memory_id)[1] > datetime.now(UTC) - timedelta(minutes=5)


def test_a_replaced_fact_ends_when_its_replacement_was_said(conn, writer, llm):
    pune = say(conn, writer, llm, "User lives in Pune.", at=MARCH)

    say(
        conn,
        writer,
        llm,
        "User lives in Bengaluru.",
        at=JUNE,
        msg="m2",
        classify=moved(pune.memory_id),
    )

    assert window(conn, pune.memory_id) == ("superseded", MARCH, JUNE)
    assert valid_at(conn, datetime(2023, 4, 1, tzinfo=UTC)) == ["User lives in Pune."]
    assert valid_at(conn, datetime(2023, 7, 1, tzinfo=UTC)) == ["User lives in Bengaluru."]


def test_older_mail_imported_later_is_history_and_leaves_the_newer_fact(conn, writer, llm):
    bengaluru = say(conn, writer, llm, "User lives in Bengaluru.", at=JUNE)

    pune = say(
        conn,
        writer,
        llm,
        "User lives in Pune.",
        at=MARCH,
        msg="m2",
        classify=moved(bengaluru.memory_id),
    )

    assert pune.status == "superseded"
    assert window(conn, bengaluru.memory_id) == ("active", JUNE, None)
    assert window(conn, pune.memory_id) == ("superseded", MARCH, JUNE)
    assert valid_at(conn, datetime(2023, 4, 1, tzinfo=UTC)) == ["User lives in Pune."]
    payload = conn.execute(
        "SELECT payload_json FROM audit_log WHERE memory_id = %s", (pune.memory_id,)
    ).fetchone()[0]
    assert payload["historical"] is True


def test_an_old_disagreement_still_conflicts(conn, writer, llm):
    june = say(conn, writer, llm, "User's birthday is 4 May.", at=JUNE)

    older = say(
        conn,
        writer,
        llm,
        "User's birthday is 5 May.",
        at=MARCH,
        msg="m2",
        classify=moved(june.memory_id, update=False),
    )

    assert older.status == "conflicted"
    # It began after its partner, so ending it then would leave it no window at all.
    status, valid_from, valid_to = window(conn, june.memory_id)
    assert status == "conflicted" and valid_to is not None and valid_to >= valid_from


def test_an_earlier_source_saying_the_same_moves_the_start_back(conn, writer, llm):
    june = say(conn, writer, llm, "User lives in Bengaluru.", at=JUNE)

    say(
        conn,
        writer,
        llm,
        "User lives in Bengaluru.",
        at=MARCH,
        msg="m2",
        classify=Classification(
            relation=Relation.DUPLICATE, target_memory_id=june.memory_id, reason="same"
        ),
    )

    assert window(conn, june.memory_id) == ("active", MARCH, None)


def test_recency_follows_when_it_was_said(conn, writer, llm, session):
    say(conn, writer, llm, "User likes tea.", at=MARCH)
    unrelated = Classification(relation=Relation.NEW, reason="different drink")
    say(conn, writer, llm, "User likes coffee.", msg="m2", classify=unrelated)  # said now
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))

    hits = searcher.search(session, "what does the user like", ASHA, actor="t", k=5).hits

    recency = {h.memory.text: h.breakdown.recency for h in hits}
    assert recency["User likes coffee."] > 0.9 > 0.01 > recency["User likes tea."]
