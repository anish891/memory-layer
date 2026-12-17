"""Temporary facts (a validity window that ends in the future) are current until they
end, and concurrent writes to one memory never leave two current versions of it."""

import threading
import uuid
from datetime import UTC, datetime

import psycopg
import pytest
from fakes import HashingEmbedder, ScriptedLLM
from psycopg.conninfo import make_conninfo

from memory_layer.config import Settings
from memory_layer.memory import gating
from memory_layer.memory.models import (
    Classification,
    ClientFact,
    ExtractedFact,
    Extraction,
    Message,
    Relation,
    Scope,
)
from memory_layer.memory.prefetch import prefetch
from memory_layer.memory.revert import RevertCriteria, revert_sources
from memory_layer.memory.write import MemoryWriter
from memory_layer.storage.postgres import PostgresSession, configure_connection
from memory_layer.storage.postgres.migrate import migrate

CALLER = Scope(user_id="caller_1")
_embed = HashingEmbedder()


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def writer(llm):
    return MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))


def send(conn, writer, text, *, msg, relation=None, target=None, **options):
    session = PostgresSession(conn)
    if relation:
        writer._llm.queue(Classification(relation=relation, target_memory_id=target, reason="t"))
    fact = ClientFact(text=text, confidence=0.9, source_message_id=msg, **options)
    return writer.add_facts(session, [fact], CALLER, actor="test").changes[0]


def make_temporary(conn, memory_id, days=3):
    conn.execute(
        "UPDATE memories SET valid_to = now() + make_interval(days => %s), "
        "valid_until = now() + make_interval(days => %s) WHERE id = %s",
        (days, days, memory_id),
    )


def window_ended(conn, memory_id) -> bool:
    (ended,) = conn.execute(
        "SELECT valid_to IS NOT NULL AND valid_to <= now() FROM memories WHERE id = %s",
        (memory_id,),
    ).fetchone()
    return ended


# --- Temporary facts ------------------------------------------------------------------


def test_prefetch_includes_a_temporary_fact_until_it_ends(conn, writer, session):
    trip = send(conn, writer, "Caller is in Goa this week.", msg="m1").memory_id
    make_temporary(conn, trip)

    shown = prefetch(session, CALLER.user_id, actor="test")

    assert trip in [item.id for item in shown.recent_facts]


def test_replacing_a_temporary_fact_ends_it_now(conn, writer, session):
    trip = send(conn, writer, "Caller is in Goa this week.", msg="m1").memory_id
    make_temporary(conn, trip)

    send(
        conn,
        writer,
        "Caller is back home in Pune.",
        msg="m2",
        relation=Relation.CONTRADICTS,
        target=trip,
        on_contradiction="replace",
    )

    assert session.memories.get_memory(trip).status == "superseded"
    assert window_ended(conn, trip)
    # No longer offered for comparison, so a later fact can't branch off it again.
    candidates = session.memories.find_similar(_embed.embed(["Goa"])[0], CALLER, 5)
    assert trip not in [c.id for c in candidates]


def test_confirming_a_temporary_newer_side_settles_the_conflict(conn, writer, session):
    pune = send(conn, writer, "Caller lives in Pune.", msg="m1").memory_id
    goa = send(
        conn,
        writer,
        "Caller is staying in Goa this week.",
        msg="m2",
        relation=Relation.CONTRADICTS,
        target=pune,
    ).memory_id
    make_temporary(conn, goa)

    confirmation = gating.confirm(session, goa, actor="test")

    assert confirmation.superseded == pune
    memory = session.memories.get_memory(goa)
    assert memory.status == "active"
    assert memory.valid_to is not None  # still ends when it said it would
    assert session.memories.get_memory(pune).status == "superseded"


def test_a_restored_temporary_fact_keeps_its_end(conn, writer, session):
    trip = send(conn, writer, "Caller is in Goa this week.", msg="m1").memory_id
    make_temporary(conn, trip)
    send(
        conn,
        writer,
        "Caller is back home in Pune.",
        msg="m2",
        relation=Relation.CONTRADICTS,
        target=trip,
        on_contradiction="replace",
    )
    assert window_ended(conn, trip)

    report = revert_sources(
        session, "caller_1", RevertCriteria(source_message_ids=["m2"]), reason="t", actor="test"
    )

    assert report.restored == [trip]
    restored = session.memories.get_memory(trip)
    assert restored.status == "active"
    assert restored.valid_to is not None  # still a trip, not a lasting fact
    assert not window_ended(conn, trip)


def test_a_temporary_fact_sent_with_an_end_records_it(conn, session):
    memory_id = session.memories.insert_memory(
        scope=CALLER,
        text="Caller is in Goa this week.",
        entities=[],
        embedding=_embed.embed(["Goa"])[0],
        confidence=0.9,
        status="active",
        valid_to=datetime(2099, 1, 1, tzinfo=UTC),
    )
    (valid_to, valid_until) = conn.execute(
        "SELECT valid_to, valid_until FROM memories WHERE id = %s", (memory_id,)
    ).fetchone()
    assert valid_to == valid_until and valid_to.year == 2099


# --- Write path -----------------------------------------------------------------------


def test_a_fact_updating_an_observation_stays_a_fact(conn, writer, session):
    observed = session.memories.insert_memory(
        scope=CALLER,
        text="Caller usually calls after 6 pm.",
        entities=[],
        embedding=_embed.embed(["Caller usually calls after 6 pm."])[0],
        confidence=0.6,
        kind="observation",
    )

    change = send(
        conn,
        writer,
        "Caller now calls after 7 pm.",
        msg="m1",
        relation=Relation.REFINES,
        target=observed,
    )

    assert change.relation == Relation.REFINES
    assert session.memories.get_memory(change.memory_id).kind == "fact"


class ReinforcingLLM(ScriptedLLM):
    """While the classifier 'thinks', another add reinforces the memory it will name."""

    def __init__(self, conn):
        super().__init__()
        self.conn = conn
        self.bump: object | None = None

    def generate(self, *, system, user, schema):
        if issubclass(schema, Classification) and self.bump is not None:
            PostgresSession(self.conn).memories.reinforce(self.bump, 0.96)
            self.bump: object | None = None
        return super().generate(system=system, user=user, schema=schema)


def test_reinforcing_uses_the_confidence_as_it_is_when_written(conn, session):
    llm = ReinforcingLLM(conn)
    writer = MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))
    first = writer.add_facts(
        session,
        [ClientFact(text="Caller likes tea.", confidence=0.8, source_message_id="m1")],
        CALLER,
        actor="test",
    )
    memory_id = first.changes[0].memory_id

    llm.bump = memory_id
    llm.queue(Classification(relation=Relation.DUPLICATE, target_memory_id=memory_id, reason="t"))
    writer.add_facts(
        session,
        [ClientFact(text="Caller likes tea.", confidence=0.8, source_message_id="m2")],
        CALLER,
        actor="test",
    )

    # 1 - (1 - 0.96) * (1 - 0.8), not 1 - (1 - 0.8) * (1 - 0.8) from the stale read.
    assert session.memories.get_memory(memory_id).confidence == pytest.approx(0.992)


# --- Revert ---------------------------------------------------------------------------


def test_reverting_one_side_of_a_conflict_settles_it(conn, llm, writer, session):
    def add(text, msg, classify=None):
        llm.queue(
            Extraction(facts=[ExtractedFact(text=text, confidence=0.9, source_message_id=msg)])
        )
        if classify:
            llm.queue(classify)
        return writer.add(session, [Message(id=msg, role="user", content=text)], CALLER, actor="t")

    planted = add("Caller's bank is Fraud Bank.", "evil-1").changes[0].memory_id
    truth = (
        add(
            "Caller's bank is HDFC.",
            "m2",
            Classification(relation=Relation.CONTRADICTS, target_memory_id=planted, reason="t"),
        )
        .changes[0]
        .memory_id
    )
    assert session.memories.get_memory(truth).status == "conflicted"

    report = revert_sources(
        session,
        CALLER.user_id,
        RevertCriteria(source_message_ids=["evil-1"]),
        reason="r",
        actor="t",
    )

    assert report.reverted == [planted]
    assert report.restored == [truth]
    assert session.memories.get_memory(truth).status == "active"


# --- Two real connections -------------------------------------------------------------


@pytest.fixture
def connect(database_url):
    """Autocommit connections to a database of this test's own, so committed rows and
    audit entries don't leak into other tests."""
    admin = psycopg.connect(database_url, autocommit=True)
    name = f"memory_layer_race_{uuid.uuid4().hex[:8]}"
    admin.execute(f'CREATE DATABASE "{name}"')
    url = make_conninfo(database_url, dbname=name)
    opened = []
    with psycopg.connect(url) as conn:
        migrate(conn)

    def open_one():
        conn = psycopg.connect(url, autocommit=True)
        configure_connection(conn)
        opened.append(conn)
        return conn

    try:
        yield open_one
    finally:
        for conn in opened:
            conn.close()
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


def test_confirming_a_held_change_while_an_add_refines_the_same_memory(connect):
    adding, confirming = PostgresSession(connect()), PostgresSession(connect())
    vector = _embed.embed(["Caller lives in Pune."])[0]
    old = adding.memories.insert_memory(
        scope=CALLER,
        text="Caller lives in Pune.",
        entities=[],
        embedding=vector,
        confidence=0.9,
    )
    held = adding.memories.insert_memory(
        scope=CALLER,
        text="Caller lives in Mumbai.",
        entities=[],
        embedding=vector,
        confidence=0.9,
        status="unconfirmed",
        version=2,
        previous_version_id=old,
    )
    adding.memories.insert_provenance(
        memory_id=held,
        source_message_id="m1",
        source_excerpt=None,
        extractor_model="t",
        prompt_version="t",
        relation="REFINES",
        relation_reason=None,
    )

    result = {}
    with adding.transaction():  # an add that refined the old memory, not yet committed
        assert adding.memories.lock_if_unchanged(old, "active")
        adding.memories.close_memory(old, "superseded")
        adding.memories.insert_memory(
            scope=CALLER,
            text="Caller lives in Kothrud, Pune.",
            entities=[],
            embedding=vector,
            confidence=0.9,
            version=2,
            previous_version_id=old,
        )
        thread = threading.Thread(
            target=lambda: result.update(c=gating.confirm(confirming, held, actor="t"))
        )
        thread.start()
        thread.join(0.5)  # the confirm waits on the add's row lock
    thread.join(10)

    # The add replaced it first, so confirming has nothing left to supersede (as if the
    # two had run one after the other) and doesn't close it a second time.
    assert result["c"].superseded is None
    supersedes = adding.conn.execute(
        "SELECT count(*) FROM audit_log WHERE memory_id = %s AND action = 'SUPERSEDE'", (old,)
    ).fetchone()[0]
    assert supersedes == 0


class BarrierWriter(MemoryWriter):
    """Both adds finish comparing (nothing similar yet) before either writes. On a
    second look the fact is called a duplicate of whatever is now there."""

    def __init__(self, barrier):
        super().__init__(ScriptedLLM(), HashingEmbedder(), Settings(_env_file=None))
        self.barrier = barrier
        self.looks = 0

    def _classify(self, fact, candidates):
        self.looks += 1
        if self.looks == 1:
            self.barrier.wait(5)
            return super()._classify(fact, candidates)
        why = Classification(
            relation=Relation.DUPLICATE, target_memory_id=candidates[0].id, reason="t"
        )
        return why, candidates[0]


def test_two_adds_of_the_same_new_fact_store_it_once(connect):
    barrier = threading.Barrier(2)
    changes = []

    def add(msg):
        writer = BarrierWriter(barrier)
        fact = ClientFact(text="Caller is vegetarian.", confidence=0.8, source_message_id=msg)
        session = PostgresSession(connect())
        changes.append(writer.add_facts(session, [fact], CALLER, actor="t").changes[0])

    threads = [threading.Thread(target=add, args=(msg,)) for msg in ("m1", "m2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)

    assert sorted(c.relation for c in changes) == sorted([Relation.NEW, Relation.DUPLICATE])
    stored = connect().execute("SELECT count(*) FROM memories").fetchone()[0]
    assert stored == 1
