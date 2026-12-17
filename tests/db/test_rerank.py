"""Search with a cross-encoder re-scoring the formula's best candidates."""

import pytest
from fakes import HashingEmbedder
from seeding import ASHA, seed

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import iter_entries
from memory_layer.config import ScoreWeights, Settings
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.models import Message
from memory_layer.memory.search import MemorySearcher
from memory_layer.storage.postgres import PostgresSession

MODEL = "fake-cross-encoder"
WEIGHTS = ScoreWeights(cosine=0.2, rerank=0.25)


class WordReranker:
    """Scores a text 1.0 if it contains the word, else 0.1, and records what it saw."""

    def __init__(self, word: str) -> None:
        self.word = word
        self.calls: list[tuple[str, list[str]]] = []

    def score(self, query: str, texts: list[str]) -> list[float]:
        self.calls.append((query, texts))
        return [1.0 if self.word in text.lower() else 0.1 for text in texts]


def make_searcher(reranker, **settings):
    settings.setdefault("score_weights", WEIGHTS)
    return MemorySearcher(
        HashingEmbedder(),
        NoGraph(),
        Settings(_env_file=None, rerank_model=MODEL, **settings),
        reranker,
    )


def search(conn, searcher, query, **kwargs):
    return searcher.search(PostgresSession(conn), query, ASHA, actor="test", **kwargs)


def turns(session, texts):
    messages = [Message(id=f"t{i}", role="user", content=t) for i, t in enumerate(texts)]
    session.turns.insert_turns(ASHA, messages, HashingEmbedder().embed(texts))


def test_the_cross_encoder_can_lift_a_weaker_text_match(conn):
    plain = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))
    seed(conn, "User lives in Pune.")
    seed(conn, "User moved to a flat near the river last spring.")
    query = "where does the user live"
    assert search(conn, plain, query).hits[0].memory.text == "User lives in Pune."

    reranker = WordReranker("river")
    hits = search(conn, make_searcher(reranker), query).hits

    assert hits[0].memory.text == "User moved to a flat near the river last spring."
    assert [h.breakdown.rerank for h in hits] == [1.0, 0.1]
    assert reranker.calls[0][0] == query


def test_the_breakdown_still_reproduces_the_score(conn):
    seed(conn, "User lives in Pune.")

    b = search(conn, make_searcher(WordReranker("pune")), "user lives where").hits[0].breakdown

    expected = (
        WEIGHTS.cosine * b.cosine
        + WEIGHTS.recency * b.recency
        + WEIGHTS.confidence * b.confidence
        + WEIGHTS.keyword * b.keyword
        + WEIGHTS.entity * b.entity
        + WEIGHTS.rerank * b.rerank
    )
    assert b.rerank == 1.0
    assert b.score == pytest.approx(expected, abs=1e-5)


def test_only_the_best_candidates_are_rescored(conn):
    for i in range(12):
        seed(conn, f"User fact number {i} about travel.")
    reranker = WordReranker("travel")

    hits = search(conn, make_searcher(reranker, rerank_candidates=5), "travel", k=3).hits

    assert len(reranker.calls[0][1]) == 5
    assert len(hits) == 3


def test_a_large_k_rescores_only_the_candidates_and_returns_the_rest_after(conn):
    for i in range(12):
        seed(conn, f"User fact number {i} about travel.")
    reranker = WordReranker("travel")

    hits = search(conn, make_searcher(reranker, rerank_candidates=2), "travel", k=8).hits

    assert len(reranker.calls[0][1]) == 2  # not 8: k doesn't raise the model's work
    assert len(hits) == 8
    assert [h.breakdown.rerank for h in hits] == [1.0, 1.0] + [0.0] * 6
    assert [h.rank for h in hits] == list(range(1, 9))


def test_only_the_candidate_turns_are_rescored(conn, session):
    turns(session, [f"We talked about the lake trip, part {i}." for i in range(6)])
    reranker = WordReranker("lake")
    searcher = make_searcher(
        reranker, score_weights=ScoreWeights(), turn_rerank_weight=0.5, rerank_candidates=2
    )

    found = search(conn, searcher, "lake trip", turns_k=6).turns

    assert len(reranker.calls[0][1]) == 2
    assert len(found) == 6 and [t.rerank for t in found] == [1.0, 1.0] + [0.0] * 4


def test_the_pairs_a_search_would_rerank_are_counted_up_front():
    from memory_layer.memory.search import SearchSpec

    both = make_searcher(WordReranker("x"), turn_rerank_weight=0.3)
    one = SearchSpec(scope=ASHA, query="tea", k=10, turns_k=5)

    assert both.rerank_pairs([one]) == 60  # 30 memories and 30 turns, the defaults
    assert both.rerank_pairs([one] * 20) == 1200
    assert both.rerank_pairs([SearchSpec(scope=ASHA, query=None)]) == 0  # a listing isn't ranked
    assert both.rerank_pairs([SearchSpec(scope=ASHA, query="tea", turns_k=0)]) == 30
    plain = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))
    assert plain.rerank_pairs([one] * 20) == 0


def test_the_rerank_score_is_in_the_audit_entry(conn):
    seed(conn, "User lives in Pune.")

    search(conn, make_searcher(WordReranker("pune")), "where does the user live")

    access = [e for e in iter_entries(PostgresSession(conn)) if e.action == AuditAction.ACCESS]
    assert access[-1].payload["memories"][0]["rerank"] == 1.0


def test_listings_are_not_reranked(conn):
    seed(conn, "User lives in Pune.")
    reranker = WordReranker("pune")

    result = search(conn, make_searcher(reranker), None)

    assert result.hits and result.hits[0].breakdown is None
    assert reranker.calls == []


def test_turns_are_reranked_with_their_own_weight(conn, session):
    turns(session, ["We had pasta for dinner.", "We had pasta at the lake house."])
    query = "pasta dinner"
    plain = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))
    assert search(conn, plain, query, turns_k=1).turns[0].turn.message_id == "t0"

    searcher = make_searcher(
        WordReranker("lake"), score_weights=ScoreWeights(), turn_rerank_weight=0.9
    )
    top = search(conn, searcher, query, turns_k=1).turns

    assert [t.turn.message_id for t in top] == ["t1"]
    assert top[0].rerank == 1.0


def test_turns_keep_their_order_when_only_memories_are_reranked(conn, session):
    turns(session, ["We had pasta for dinner.", "We had pasta at the lake house."])
    reranker = WordReranker("lake")

    top = search(conn, make_searcher(reranker), "pasta dinner", turns_k=2).turns

    assert [t.turn.message_id for t in top] == ["t0", "t1"]
    assert {t.rerank for t in top} == {0.0}
    assert reranker.calls == []  # no memories, and turns have no rerank weight


def test_a_batch_the_reranker_would_work_hard_on_counts_as_expensive(conn):
    from fakes import use_connection
    from fastapi.testclient import TestClient

    from memory_layer.main import create_app
    from memory_layer.ratelimit import RateLimits
    from memory_layer.routes.memories import get_memory_searcher

    app = create_app()
    use_connection(app, conn)
    searcher = make_searcher(WordReranker("tea"), turn_rerank_weight=0.3)
    app.dependency_overrides[get_memory_searcher] = lambda: searcher
    client = TestClient(app)
    app.state.rate_limits = RateLimits.per_minute(1000, llm=1)
    one = {"query": "tea", "user_id": "asha", "turns_k": 5}

    # One search: 60 pairs at most, an ordinary request however often it's sent.
    assert client.post("/memories/search", json=one).status_code == 200
    assert client.post("/memories/search", json=one).status_code == 200
    # Two in a batch: 120 pairs, which uses the one expensive request allowed.
    batch = {"queries": [{"name": "a", **one}, {"name": "b", **one}]}
    assert client.post("/memories/batch-search", json=batch).status_code == 200
    assert client.post("/memories/batch-search", json=batch).status_code == 429


class Unavailable:
    """A reranker whose model couldn't load."""

    def score(self, query, texts):
        return None


def test_without_its_model_the_formula_ranks_alone(conn, session):
    seed(conn, "User lives in Pune.")
    seed(conn, "User moved to a flat near the river last spring.")
    turns(session, ["We had pasta for dinner.", "We had pasta at the lake house."])
    plain = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))
    expected = search(conn, plain, "where does the user live").hits

    result = search(
        conn,
        make_searcher(Unavailable(), turn_rerank_weight=0.5),
        "where does the user live",
        turns_k=2,
    )

    assert [h.memory.text for h in result.hits] == [h.memory.text for h in expected]
    assert all(h.breakdown.rerank == 0 for h in result.hits)
    assert len(result.turns) == 2
