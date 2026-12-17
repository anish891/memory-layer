"""How add, search and forget use the graph, with a fake graph (no Neo4j needed)."""

import pytest
from fakes import FakeGraph, HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient
from seeding import ASHA, seed

from memory_layer.config import Settings
from memory_layer.main import create_app
from memory_layer.memory.forget import forget_user
from memory_layer.memory.graph import GraphError
from memory_layer.memory.models import (
    Classification,
    ExtractedFact,
    Extraction,
    Message,
    Relation,
)
from memory_layer.memory.search import MemorySearcher
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.memories import get_graph
from memory_layer.storage.postgres import PostgresSession


@pytest.fixture
def llm():
    return ScriptedLLM()


def add(conn, writer, llm, text, entities, *, msg="m1", relation=None, target=None):
    session = PostgresSession(conn)
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(text=text, entities=entities, confidence=0.9, source_message_id=msg)
            ]
        )
    )
    if relation:
        llm.queue(Classification(relation=relation, target_memory_id=target, reason="test"))
    messages = [Message(id=msg, role="user", content=text)]
    return writer.add(session, messages, ASHA, actor="test").changes[0]


# --- add -----------------------------------------------------------------------------


def test_new_memory_is_recorded_with_its_entities(conn, llm):
    graph = FakeGraph()
    writer = MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None), graph=graph)

    change = add(conn, writer, llm, "Asha lives in Pune.", ["Asha", "Pune"])

    assert graph.recorded == [(change.memory_id, ASHA, ["Asha", "Pune"])]
    assert graph.dropped == []


def test_refinement_swaps_the_old_memory_for_the_new(conn, llm):
    graph = FakeGraph()
    writer = MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None), graph=graph)
    old = add(conn, writer, llm, "Asha has a dog.", ["dog"])

    new = add(
        conn,
        writer,
        llm,
        "Asha has a beagle named Bruno.",
        ["Bruno"],
        msg="m2",
        relation=Relation.REFINES,
        target=old.memory_id,
    )

    assert graph.dropped == [old.memory_id]
    assert graph.recorded[-1][0] == new.memory_id


def test_duplicate_leaves_the_graph_alone(conn, llm):
    graph = FakeGraph()
    writer = MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None), graph=graph)
    first = add(conn, writer, llm, "Asha lives in Pune.", ["Pune"])

    add(
        conn,
        writer,
        llm,
        "Asha lives in Pune.",
        ["Pune"],
        msg="m2",
        relation=Relation.DUPLICATE,
        target=first.memory_id,
    )

    assert len(graph.recorded) == 1


def test_a_graph_outage_does_not_lose_the_memory(conn, llm):
    writer = MemoryWriter(
        llm, HashingEmbedder(), Settings(_env_file=None), graph=FakeGraph(fail=True)
    )

    change = add(conn, writer, llm, "Asha lives in Pune.", ["Pune"])

    status = conn.execute("SELECT status FROM memories WHERE id = %s", (change.memory_id,))
    assert status.fetchone()[0] == "active"


# --- search --------------------------------------------------------------------------


def test_graph_bonus_shows_in_the_breakdown_and_breaks_ties(conn, session):
    # Equally similar to the query, so only the graph separates them. (With a weight of
    # 0.1 the bonus nudges ranking; it can't outvote a clearly better text match.)
    seed(conn, "Asha likes green tea.")
    seed(conn, "Asha loves green tea.")
    graph = FakeGraph(bonuses={"Asha loves green tea.": 1.0})
    searcher = MemorySearcher(HashingEmbedder(), graph, Settings(_env_file=None))

    hits = searcher.search(session, "green tea", ASHA, actor="test").hits

    assert hits[0].memory.text == "Asha loves green tea."
    assert hits[0].breakdown.graph == 1.0
    assert hits[1].breakdown.graph == 0.0


# --- forget --------------------------------------------------------------------------


def test_forget_purges_the_graph_and_says_so(conn, session):
    seed(conn, "Asha lives in Pune.")
    graph = FakeGraph()

    receipt = forget_user(session, "asha", reason="ticket 1", actor="test", graph=graph)

    assert graph.forgotten == ["asha"]
    assert receipt.graph_purged is True


def test_forget_without_a_graph_says_nothing_was_purged(conn, session):
    receipt = forget_user(session, "asha", reason="ticket 1", actor="test")

    assert receipt.graph_purged is False


def test_forget_is_all_or_nothing_when_the_graph_is_down(conn, session):
    memory_id = seed(conn, "Asha lives in Pune.")

    with pytest.raises(GraphError):
        forget_user(session, "asha", reason="ticket 1", actor="test", graph=FakeGraph(fail=True))

    status, text = conn.execute(
        "SELECT status, text FROM memories WHERE id = %s", (memory_id,)
    ).fetchone()
    assert (status, text) == ("active", "Asha lives in Pune.")
    assert conn.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 0


def test_forget_endpoint_reports_a_graph_outage(conn):
    seed(conn, "Asha lives in Pune.")
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_graph] = lambda: FakeGraph(fail=True)

    response = TestClient(app).post("/scopes/asha/forget", json={"reason": "ticket 1"})

    assert response.status_code == 503
    assert "nothing was forgotten" in response.json()["detail"]
