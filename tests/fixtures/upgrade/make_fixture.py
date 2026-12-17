"""Fill a database the way a release left it, for tests/db/test_upgrade.py.

Run it with the *release's own* code, against an empty database:

    git worktree add /tmp/old v0.10.0 && cd /tmp/old && uv sync
    MEMORY_LAYER_DATABASE_URL=postgresql://.../memory_layer_fixture \\
        uv run python /path/to/tests/fixtures/upgrade/make_fixture.py
    pg_dump --no-owner --no-privileges --inserts ... > tests/fixtures/upgrade/v0.10.0.sql

It migrates, then uses that release's write path (with a scripted LLM and the test
hashing embedder, so no network) to leave what a real deployment holds: memories in
every status, versions, provenance, turns, ACCESS entries from searches, a document
with chunks, an import, a connector, an API key, and a forgotten user's tombstones.
Only APIs every release since 0.10.0 has are used.
"""

import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path.cwd() / "tests"))  # the release's own fakes

from fakes import HashingEmbedder, ScriptedLLM

from memory_layer.auth import create_key
from memory_layer.config import Settings
from memory_layer.memory.connectors import create_connector
from memory_layer.memory.documents import DocumentIngester, DocumentInput
from memory_layer.memory.forget import forget_user
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.imports import import_source
from memory_layer.memory.models import (
    Classification,
    ClassificationV3,
    ExtractedFact,
    Extraction,
    Message,
    Relation,
    Scope,
)
from memory_layer.memory.search import MemorySearcher
from memory_layer.memory.write import MemoryWriter
from memory_layer.storage import open_storage

SETTINGS = Settings(_env_file=None, database_url=os.environ["MEMORY_LAYER_DATABASE_URL"])
ASHA, RAVI = Scope(user_id="acme:asha"), Scope(user_id="acme:ravi")


def fact(text, message_id, confidence=0.9):
    return Extraction(
        facts=[ExtractedFact(text=text, confidence=confidence, source_message_id=message_id)]
    )


def new():
    return Classification(relation=Relation.NEW, reason="unrelated")


def main() -> None:
    storage = open_storage(SETTINGS)
    storage.migrate()
    db = storage.session
    llm = ScriptedLLM()
    embedder = HashingEmbedder()
    writer = MemoryWriter(llm, embedder, SETTINGS)

    def say(scope, message_id, text, *answers):
        llm.queue(*answers)
        writer.add(
            db,
            [Message(id=message_id, role="user", content=text, timestamp="2026-11-01 10:00")],
            scope,
            "fixture",
        )

    say(ASHA, "m1", "I live in Pune.", fact("User lives in Pune.", "m1"), new())
    say(ASHA, "m2", "I like masala chai.", fact("User likes masala chai.", "m2"), new())
    say(ASHA, "m3", "I work at Acme as a designer.", fact("User works at Acme.", "m3"), new())
    # A move: the Pune memory is superseded by a new version (CONTRADICTS, an update).
    with db() as session:
        (pune,) = session.conn.execute(
            "SELECT id FROM memories WHERE text = 'User lives in Pune.'"
        ).fetchone()
    say(
        ASHA,
        "m4",
        "I moved to Mumbai last week.",
        fact("User lives in Mumbai.", "m4"),
        ClassificationV3(
            relation=Relation.CONTRADICTS,
            target_memory_id=pune,
            reason="moved",
            update=True,
        ),
    )
    say(RAVI, "r1", "My account number ends 4421.", fact("User has an account.", "r1"), new())
    say(RAVI, "r2", "I prefer email over calls.", fact("User prefers email.", "r2"), new())

    searcher = MemorySearcher(embedder, NoGraph(), SETTINGS)
    with db() as session:
        searcher.search(session, "where does the user live", ASHA, actor="fixture", k=5)
        searcher.search(session, "chai", ASHA, actor="fixture", k=5, turns_k=2)
        searcher.search(session, None, ASHA, actor="fixture", k=10)  # a listing

    ingester = DocumentIngester(embedder, SETTINGS)
    with db() as session:
        ingester.ingest(
            session,
            ASHA,
            DocumentInput(
                text="# Refunds\nRefunds take 14 days.\n\n# Shipping\nOrders ship in 2 days."
            ),
            source_type="text",
            actor="fixture",
            external_id="kb:policy",
            title="Acme policy",
        )

    llm.queue(fact("User ordered a blue kettle.", "e1"), new())
    import_source(
        db,
        writer,
        scope=ASHA,
        source_id="gmail:thread-1",
        kind="email",
        version="1",
        messages=[Message(id="e1", role="user", content="Please send the blue kettle.")],
        observed_at=datetime(2026, 10, 30, tzinfo=UTC),
        actor="fixture",
    )

    with db() as session:
        create_connector(session, ASHA, type="gmail", name="Asha's inbox", actor="fixture")
        create_key(
            session, name="fixture-agent", role="agent", user_prefix="acme:", actor="fixture"
        )
        forget_user(session, "acme:ravi", reason="fixture: erasure request", actor="fixture")
    storage.close()
    print("fixture written")


if __name__ == "__main__":
    main()
