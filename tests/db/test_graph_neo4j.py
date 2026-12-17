"""The Neo4j graph store against a real Neo4j.

Skipped when Neo4j isn't reachable, unless REQUIRE_GRAPH=1 (as in CI). Point it
elsewhere with TEST_NEO4J_URL / TEST_NEO4J_PASSWORD. Every test uses its own
namespace and removes it afterwards.
"""

import os
import time
import uuid
from datetime import UTC, datetime

import pytest
from neo4j import GraphDatabase
from neo4j.exceptions import DriverError, Neo4jError
from seeding import seed

from memory_layer.graph_rebuild import rebuild
from memory_layer.memory.graph import INDIRECT_BONUS, GraphError, Neo4jGraph, rarity
from memory_layer.memory.models import MemoryRecord, Scope

URL = os.environ.get("TEST_NEO4J_URL", "bolt://localhost:7687")
PASSWORD = os.environ.get("TEST_NEO4J_PASSWORD", "memory-layer-dev")
ASHA = Scope(user_id="asha")
RAVI = Scope(user_id="ravi")


@pytest.fixture(scope="module")
def driver():
    driver = GraphDatabase.driver(URL, auth=("neo4j", PASSWORD))
    try:
        driver.verify_connectivity()
    except (Neo4jError, DriverError) as exc:
        driver.close()
        if os.environ.get("REQUIRE_GRAPH") == "1":
            raise
        pytest.skip(f"Neo4j not reachable ({exc.__class__.__name__}); start --profile graph")
    yield driver
    driver.close()


@pytest.fixture
def graph(driver):
    store = Neo4jGraph(URL, "neo4j", PASSWORD, f"test-{uuid.uuid4().hex[:8]}", driver=driver)
    yield store
    store.clear_namespace()


def memory(memory_id, text="x"):
    """A minimal MemoryRecord; the graph only reads its id."""
    now = datetime.now(UTC)
    return MemoryRecord(
        id=memory_id,
        user_id="asha",
        agent_id=None,
        session_id=None,
        text=text,
        entities=[],
        confidence=0.9,
        status="active",
        version=1,
        previous_version_id=None,
        valid_from=now,
        valid_to=None,
        created_at=now,
        last_accessed_at=None,
        access_count=0,
        forgotten_at=None,
        kind="fact",
        item_state=None,
        due_date=None,
        owed_by=None,
        closed_at=None,
        closed_note=None,
        original_text=None,
        language=None,
        metadata={},
        expires_at=None,
    )


def count(graph, label, **props):
    where = " AND ".join(f"n.{key} = ${key}" for key in props)
    query = f"MATCH (n:{label}) WHERE n.ns = $ns" + (f" AND {where}" if where else "")
    return len(graph._run(query + " RETURN n", ns=graph._ns, **props))


def test_shared_entity_gives_a_direct_bonus(graph):
    seed_id, related, unrelated = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    graph.record_memory(seed_id, ASHA, ["Melanie", "pottery"])
    graph.record_memory(related, ASHA, ["Melanie", "kids"])
    graph.record_memory(unrelated, ASHA, ["Pune"])

    bonus = graph.neighbour_bonus(
        [memory(seed_id), memory(related), memory(unrelated)], seeds=[memory(seed_id)]
    )

    # "Melanie" is in 2 of the 3 memories, so sharing it is worth its rarity.
    assert bonus == {related: pytest.approx(rarity(2, 3))}


def test_co_occurring_entity_gives_a_smaller_bonus(graph):
    seed_id, other, two_hop = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    graph.record_memory(seed_id, ASHA, ["Melanie"])
    graph.record_memory(other, ASHA, ["Melanie", "pottery class"])  # links the two
    graph.record_memory(two_hop, ASHA, ["pottery class"])

    bonus = graph.neighbour_bonus([memory(two_hop)], seeds=[memory(seed_id)])

    assert bonus == {two_hop: pytest.approx(INDIRECT_BONUS * rarity(2, 3))}


def test_entity_names_are_normalised(graph):
    graph.record_memory(uuid.uuid4(), ASHA, ["Pune", " pune ", "PUNE"])

    assert count(graph, "Entity") == 1


def test_users_never_share_entities(graph):
    asha_seed, ravi_memory = uuid.uuid4(), uuid.uuid4()
    graph.record_memory(asha_seed, ASHA, ["Pune"])
    graph.record_memory(ravi_memory, RAVI, ["Pune"])

    assert count(graph, "Entity") == 2
    assert graph.neighbour_bonus([memory(ravi_memory)], seeds=[memory(asha_seed)]) == {}


def test_dropping_a_memory_removes_entities_nobody_mentions_any_more(graph):
    old, kept = uuid.uuid4(), uuid.uuid4()
    graph.record_memory(old, ASHA, ["dog", "Pune"])
    graph.record_memory(kept, ASHA, ["Pune"])

    graph.drop_memories([old])

    assert count(graph, "Memory") == 1
    assert {
        r["n"]["key"] for r in graph._run("MATCH (n:Entity {ns: $ns}) RETURN n", ns=graph._ns)
    } == {"pune"}


def test_forget_user_removes_their_nodes_only(graph):
    graph.record_memory(uuid.uuid4(), ASHA, ["Pune", "Acme"])
    graph.record_memory(uuid.uuid4(), RAVI, ["Chennai"])

    graph.forget_user("asha")

    assert count(graph, "Memory", user_id="asha") == 0
    assert count(graph, "Entity", user_id="asha") == 0
    assert count(graph, "Entity", user_id="ravi") == 1


def test_rare_shared_entity_outweighs_a_common_one(graph):
    seed_id, store_memory, gina_only = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    graph.record_memory(seed_id, ASHA, ["Gina", "clothing store"])
    graph.record_memory(store_memory, ASHA, ["Gina", "clothing store"])
    graph.record_memory(gina_only, ASHA, ["Gina"])
    for _ in range(5):  # Gina is in nearly everything
        graph.record_memory(uuid.uuid4(), ASHA, ["Gina"])

    bonus = graph.neighbour_bonus([memory(store_memory), memory(gina_only)], [memory(seed_id)])

    assert bonus[store_memory] > 0.5
    assert gina_only not in bonus  # Gina is in every memory: sharing her says nothing


def test_namespaces_are_isolated(graph, driver):
    other = Neo4jGraph(URL, "neo4j", PASSWORD, f"test-{uuid.uuid4().hex[:8]}", driver=driver)
    try:
        graph.record_memory(uuid.uuid4(), ASHA, ["Pune"])
        other.forget_user("asha")
        assert count(graph, "Entity") == 1
    finally:
        other.clear_namespace()


def test_rebuild_reflects_current_memories_only(graph, conn, session):
    current = seed(conn, "Asha lives in Pune.")
    old = seed(conn, "Asha lived in Delhi.", status="superseded")
    conn.execute("UPDATE memories SET entities = '{Pune}' WHERE id = %s", (current,))
    conn.execute("UPDATE memories SET entities = '{Delhi}' WHERE id = %s", (old,))
    graph.record_memory(uuid.uuid4(), ASHA, ["stale entity"])  # drift to be fixed

    assert rebuild(session, graph) == 1

    keys = {r["n"]["key"] for r in graph._run("MATCH (n:Entity {ns: $ns}) RETURN n", ns=graph._ns)}
    assert keys == {"pune"}


def test_unreachable_neo4j_fails_fast_and_search_carries_on():
    dead = Neo4jGraph("bolt://127.0.0.1:1", "neo4j", "x", "test-dead")
    try:
        with pytest.raises(GraphError):
            dead.forget_user("asha")  # forget must fail, never skip the graph

        started = time.monotonic()
        assert dead.neighbour_bonus([memory(uuid.uuid4())], [memory(uuid.uuid4())]) == {}
        assert time.monotonic() - started < 0.5  # backing off, not timing out again
    finally:
        dead.close()
