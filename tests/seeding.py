"""Put memories straight into the database, skipping the LLM write path."""

from uuid import UUID

from fakes import HashingEmbedder

from memory_layer.memory.models import Scope
from memory_layer.storage.postgres import PostgresSession

ASHA = Scope(user_id="asha")
_embedder = HashingEmbedder()


def seed(conn, text, *, scope=ASHA, confidence=0.9, status="active", age_days=0) -> UUID:
    session = PostgresSession(conn)
    memory_id = session.memories.insert_memory(
        scope=scope,
        text=text,
        entities=[],
        embedding=_embedder.embed([text])[0],
        confidence=confidence,
        status=status,
    )
    if age_days:
        conn.execute(
            """UPDATE memories
               SET created_at = now() - make_interval(days => %s),
                   valid_from = now() - make_interval(days => %s)
               WHERE id = %s""",
            (age_days, age_days, memory_id),
        )
    return memory_id
