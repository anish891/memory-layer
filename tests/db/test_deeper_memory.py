"""As-of queries, temporary facts, profile cards and reflection."""

from datetime import UTC, date, datetime, timedelta

import pytest
from fakes import HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient

from memory_layer.config import Settings
from memory_layer.main import create_app
from memory_layer.memory.forget import forget_user
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.models import (
    Classification,
    ExtractedFact,
    ExtractedFactV7,
    Extraction,
    ExtractionV7,
    Message,
    Observation,
    ProfileDraft,
    ProfileLine,
    Reflection,
    Relation,
    Scope,
)
from memory_layer.memory.profile import get_profile, refresh_profile
from memory_layer.memory.reflect import reflect
from memory_layer.memory.revert import RevertCriteria, revert_sources
from memory_layer.memory.search import MemorySearcher
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.memories import get_embedder, get_memory_writer
from memory_layer.storage.postgres import PostgresSession

ASHA = Scope(user_id="asha")


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def writer(llm):
    return MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))


@pytest.fixture
def searcher():
    return MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))


def add(conn, writer, llm, text, *, msg, classify=None):
    session = PostgresSession(conn)
    llm.queue(Extraction(facts=[ExtractedFact(text=text, confidence=0.9, source_message_id=msg)]))
    if classify:
        llm.queue(classify)
    return writer.add(session, [Message(id=msg, role="user", content=text)], ASHA, actor="t")


def backdate(conn, memory_id, days):
    conn.execute(
        "UPDATE memories SET created_at = created_at - make_interval(days => %s), "
        "valid_from = valid_from - make_interval(days => %s) WHERE id = %s",
        (days, days, memory_id),
    )


# --- as of ---------------------------------------------------------------------------


def test_as_of_shows_what_was_believed_then(conn, writer, llm, searcher, session):
    old = add(conn, writer, llm, "User lives in Pune.", msg="m1").changes[0]
    backdate(conn, old.memory_id, 30)
    new = add(
        conn,
        writer,
        llm,
        "User lives in Bengaluru.",
        msg="m2",
        classify=Classification(
            relation=Relation.REFINES, target_memory_id=old.memory_id, reason="moved"
        ),
    ).changes[0]
    a_week_ago = datetime.now(UTC) - timedelta(days=7)

    now = searcher.search(session, "user lives", ASHA, actor="t")
    then = searcher.search(session, "user lives", ASHA, actor="t", as_of=a_week_ago)

    assert [h.memory.id for h in now.hits] == [new.memory_id]
    assert [h.memory.id for h in then.hits] == [old.memory_id]


# --- temporary facts -------------------------------------------------------------------


def test_extract_v7_facts_lapse_after_valid_until(conn, llm, searcher, session):
    writer = MemoryWriter(
        llm, HashingEmbedder(), Settings(_env_file=None), extract_version="extract-v7"
    )
    tomorrow = date.today() + timedelta(days=1)
    llm.queue(
        ExtractionV7(
            facts=[
                ExtractedFactV7(
                    text="User is in Goa.",
                    confidence=0.9,
                    source_message_id="m1",
                    valid_until=tomorrow,
                ),
            ]
        )
    )
    change = writer.add(
        session, [Message(id="m1", role="user", content="In Goa till tomorrow")], ASHA, actor="t"
    ).changes[0]

    valid_to = conn.execute(
        "SELECT valid_to FROM memories WHERE id = %s", (change.memory_id,)
    ).fetchone()[0]
    assert valid_to.date() == tomorrow
    assert searcher.search(session, "user goa", ASHA, actor="t").hits  # still true today
    later = datetime.now(UTC) + timedelta(days=3)
    assert searcher.search(session, "user goa", ASHA, actor="t", as_of=later).hits == []
    assert llm.calls[0][0] is ExtractionV7  # v7 asks for the field; v6 never does


def test_extract_v6_keeps_its_schema(writer, llm, conn):
    add(conn, writer, llm, "User likes tea.", msg="m1")
    assert llm.calls[0][0] is Extraction


# --- profiles --------------------------------------------------------------------------


def test_profile_lines_cite_memories_and_go_stale(conn, writer, llm, session):
    tea = add(conn, writer, llm, "User likes tea.", msg="m1").changes[0]
    pune = add(
        conn,
        writer,
        llm,
        "User lives in Pune.",
        msg="m2",
        classify=Classification(relation=Relation.NEW, reason="different"),
    ).changes[0]
    invented = "00000000-0000-0000-0000-000000000000"
    llm.queue(
        ProfileDraft(
            lines=[
                ProfileLine(text="Drinks tea.", memory_ids=[tea.memory_id]),
                ProfileLine(text="Lives in Pune.", memory_ids=[pune.memory_id]),
                ProfileLine(text="Is a doctor.", memory_ids=[invented]),  # not shown: dropped
                ProfileLine(text="Unsupported.", memory_ids=[]),  # no citation: dropped
            ]
        )
    )

    profile = refresh_profile(session, llm, "asha", actor="t")

    assert [line.text for line in profile.lines] == ["Drinks tea.", "Lives in Pune."]
    assert not any(line.stale for line in profile.lines)
    revert_sources(
        session, "asha", RevertCriteria(source_message_ids=["m2"]), reason="x", actor="t"
    )
    after = get_profile(session, "asha")
    assert [line.stale for line in after.lines] == [False, True]
    audit = conn.execute("SELECT payload_json FROM audit_log WHERE action = 'PROFILE'").fetchone()[
        0
    ]
    assert audit["lines_dropped"] == 2


def test_forget_deletes_the_profile(conn, writer, llm, session):
    tea = add(conn, writer, llm, "User likes tea.", msg="m1").changes[0]
    llm.queue(ProfileDraft(lines=[ProfileLine(text="Drinks tea.", memory_ids=[tea.memory_id])]))
    refresh_profile(session, llm, "asha", actor="t")

    forget_user(session, "asha", reason="asked", actor="t")

    assert get_profile(session, "asha") is None


def test_profile_endpoints(conn, writer, llm):
    tea = add(conn, writer, llm, "User likes tea.", msg="m1").changes[0]
    llm.queue(ProfileDraft(lines=[ProfileLine(text="Drinks tea.", memory_ids=[tea.memory_id])]))
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    app.dependency_overrides[get_memory_writer] = lambda: writer
    client = TestClient(app)

    assert client.get("/scopes/asha/profile").status_code == 404
    assert client.post("/scopes/asha/profile/refresh").status_code == 200
    body = client.get("/scopes/asha/profile").json()
    assert body["version"] == 1
    assert body["lines"][0]["memory_ids"] == [str(tea.memory_id)]


# --- reflection ------------------------------------------------------------------------


def test_reflection_stores_observations_that_cite_their_memories(conn, writer, llm, session):
    first = add(conn, writer, llm, "User called at 7 pm on Monday.", msg="m1").changes[0]
    second = add(
        conn,
        writer,
        llm,
        "User called at 8 pm on Wednesday.",
        msg="m2",
        classify=Classification(relation=Relation.NEW, reason="different call"),
    ).changes[0]
    llm.queue(
        Reflection(
            observations=[
                Observation(
                    text="User tends to call in the evening.",
                    confidence=0.95,
                    memory_ids=[first.memory_id, second.memory_id],
                ),
                Observation(  # one memory isn't a pattern: dropped
                    text="User calls on Mondays.", confidence=0.6, memory_ids=[first.memory_id]
                ),
            ]
        ),
        Classification(relation=Relation.NEW, reason="an observation"),
    )

    result = reflect(session, writer, "asha", actor="job")

    assert (result.proposed, result.kept) == (2, 1)
    memory_id = result.changes[0].memory_id
    kind, trust, confidence = conn.execute(
        "SELECT kind, trust, confidence FROM memories WHERE id = %s", (memory_id,)
    ).fetchone()
    assert (kind, trust) == ("observation", "derived")
    assert confidence == pytest.approx(0.8)  # capped: inferred, not said
    sources = [
        row[0]
        for row in conn.execute(
            "SELECT source_message_id FROM provenance WHERE memory_id = %s ORDER BY id",
            (memory_id,),
        )
    ]
    assert sources == [f"memory:{first.memory_id}", f"memory:{second.memory_id}"]

    # Reverting a memory it was inferred from reverts the observation too.
    report = revert_sources(
        session, "asha", RevertCriteria(source_message_ids=["m1"]), reason="x", actor="t"
    )
    assert set(report.reverted) == {first.memory_id, memory_id}


def test_reflection_needs_two_memories(conn, writer, llm, session):
    add(conn, writer, llm, "User likes tea.", msg="m1")
    result = reflect(session, writer, "asha", actor="job")
    assert result.proposed == 0
