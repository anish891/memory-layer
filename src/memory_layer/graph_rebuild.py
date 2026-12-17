"""Rebuild the entity graph from the database.

    uv run python -m memory_layer.graph_rebuild

The database is the source of truth. Run this after enabling the graph on existing data,
or whenever a warning said the graph fell behind (add and search keep working when
Neo4j is down; they just stop updating or using it). Only the configured namespace
is replaced.
"""

from memory_layer.config import Settings, get_settings
from memory_layer.memory.graph import Neo4jGraph
from memory_layer.storage import Session, script_session


def rebuild(session: Session, graph: Neo4jGraph) -> int:
    graph.clear_namespace()
    count = 0
    for memory_id, scope, entities in session.memories.current_for_graph():
        graph.record_memory(memory_id, scope, entities)
        count += 1
    return count


def graph_from_settings(settings: Settings) -> Neo4jGraph:
    return Neo4jGraph(
        settings.neo4j_url,
        settings.neo4j_user,
        settings.neo4j_password.get_secret_value(),
        settings.graph_namespace,
    )


def main() -> None:
    settings = get_settings()
    graph = graph_from_settings(settings)
    try:
        with script_session(settings) as session:
            count = rebuild(session, graph)
    finally:
        graph.close()
    print(f"graph namespace {settings.graph_namespace!r} rebuilt from {count} memories")


if __name__ == "__main__":
    main()
