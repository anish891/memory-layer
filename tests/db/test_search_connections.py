"""Search holds a database connection only to read candidates and to record what it
returned, never while embedding, ranking or reranking (PERF-001)."""

from contextlib import contextmanager

from fakes import HashingEmbedder
from seeding import ASHA, seed

from memory_layer.config import ScoreWeights, Settings
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.models import Message
from memory_layer.memory.search import MemorySearcher, SearchSpec
from memory_layer.storage.postgres import PostgresSession


class Pool:
    """A source of sessions that knows whether one is checked out."""

    def __init__(self, conn) -> None:
        self._session = PostgresSession(conn)
        self.held = False
        self.checkouts = 0

    @contextmanager
    def __call__(self):
        assert not self.held, "a search asked for a second connection while holding one"
        self.held, self.checkouts = True, self.checkouts + 1
        try:
            yield self._session
        finally:
            self.held = False


class Watching(HashingEmbedder):
    def __init__(self, pool: Pool) -> None:
        self.pool, self.seen = pool, []

    def embed(self, texts):
        self.seen.append(self.pool.held)
        return super().embed(texts)


class WatchingReranker:
    def __init__(self, pool: Pool) -> None:
        self.pool, self.seen = pool, []

    def score(self, query, texts):
        self.seen.append(self.pool.held)
        return [0.5 for _ in texts]


def test_no_connection_is_held_while_queries_are_embedded_or_reranked(conn):
    seed(conn, "User likes tea.")
    seed(conn, "User lives in Pune.")
    PostgresSession(conn).turns.insert_turns(
        ASHA,
        [Message(id="t1", role="user", content="I drink tea every morning.")],
        HashingEmbedder().embed(["I drink tea every morning."]),
    )
    pool = Pool(conn)
    embedder, reranker = Watching(pool), WatchingReranker(pool)
    searcher = MemorySearcher(
        embedder,
        NoGraph(),
        Settings(
            _env_file=None,
            rerank_model="fake",
            score_weights=ScoreWeights(cosine=0.2, rerank=0.25),
            turn_rerank_weight=0.3,
        ),
        reranker,
    )
    specs = {
        "tea": SearchSpec(scope=ASHA, query="tea", turns_k=3),
        "home": SearchSpec(scope=ASHA, query="where does the user live"),
        "all": SearchSpec(scope=ASHA, query=None),  # a listing
    }

    results = searcher.batch(pool, specs, actor="t")

    assert embedder.seen == [False]  # one call for every query, with no connection held
    assert reranker.seen and not any(reranker.seen)
    assert pool.checkouts == 2  # read the candidates; record what was returned
    assert results["tea"].hits[0].memory.text == "User likes tea."
    assert [t.turn.message_id for t in results["tea"].turns] == ["t1"]
    assert len(results["all"].hits) == 2
    accesses = conn.execute("SELECT count(*) FROM audit_log WHERE action = 'ACCESS'").fetchone()
    assert accesses == (4,)  # each search's memories, and the turns "tea" returned


def test_a_single_session_still_works_for_callers_that_hold_one(conn):
    seed(conn, "User likes tea.")
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))

    result = searcher.search(PostgresSession(conn), "tea", ASHA, actor="t")

    assert result.hits[0].memory.text == "User likes tea."
