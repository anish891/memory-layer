"""Offline stand-ins for the LLM and the embedding model."""

import hashlib
import re
from collections import defaultdict, deque

import numpy as np
from pydantic import BaseModel

from memory_layer.embeddings import EMBEDDING_DIM


class ScriptedLLM:
    """Returns queued responses in order, one queue per output schema, and records
    every call. Fails loudly if the code asks for something the test didn't script."""

    model_name = "scripted-test-model"

    def __init__(self, *responses: BaseModel) -> None:
        self._queues: dict[type, deque] = defaultdict(deque)
        self.calls: list[tuple[type, str]] = []
        self.queue(*responses)

    def queue(self, *responses: BaseModel) -> None:
        for response in responses:
            self._queues[type(response)].append(response)

    def generate(self, *, system: str, user: str, schema: type[BaseModel]):
        self.calls.append((schema, user))
        # A response scripted as a base schema (Classification) also answers a call
        # for a newer subclass (ClassificationV3), taking its defaults.
        queue = self._queues[schema] or next(
            (q for t, q in self._queues.items() if q and issubclass(schema, t)), None
        )
        if not queue:
            raise AssertionError(f"unscripted LLM call for {schema.__name__}:\n{user}")
        return schema.model_validate(queue.popleft().model_dump())

    def calls_for(self, schema: type) -> int:
        return sum(1 for called, _ in self.calls if issubclass(called, schema))


class HashingEmbedder:
    """Bag-of-words vectors: texts sharing words point the same way. Deterministic,
    instant, and good enough to exercise similarity search."""

    def embed(self, texts: list[str]) -> np.ndarray:
        vectors = np.zeros((len(texts), EMBEDDING_DIM), dtype=np.float32)
        for row, text in enumerate(texts):
            for word in re.findall(r"[a-z0-9]+", text.lower()):
                bucket = int(hashlib.md5(word.encode()).hexdigest(), 16) % EMBEDDING_DIM
                vectors[row, bucket] += 1.0
            vectors[row] /= np.linalg.norm(vectors[row]) or 1.0
        return vectors


class FakeGraph:
    """Records what the code asks of the graph; can be told to fail or give bonuses."""

    name = "fake"

    def __init__(self, bonuses=None, fail=False):
        self.bonuses = bonuses or {}
        self.fail = fail
        self.recorded = []  # (memory_id, scope, entities)
        self.dropped = []
        self.forgotten = []

    def record_memory(self, memory_id, scope, entities):
        self._maybe_fail()
        self.recorded.append((memory_id, scope, entities))

    def drop_memories(self, memory_ids):
        self._maybe_fail()
        self.dropped.extend(memory_ids)

    def forget_user(self, user_id):
        self._maybe_fail()
        self.forgotten.append(user_id)

    def neighbour_bonus(self, candidates, seeds):
        return {m.id: self.bonuses[m.text] for m in candidates if m.text in self.bonuses}

    def _maybe_fail(self):
        if self.fail:
            from memory_layer.memory.graph import GraphError

            raise GraphError("graph is down")


def use_connection(app, conn) -> None:
    """Point every database dependency of a test app at a session on the test's
    connection (one transaction, rolled back after the test)."""
    from contextlib import nullcontext

    from memory_layer.db import get_session, get_sessions
    from memory_layer.storage.postgres import PostgresSession

    session = PostgresSession(conn)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_sessions] = lambda: lambda: nullcontext(session)
