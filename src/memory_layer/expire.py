"""Run expiry and retention once (memory/retention.py):

    uv run python -m memory_layer.expire

The API already does this every MEMORY_LAYER_EXPIRE_EVERY_MINUTES (15), so run it on a
schedule only with that set to 0, or to apply a change at once. Search already hides
expired memories; this erases their content, the same way forget does, with an EXPIRE
audit entry for each memory or document, and one per user for turns.
"""

from memory_layer.config import get_settings
from memory_layer.graph_rebuild import graph_from_settings
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.retention import run_expiry
from memory_layer.storage import script_session


def main() -> None:
    settings = get_settings()
    graph = graph_from_settings(settings) if settings.graph_enabled else NoGraph()
    try:
        with script_session(settings) as session:
            run = run_expiry(session, settings=settings, graph=graph, actor="expiry-job")
    finally:
        graph.close()
    print(run.summary())


if __name__ == "__main__":
    main()
