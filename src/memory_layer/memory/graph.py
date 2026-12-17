"""The entity graph: which memories mention which people, places and things.

Postgres is the source of truth; the graph is a derived index that can be rebuilt
from it at any time (python -m memory_layer.graph_rebuild). It holds only current
memories (active or conflicted). Entity names are personal data, so forgetting a user
deletes their nodes here too.

Search uses it for one signal: a memory gets a bonus for being close, in the graph, to
the memories that match the query best.
"""

import logging
import math
import re
import time
from itertools import combinations
from typing import LiteralString, Protocol
from uuid import UUID

from neo4j import Driver, GraphDatabase
from neo4j.exceptions import DriverError, Neo4jError

from memory_layer.memory.models import MemoryRecord, Scope

log = logging.getLogger(__name__)

# How much a link through the graph is worth, before weighting by rarity.
DIRECT_BONUS = 1.0  # shares an entity with a top match
INDIRECT_BONUS = 0.5  # one CO_OCCURS hop away from a top match's entity
CONNECT_TIMEOUT_SECONDS = 3.0
# After a failure, don't try again for this long: each attempt costs a timeout.
RETRY_AFTER_SECONDS = 30.0


class GraphError(RuntimeError):
    pass


class GraphStore(Protocol):
    name: str

    def record_memory(self, memory_id: UUID, scope: Scope, entities: list[str]) -> None: ...

    def drop_memories(self, memory_ids: list[UUID]) -> None: ...

    def forget_user(self, user_id: str) -> None: ...

    def neighbour_bonus(
        self, candidates: list[MemoryRecord], seeds: list[MemoryRecord]
    ) -> dict[UUID, float]:
        """Bonus in 0..1 per candidate id. Missing ids count as 0."""
        ...


class NoGraph:
    """Graph switched off: nothing is stored and every bonus is 0."""

    name = "none"

    def record_memory(self, memory_id: UUID, scope: Scope, entities: list[str]) -> None:
        pass

    def drop_memories(self, memory_ids: list[UUID]) -> None:
        pass

    def forget_user(self, user_id: str) -> None:
        pass

    def close(self) -> None:
        pass

    def neighbour_bonus(
        self, candidates: list[MemoryRecord], seeds: list[MemoryRecord]
    ) -> dict[UUID, float]:
        return {}


class Neo4jGraph:
    name = "neo4j"

    def __init__(
        self,
        url: str,
        user: str,
        password: str,
        namespace: str,
        *,
        driver: Driver | None = None,
    ) -> None:
        # The driver's defaults retry an unreachable server for about a minute per call,
        # which would stall every search and add during a Neo4j outage. The graph is
        # optional, so give up in seconds and carry on without it.
        self._driver = driver or GraphDatabase.driver(
            url,
            auth=(user, password),
            connection_timeout=CONNECT_TIMEOUT_SECONDS,
            connection_acquisition_timeout=CONNECT_TIMEOUT_SECONDS,
            max_transaction_retry_time=CONNECT_TIMEOUT_SECONDS,
        )
        self._ns = namespace
        self._schema_ready = False
        self._down_until = 0.0

    def close(self) -> None:
        self._driver.close()

    def record_memory(self, memory_id: UUID, scope: Scope, entities: list[str]) -> None:
        names = _unique_entities(entities)
        params = {
            "id": str(memory_id),
            "ns": self._ns,
            "user_id": scope.user_id,
            "scope": _entity_scope(scope),
            "entities": [{"key": key, "name": name} for key, name in names.items()],
        }
        self._run(
            """
            MERGE (m:Memory {id: $id})
            SET m.ns = $ns, m.user_id = $user_id, m.scope = $scope
            WITH m
            UNWIND $entities AS ent
            MERGE (e:Entity {ns: $ns, scope: $scope, key: ent.key})
              ON CREATE SET e.name = ent.name, e.user_id = $user_id
            MERGE (m)-[:MENTIONS]->(e)
            """,
            **params,
        )
        pairs = [list(pair) for pair in combinations(sorted(names), 2)]
        if pairs:
            self._run(
                """
                UNWIND $pairs AS pair
                MATCH (a:Entity {ns: $ns, scope: $scope, key: pair[0]})
                MATCH (b:Entity {ns: $ns, scope: $scope, key: pair[1]})
                MERGE (a)-[r:CO_OCCURS]-(b)
                  ON CREATE SET r.weight = 1
                  ON MATCH SET r.weight = r.weight + 1
                """,
                ns=self._ns,
                scope=params["scope"],
                pairs=pairs,
            )

    def drop_memories(self, memory_ids: list[UUID]) -> None:
        """Remove memories that are no longer current, and entities left with none."""
        if not memory_ids:
            return
        self._run(
            """
            MATCH (m:Memory {ns: $ns}) WHERE m.id IN $ids
            OPTIONAL MATCH (m)-[:MENTIONS]->(e:Entity)
            WITH collect(DISTINCT m) AS memories, collect(DISTINCT e) AS entities
            FOREACH (m IN memories | DETACH DELETE m)
            WITH entities
            UNWIND entities AS e
            WITH e WHERE NOT (e)<-[:MENTIONS]-()
            DETACH DELETE e
            """,
            ns=self._ns,
            ids=[str(i) for i in memory_ids],
        )

    def forget_user(self, user_id: str) -> None:
        # One label per statement, so each can use its owner index rather than scan
        # every node in the database.
        for statement in (
            "MATCH (m:Memory {ns: $ns, user_id: $user_id}) DETACH DELETE m",
            "MATCH (e:Entity {ns: $ns, user_id: $user_id}) DETACH DELETE e",
        ):
            self._run(statement, ns=self._ns, user_id=user_id)

    def clear_namespace(self) -> None:
        self._run("MATCH (n {ns: $ns}) DETACH DELETE n", ns=self._ns)

    def neighbour_bonus(
        self, candidates: list[MemoryRecord], seeds: list[MemoryRecord]
    ) -> dict[UUID, float]:
        if not candidates or not seeds:
            return {}
        ids = list({str(m.id) for m in [*candidates, *seeds]})
        try:
            mentions = self._run(
                """
                UNWIND $ids AS mid
                MATCH (:Memory {id: mid})-[:MENTIONS]->(e:Entity)
                RETURN mid, elementId(e) AS entity,
                       COUNT { (e)<-[:MENTIONS]-(:Memory) } AS memories,
                       COUNT { (:Memory {ns: e.ns, scope: e.scope}) } AS scope_memories
                """,
                ids=ids,
            )
            entity_ids = list({r["entity"] for r in mentions})
            links = self._run(
                """
                MATCH (a:Entity)-[:CO_OCCURS]-(b:Entity)
                WHERE elementId(a) IN $entities AND elementId(b) IN $entities
                RETURN elementId(a) AS a, elementId(b) AS b
                """,
                entities=entity_ids,
            )
        except GraphError as exc:
            # Ranking without the graph beats failing the search.
            log.warning("graph unavailable, search continues without it: %s", exc)
            return {}

        entities_of: dict[str, set[str]] = {}
        rarity_of: dict[str, float] = {}
        for r in mentions:
            entities_of.setdefault(r["mid"], set()).add(r["entity"])
            rarity_of[r["entity"]] = rarity(r["memories"], r["scope_memories"])
        bonuses = score_neighbours(
            entities_of,
            candidate_ids=[str(m.id) for m in candidates],
            seed_ids=[str(m.id) for m in seeds],
            rarity_of=rarity_of,
            links={frozenset((r["a"], r["b"])) for r in links},
        )
        return {UUID(mid): bonus for mid, bonus in bonuses.items()}

    def _run(self, query: LiteralString, **params):
        if time.monotonic() < self._down_until:
            raise GraphError("Neo4j failed recently; not retrying yet")
        try:
            self._ensure_schema()
            return self._driver.execute_query(query, params, database_="neo4j").records
        except (Neo4jError, DriverError) as exc:
            self._down_until = time.monotonic() + RETRY_AFTER_SECONDS
            raise GraphError(f"Neo4j request failed: {exc}") from exc

    def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        for statement in (
            "CREATE CONSTRAINT memory_id IF NOT EXISTS FOR (m:Memory) REQUIRE m.id IS UNIQUE",
            "CREATE INDEX entity_lookup IF NOT EXISTS FOR (e:Entity) ON (e.ns, e.scope, e.key)",
            "CREATE INDEX node_owner IF NOT EXISTS FOR (e:Entity) ON (e.ns, e.user_id)",
            "CREATE INDEX memory_scope IF NOT EXISTS FOR (m:Memory) ON (m.ns, m.scope)",
            "CREATE INDEX memory_owner IF NOT EXISTS FOR (m:Memory) ON (m.ns, m.user_id)",
        ):
            self._driver.execute_query(statement, database_="neo4j")
        self._schema_ready = True


def _entity_scope(scope: Scope) -> str:
    """Entities are shared across a user's sessions, never across users."""
    if scope.user_id:
        return f"user:{scope.user_id}"
    if scope.agent_id:
        return f"agent:{scope.agent_id}"
    return f"session:{scope.session_id}"


def _unique_entities(entities: list[str]) -> dict[str, str]:
    """key -> display name. "Pune", " pune " and "PUNE" are one entity."""
    names: dict[str, str] = {}
    for name in entities:
        key = re.sub(r"\s+", " ", name).strip().lower()
        if key and key not in names:
            names[key] = name.strip()
    return names


# --- Scoring (pure; Neo4j only supplies the counts) ----------------------------------


def rarity(memories_mentioning: int, memories_in_scope: int) -> float:
    """0..1: how much sharing this entity says. An entity in nearly every memory (the
    user's own name) says almost nothing; one in a single memory says the most.
    Inverse document frequency, scaled so the rarest possible entity scores 1."""
    if memories_in_scope <= 1 or memories_mentioning <= 0:
        return 0.0
    share = memories_mentioning / memories_in_scope
    return max(0.0, min(1.0, -math.log(share) / math.log(memories_in_scope)))


def score_neighbours(
    entities_of: dict[str, set[str]],
    *,
    candidate_ids: list[str],
    seed_ids: list[str],
    rarity_of: dict[str, float],
    links: set[frozenset[str]],
) -> dict[str, float]:
    """Bonus per candidate: the rarest entity it shares with another top match
    (direct), or half the rarity of a co-occurrence link to one (indirect)."""
    bonuses = {}
    for cid in candidate_ids:
        own = entities_of.get(cid, set())
        theirs = set().union(*(entities_of.get(s, set()) for s in seed_ids if s != cid))
        direct = max((rarity_of[e] for e in own & theirs), default=0.0)
        indirect = max(
            (
                min(rarity_of[a], rarity_of[b])
                for a in own - theirs
                for b in theirs
                if frozenset((a, b)) in links
            ),
            default=0.0,
        )
        bonus = max(DIRECT_BONUS * direct, INDIRECT_BONUS * indirect)
        if bonus > 0:
            bonuses[cid] = round(bonus, 6)
    return bonuses
