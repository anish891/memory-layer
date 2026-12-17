"""The add path end to end against Postgres, with a scripted LLM and fake embeddings."""

import json
import uuid
from pathlib import Path

import pytest
from fakes import HashingEmbedder, ScriptedLLM

from memory_layer.audit.log import verify_log
from memory_layer.config import Settings
from memory_layer.memory import write
from memory_layer.memory.models import (
    Classification,
    ExtractedFact,
    Extraction,
    Message,
    Relation,
    Scope,
)
from memory_layer.memory.write import MemoryWriter
from memory_layer.storage.postgres import PostgresSession

FIXTURES = Path(__file__).parent.parent / "fixtures"
ASHA = Scope(user_id="asha")


def load_fixture(name):
    data = json.loads((FIXTURES / name).read_text())
    messages = [Message(**m) for m in data["messages"]]
    return messages, Extraction.model_validate(data["extraction"])


def one_fact(text, confidence=0.9, message_id="m1"):
    """A single-message conversation and the extraction that goes with it."""
    messages = [Message(id=message_id, role="user", content=f"(said) {text}")]
    fact = ExtractedFact(text=text, confidence=confidence, source_message_id=message_id)
    return messages, Extraction(facts=[fact])


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def writer(llm):
    return MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))


def remember(conn, writer, llm, text, *, confidence=0.9, classify=None, scope=ASHA, msg="m1"):
    """Add one fact, scripting the classifier's answer if one is expected."""
    session = PostgresSession(conn)
    messages, extraction = one_fact(text, confidence, msg)
    llm.queue(extraction)
    if classify:
        llm.queue(classify)
    return writer.add(session, messages, scope, actor="test")


def memory_row(conn, memory_id):
    return conn.execute(
        """SELECT text, status, confidence, version, previous_version_id, valid_to,
                  access_count
           FROM memories WHERE id = %s""",
        (memory_id,),
    ).fetchone()


def audit_actions(conn):
    return [row[0] for row in conn.execute("SELECT action FROM audit_log ORDER BY seq")]


# --- NEW and filtering ----------------------------------------------------------------


def test_first_conversation_creates_memories_with_sources(conn, writer, llm, session):
    messages, extraction = load_fixture("first_conversation.json")
    # Facts 2 and 3 are compared with the ones written before them, even though they're
    # unrelated: the classifier runs whenever the scope has any current memory.
    unrelated = Classification(relation=Relation.NEW, reason="Different topic.")
    llm.queue(extraction, unrelated, unrelated)

    result = writer.add(session, messages, ASHA, actor="test")

    assert llm.calls_for(Classification) == 2
    # 5 extracted: one below the confidence threshold, one citing a message that
    # doesn't exist. The other three are new.
    assert result.facts_extracted == 5
    assert result.facts_dropped == 2
    assert [c.relation for c in result.changes] == [Relation.NEW] * 3

    sources = conn.execute(
        """SELECT m.text, p.source_message_id, p.source_excerpt, p.extractor_model,
                  p.prompt_version, p.relation
           FROM memories m JOIN provenance p ON p.memory_id = m.id ORDER BY p.id"""
    ).fetchall()
    assert [s[0] for s in sources] == [
        "User's name is Asha.",
        "User lives in Pune.",
        "User works as a data engineer at Acme.",
    ]
    assert all(s[1] == "m1" and "Pune" in s[2] for s in sources)
    assert all(s[3] == "scripted-test-model" and s[4] == "extract-v5/classify-v3" for s in sources)
    assert audit_actions(conn) == ["ADD", "ADD", "ADD"]


def test_classifier_is_skipped_when_nothing_similar_exists(conn, writer, llm):
    remember(conn, writer, llm, "User lives in Pune.")

    assert llm.calls_for(Classification) == 0


def test_other_users_memories_are_never_candidates(conn, writer, llm):
    remember(conn, writer, llm, "User lives in Pune.", scope=Scope(user_id="ravi"))

    result = remember(conn, writer, llm, "User lives in Pune.", scope=ASHA)

    assert result.changes[0].relation == Relation.NEW
    assert llm.calls_for(Classification) == 0


def test_embedding_is_stored(conn, writer, llm):
    change = remember(conn, writer, llm, "User lives in Pune.").changes[0]

    query = "SELECT vector_dims(embedding) FROM memories WHERE id = %s"
    row = conn.execute(query, (change.memory_id,))
    assert row.fetchone()[0] == 384


# --- DUPLICATE ------------------------------------------------------------------------


def test_duplicate_reinforces_instead_of_inserting(conn, writer, llm):
    first = remember(conn, writer, llm, "User lives in Pune.", confidence=0.8).changes[0]
    duplicate = Classification(
        relation=Relation.DUPLICATE, target_memory_id=first.memory_id, reason="Same city."
    )

    second = remember(
        conn, writer, llm, "User lives in Pune.", confidence=0.5, msg="m2", classify=duplicate
    ).changes[0]

    assert second.memory_id == first.memory_id
    assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
    _, status, confidence, _, _, _, access_count = memory_row(conn, first.memory_id)
    assert status == "active"
    assert confidence == pytest.approx(1 - 0.2 * 0.5)
    assert access_count == 1
    sources = conn.execute(
        "SELECT source_message_id FROM provenance WHERE memory_id = %s ORDER BY id",
        (first.memory_id,),
    ).fetchall()
    assert [s[0] for s in sources] == ["m1", "m2"]
    assert audit_actions(conn) == ["ADD", "ACCESS"]


# --- REFINES --------------------------------------------------------------------------


def test_refinement_supersedes_and_keeps_the_old_version(conn, writer, llm):
    old = remember(conn, writer, llm, "User has a dog.").changes[0]
    refines = Classification(
        relation=Relation.REFINES, target_memory_id=old.memory_id, reason="Adds breed."
    )

    new = remember(
        conn, writer, llm, "User has a beagle dog named Bruno.", msg="m2", classify=refines
    ).changes[0]

    old_text, old_status, *_, old_valid_to, _ = memory_row(conn, old.memory_id)
    assert (old_text, old_status) == ("User has a dog.", "superseded")
    assert old_valid_to is not None

    _, new_status, _, version, previous, new_valid_to, _ = memory_row(conn, new.memory_id)
    assert (new_status, version, previous) == ("active", 2, old.memory_id)
    assert new_valid_to is None
    assert audit_actions(conn) == ["ADD", "SUPERSEDE", "UPDATE"]


# --- CONTRADICTS ----------------------------------------------------------------------


def contradicts(memory_id):
    return Classification(
        relation=Relation.CONTRADICTS, target_memory_id=memory_id, reason="Different city."
    )


def test_confident_contradiction_replaces_old_fact(conn, writer, llm):
    old = remember(conn, writer, llm, "User lives in Pune.", confidence=0.6).changes[0]

    new = remember(
        conn,
        writer,
        llm,
        "User lives in Bengaluru.",
        confidence=0.95,
        msg="m2",
        classify=contradicts(old.memory_id),
    ).changes[0]

    assert new.status == "active"
    old_row, new_row = memory_row(conn, old.memory_id), memory_row(conn, new.memory_id)
    assert old_row[1] == "superseded" and old_row[5] is not None
    assert new_row[1] == "active" and new_row[4] == old.memory_id
    assert audit_actions(conn) == ["ADD", "ADD", "SUPERSEDE"]


def test_close_call_contradiction_marks_both_conflicted(conn, writer, llm):
    old = remember(conn, writer, llm, "User lives in Pune.", confidence=0.9).changes[0]

    new = remember(
        conn,
        writer,
        llm,
        "User lives in Bengaluru.",
        confidence=0.85,
        msg="m2",
        classify=contradicts(old.memory_id),
    ).changes[0]

    assert new.status == "conflicted"
    assert memory_row(conn, old.memory_id)[1] == "conflicted"
    assert memory_row(conn, new.memory_id)[1] == "conflicted"
    assert memory_row(conn, old.memory_id)[5] is not None  # old window still closed
    assert audit_actions(conn) == ["ADD", "ADD", "CONFLICT", "CONFLICT"]


def test_nothing_is_ever_hard_deleted(conn, writer, llm):
    old = remember(conn, writer, llm, "User lives in Pune.", confidence=0.6).changes[0]
    remember(
        conn,
        writer,
        llm,
        "User lives in Bengaluru.",
        confidence=0.95,
        msg="m2",
        classify=contradicts(old.memory_id),
    )

    assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 2


# --- Guard rails ----------------------------------------------------------------------


def test_classifier_naming_an_unknown_memory_falls_back_to_new(conn, writer, llm):
    remember(conn, writer, llm, "User lives in Pune.")
    bogus = contradicts(uuid.uuid4())

    result = remember(conn, writer, llm, "User lives in Bengaluru.", msg="m2", classify=bogus)

    assert result.changes[0].relation == Relation.NEW
    reason = conn.execute(
        "SELECT relation_reason FROM provenance WHERE memory_id = %s",
        (result.changes[0].memory_id,),
    ).fetchone()[0]
    assert "wasn't shown" in reason


def test_audit_log_holds_no_fact_text(conn, writer, llm):
    old = remember(conn, writer, llm, "User lives in Pune.", confidence=0.6).changes[0]
    remember(
        conn,
        writer,
        llm,
        "User lives in Bengaluru.",
        confidence=0.95,
        msg="m2",
        classify=contradicts(old.memory_id),
    )

    dumped = " ".join(
        f"{reason} {payload}"
        for reason, payload in conn.execute("SELECT reason, payload_json::text FROM audit_log")
    )
    assert "Pune" not in dumped
    assert "Bengaluru" not in dumped


def test_chain_still_verifies_after_every_kind_of_write(conn, writer, llm, session):
    a = remember(conn, writer, llm, "User has a dog.").changes[0]
    remember(
        conn,
        writer,
        llm,
        "User has a dog.",
        msg="m2",
        classify=Classification(
            relation=Relation.DUPLICATE, target_memory_id=a.memory_id, reason="same"
        ),
    )
    remember(
        conn,
        writer,
        llm,
        "User has a beagle dog.",
        msg="m3",
        classify=Classification(
            relation=Relation.REFINES, target_memory_id=a.memory_id, reason="detail"
        ),
    )

    report = verify_log(session)

    assert report.ok
    assert report.entries_checked == 4


def test_a_failed_audit_write_leaves_no_memory_behind(conn, writer, llm, monkeypatch):
    def broken_append(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(write, "append_entry", broken_append)

    with pytest.raises(RuntimeError):
        remember(conn, writer, llm, "User lives in Pune.")

    assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM provenance").fetchone()[0] == 0


def test_older_extraction_prompt_can_be_pinned_and_is_recorded(conn, llm):
    pinned = MemoryWriter(
        llm, HashingEmbedder(), Settings(_env_file=None), extract_version="extract-v2"
    )

    remember(conn, pinned, llm, "User lives in Pune.")

    version = conn.execute("SELECT prompt_version FROM provenance").fetchone()[0]
    assert version == "extract-v2/classify-v3"


def test_unknown_extraction_prompt_is_rejected(llm):
    with pytest.raises(ValueError, match="unknown extraction prompt"):
        MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None), extract_version="v99")


class RacingLLM(ScriptedLLM):
    """While the classifier 'thinks', another add supersedes the memory it will name."""

    def __init__(self, conn, *responses):
        super().__init__(*responses)
        self.conn = conn
        self.race_on: object | None = None

    def generate(self, *, system, user, schema):
        if issubclass(schema, Classification) and self.race_on is not None:
            PostgresSession(self.conn).memories.close_memory(self.race_on, "superseded")
            self.race_on: object | None = None
        return super().generate(system=system, user=user, schema=schema)


def test_a_target_changed_during_classification_is_not_superseded_twice(conn):
    llm = RacingLLM(conn)
    writer = MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))
    old = remember(conn, writer, llm, "User lives in Pune.").changes[0].memory_id

    llm.race_on = old
    change = remember(
        conn,
        writer,
        llm,
        "User lives in Pune, in Kothrud.",
        classify=Classification(relation=Relation.REFINES, target_memory_id=old, reason="more"),
        msg="m2",
    ).changes[0]

    # Compared again after the race: nothing current is left, so it's simply new.
    assert change.relation == Relation.NEW
    assert change.previous_memory_id is None
    successors = conn.execute(
        "SELECT count(*) FROM memories WHERE previous_version_id = %s", (old,)
    ).fetchone()[0]
    assert successors == 0
