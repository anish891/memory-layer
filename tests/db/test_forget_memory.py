"""Forgetting one memory instead of a whole user (LEGAL-003): POST /memories/{id}/forget,
and its replay after a restore."""

import pytest
from fakes import HashingEmbedder, ScriptedLLM
from test_screening_gaps import bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.audit.log import verify_log
from memory_layer.config import Settings
from memory_layer.memory.forget import MemoryForgetReceipt, forget_memory
from memory_layer.memory.models import (
    Classification,
    ClassificationV3,
    ExtractedFact,
    Extraction,
    Message,
    Relation,
    Scope,
)
from memory_layer.memory.reforget import forget_ledger, parse_receipt, replay
from memory_layer.memory.write import MemoryWriter

ASHA = Scope(user_id="asha")
NEW = Classification(relation=Relation.NEW, reason="unrelated")


def say(session, text, message_id, fact, *answers, scope=ASHA):
    """Add one message through the write path; returns the memory it made."""
    scripted = ScriptedLLM(
        Extraction(facts=[ExtractedFact(text=fact, confidence=0.9, source_message_id=message_id)]),
        *answers,
    )
    writer = MemoryWriter(scripted, HashingEmbedder(), Settings(_env_file=None))
    result = writer.add(session, [Message(id=message_id, role="user", content=text)], scope, "t")
    return result.changes[0].memory_id


def text_of(conn, memory_id):
    return conn.execute("SELECT status, text FROM memories WHERE id = %s", (memory_id,)).fetchone()


def turn(conn, message_id):
    return conn.execute(
        "SELECT content, role FROM turns WHERE message_id = %s", (message_id,)
    ).fetchone()


@pytest.fixture
def stored(conn, session):
    """Asha said three things; one fact has two versions and an observation drawn
    from it, and she has a profile card."""
    tea = say(session, "I like masala chai.", "m1", "User likes masala chai.", NEW)
    old = say(session, "I was diagnosed with diabetes.", "m2", "User has diabetes.", NEW)
    current = say(
        session,
        "Turns out it's type 2 diabetes.",
        "m3",
        "User has type 2 diabetes.",
        ClassificationV3(relation=Relation.REFINES, target_memory_id=old, reason="more precise"),
    )
    observation = session.memories.insert_memory(
        scope=ASHA,
        text="User avoids sugary tea.",
        entities=[],
        embedding=HashingEmbedder().embed(["User avoids sugary tea."])[0],
        confidence=0.7,
        status="active",
    )
    for source in (tea, current):
        session.memories.insert_provenance(
            memory_id=observation,
            source_message_id=f"memory:{source}",
            source_excerpt=None,
            extractor_model="t",
            prompt_version="reflect-v1",
            relation="DERIVED",
            relation_reason=None,
        )
    session.profiles.upsert(
        "asha", lines=[{"text": "Has diabetes."}], model="t", prompt_version="p", memories_read=3
    )
    return {"tea": tea, "old": old, "current": current, "observation": observation}


def test_one_memory_goes_with_its_versions_sources_and_what_was_drawn_from_it(
    conn, session, stored
):
    receipt = forget_memory(session, stored["current"], reason="ticket 7", actor="ops")

    assert receipt is not None
    assert set(receipt.memory_ids) == {stored["old"], stored["current"], stored["observation"]}
    for forgotten in receipt.memory_ids:
        assert text_of(conn, forgotten) == ("forgotten", None)
    assert text_of(conn, stored["tea"]) == ("active", "User likes masala chai.")
    # The messages it was learned from are erased whole; the others stay.
    assert receipt.turn_message_ids == ["m2", "m3"] and receipt.turns_forgotten == 2
    assert turn(conn, "m2") == (None, "forgotten") and turn(conn, "m3") == (None, "forgotten")
    assert turn(conn, "m1") == ("I like masala chai.", "user")
    assert session.profiles.get("asha") is None  # it may have summarised the fact
    actions = conn.execute(
        "SELECT count(*) FROM audit_log WHERE action = 'MEMORY_FORGET'"
    ).fetchone()
    assert actions == (4,)  # three memories and the summary
    assert verify_log(session).ok
    assert receipt.audit_seq == session.audit.head()[0]


def test_only_this_version_keeps_the_current_one(conn, session, stored):
    receipt = forget_memory(
        session, stored["old"], reason="old wording", actor="ops", versions="this"
    )

    assert receipt is not None and receipt.memory_ids == [stored["old"]]
    assert text_of(conn, stored["old"]) == ("forgotten", None)
    assert text_of(conn, stored["current"]) == ("active", "User has type 2 diabetes.")
    assert turn(conn, "m2") == (None, "forgotten") and turn(conn, "m3")[0] is not None


def test_without_sources_the_messages_stay(conn, session, stored):
    receipt = forget_memory(session, stored["tea"], reason="x", actor="ops", sources=False)

    assert receipt is not None and receipt.turn_message_ids == [] and receipt.turns_forgotten == 0
    assert turn(conn, "m1") == ("I like masala chai.", "user")


def test_a_memory_that_doesnt_exist_has_no_receipt(session):
    import uuid

    assert forget_memory(session, uuid.uuid4(), reason="x", actor="ops") is None


def test_a_restore_brings_it_back_and_the_replay_forgets_it_again(conn, session, stored):
    # A backup taken before the forget: roll the forget back, as a restore would.
    with conn.transaction(force_rollback=True):
        receipt = forget_memory(session, stored["current"], reason="ticket 7", actor="ops")
        ledger = forget_ledger(session)
    assert receipt is not None and text_of(conn, stored["current"])[0] == "active"
    # The ledger, kept outside the database, has it as a memory receipt.
    line = ledger[-1].model_dump_json()
    assert isinstance(parse_receipt(line), MemoryForgetReceipt)

    first = replay(session, [parse_receipt(line)], actor="restore-replay")
    again = replay(session, [parse_receipt(line)], actor="restore-replay")

    assert [r.outcome for r in first] == ["forgotten"]
    assert [r.outcome for r in again] == ["replayed_before"]
    assert text_of(conn, stored["current"]) == ("forgotten", None)
    assert text_of(conn, stored["tea"])[0] == "active"  # not the whole user
    assert turn(conn, "m3") == (None, "forgotten")
    assert conn.execute("SELECT count(*) FROM audit_log WHERE action = 'FORGET'").fetchone() == (0,)


def test_the_route_needs_erase_access_for_the_users_prefix(client, conn, session):  # noqa: F811
    tea = say(
        session, "I like chai.", "a1", "User likes chai.", NEW, scope=Scope(user_id="acme:asha")
    )
    path = f"/memories/{tea}/forget"
    writes = bearer(conn, "bot", prefix="acme:", access="write")
    elsewhere = bearer(conn, "ravi-ops", prefix="ravi:", access="erase")
    erases = bearer(conn, "acme-ops", prefix="acme:", access="erase")

    assert client.post(path, json={"reason": "x"}, headers=writes).status_code == 403
    assert client.post(path, json={"reason": "x"}, headers=elsewhere).status_code == 404
    done = client.post(path, json={"reason": "ticket 9"}, headers=erases)

    assert done.status_code == 200, done.text
    assert done.json()["kind"] == "memory" and done.json()["memory_ids"] == [str(tea)]
    assert text_of(conn, tea)[0] == "forgotten"
