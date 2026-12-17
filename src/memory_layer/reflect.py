"""Derive observations from users' memories. Run it on a schedule:

    uv run python -m memory_layer.reflect --user asha
    uv run python -m memory_layer.reflect --all --since 1d

See memory_layer.memory.reflect for what reflection does.
"""

import argparse
import re
from datetime import timedelta

from memory_layer.config import get_settings
from memory_layer.embeddings import SentenceTransformerEmbedder
from memory_layer.graph_rebuild import graph_from_settings
from memory_layer.llm.factory import build_llm
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.reflect import reflect
from memory_layer.memory.write import MemoryWriter
from memory_layer.storage import script_session


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Derive observations from memories.")
    who = parser.add_mutually_exclusive_group(required=True)
    who.add_argument("--user", action="append", help="repeatable")
    who.add_argument("--all", action="store_true", help="every user with recent memories")
    parser.add_argument("--since", default="1d", help="with --all: e.g. 6h, 1d, 7d")
    args = parser.parse_args(argv)
    since = re.fullmatch(r"(\d+)([hd])", args.since)
    if args.all and since is None:
        parser.error(f"--since: expected e.g. 6h or 1d, got {args.since!r}")

    settings = get_settings()
    # Observations go into the entity graph like any other memory when it's enabled.
    graph = graph_from_settings(settings) if settings.graph_enabled else NoGraph()
    writer = MemoryWriter(
        build_llm(settings),
        SentenceTransformerEmbedder(settings.embedding_model, settings.embedding_revision),
        settings,
        extract_version=settings.extract_version,
        graph=graph,
    )
    try:
        with script_session(settings) as session:
            users = args.user
            if args.all and since is not None:
                amount, unit = since.groups()
                hours = int(amount) * (1 if unit == "h" else 24)
                users = session.memories.recently_active_users(timedelta(hours=hours))
            for user_id in users:
                outcome = reflect(session, writer, user_id, actor="reflect-job")
                print(f"{user_id}: {outcome.kept} of {outcome.proposed} observations kept")
    finally:
        graph.close()


if __name__ == "__main__":
    main()
