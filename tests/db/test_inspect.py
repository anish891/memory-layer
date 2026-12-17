"""explain and history on memories built through the real write path."""

import uuid

import pytest
from fakes import HashingEmbedder, ScriptedLLM
from seeding import ASHA

from memory_layer.config import Settings
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.inspect import explain, history
from memory_layer.memory.models import (
    Classification,
    ExtractedFact,
    Extraction,
    Message,
    Relation,
)
from memory_layer.memory.search import MemorySearcher
from memory_layer.memory.write import MemoryWriter
from memory_layer.storage.postgres import PostgresSession


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def writer(llm):
    return MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))


def say(conn, writer, llm, text, msg, *, confidence=0.9, relation=None, target=None):
    """The user says one thing; the scripted LLM extracts it as one fact."""
    session = PostgresSession(conn)
    llm.queue(
        Extraction(facts=[ExtractedFact(text=text, confidence=confidence, source_message_id=msg)])
    )
    if relation:
        llm.queue(Classification(relation=relation, target_memory_id=target, reason=f"{relation}"))
    messages = [Message(id=msg, role="user", content=f"I said: {text}")]
    return writer.add(session, messages, ASHA, actor="test").changes[0].memory_id


@pytest.fixture
def moved_city(conn, writer, llm):
    """Pune (0.6) -> refined -> contradicted by Bengaluru (0.95)."""
    pune = say(conn, writer, llm, "User lives in Pune.", "m1", confidence=0.6)
    pune_flat = say(
        conn,
        writer,
        llm,
        "User lives in a flat in Pune.",
        "m2",
        confidence=0.6,
        relation=Relation.REFINES,
        target=pune,
    )
    bengaluru = say(
        conn,
        writer,
        llm,
        "User lives in Bengaluru.",
        "m3",
        confidence=0.95,
        relation=Relation.CONTRADICTS,
        target=pune_flat,
    )
    return pune, pune_flat, bengaluru


# --- explain -------------------------------------------------------------------------


def test_explain_shows_sources_and_why(conn, moved_city, session):
    _, _, bengaluru = moved_city

    result = explain(session, bengaluru)

    assert result.memory.text == "User lives in Bengaluru."
    assert result.created_by == Relation.CONTRADICTS
    [source] = result.sources
    assert source.source_message_id == "m3"
    assert source.source_excerpt == "I said: User lives in Bengaluru."
    assert source.extractor_model == "scripted-test-model"
    assert source.relation_reason == "CONTRADICTS"


def test_explain_lists_conflicts_from_both_sides(conn, moved_city, session):
    _, pune_flat, bengaluru = moved_city

    newer, older = explain(session, bengaluru), explain(session, pune_flat)

    assert [c.id for c in newer.conflicts] == [pune_flat]
    assert newer.conflicts[0].status == "superseded"
    assert [c.id for c in older.conflicts] == [bengaluru]


def test_refinement_is_lineage_not_conflict(conn, moved_city, session):
    pune, pune_flat, _ = moved_city

    result = explain(session, pune_flat)

    assert result.previous_version.id == pune
    assert result.previous_version.relation == Relation.REFINES
    assert all(c.id != pune for c in result.conflicts)


def test_explain_reports_the_last_ranking(conn, moved_city, session):
    _, _, bengaluru = moved_city
    assert explain(session, bengaluru).last_ranking is None

    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))
    hit = searcher.search(session, "where does user live", ASHA, actor="test").hits[0]
    ranking = explain(session, hit.memory.id).last_ranking

    assert ranking.rank == 1
    assert ranking.breakdown == hit.breakdown


def test_explain_unknown_memory_is_none(conn, session):
    assert explain(session, uuid.uuid4()) is None


# --- history -------------------------------------------------------------------------


def test_history_returns_the_whole_chain_from_any_version(conn, moved_city, session):
    pune, pune_flat, bengaluru = moved_city

    for start in moved_city:
        result = history(session, start)
        assert [v.id for v in result.versions] == [pune, pune_flat, bengaluru]
        assert [v.version for v in result.versions] == [1, 2, 3]


def test_history_includes_every_audit_entry_in_order(conn, moved_city, session):
    pune, pune_flat, bengaluru = moved_city

    audit = history(session, pune_flat).audit

    assert [(e.action, e.memory_id) for e in audit] == [
        ("ADD", pune),
        ("SUPERSEDE", pune),
        ("UPDATE", pune_flat),
        ("ADD", bengaluru),
        ("SUPERSEDE", pune_flat),
    ]
    assert [e.seq for e in audit] == sorted(e.seq for e in audit)


def test_history_of_unknown_memory_is_none(conn, session):
    assert history(session, uuid.uuid4()) is None
