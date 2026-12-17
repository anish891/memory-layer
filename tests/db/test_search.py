import pytest
from fakes import HashingEmbedder
from seeding import ASHA, seed

from memory_layer.audit.log import verify_log
from memory_layer.config import Settings
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.models import Message, Scope
from memory_layer.memory.search import MemorySearcher
from memory_layer.storage.postgres import PostgresSession


@pytest.fixture
def searcher():
    return MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))


def search(conn, searcher, query, **kwargs):
    session = PostgresSession(conn)
    kwargs.setdefault("actor", "test")
    return searcher.search(session, query, kwargs.pop("scope", ASHA), **kwargs)


def texts(result):
    return [hit.memory.text for hit in result.hits]


def test_most_relevant_memory_ranks_first(conn, searcher):
    seed(conn, "User lives in Pune.")
    seed(conn, "User works at Acme as a data engineer.")
    seed(conn, "User has a beagle named Bruno.")

    result = search(conn, searcher, "where does the user live")

    assert texts(result)[0] == "User lives in Pune."
    assert [hit.rank for hit in result.hits] == [1, 2, 3]


def test_breakdown_reproduces_the_score(conn, searcher):
    seed(conn, "User lives in Pune.")

    hit = search(conn, searcher, "user lives where").hits[0]
    w, b = Settings(_env_file=None).score_weights, hit.breakdown

    expected = (
        w.cosine * b.cosine
        + w.recency * b.recency
        + w.confidence * b.confidence
        + w.keyword * b.keyword
        + w.entity * b.entity
    )
    assert b.score == pytest.approx(expected, abs=1e-5)
    assert b.keyword > 0  # "user" and "lives" are in the memory
    assert b.graph == 0.0  # graph is off by default
    assert b.confidence == pytest.approx(0.9)


def test_k_limits_the_results(conn, searcher):
    for i in range(5):
        seed(conn, f"User fact number {i}.")

    assert len(search(conn, searcher, "user fact", k=2).hits) == 2


def test_other_scopes_are_invisible(conn, searcher):
    seed(conn, "User lives in Pune.", scope=Scope(user_id="ravi"))

    assert search(conn, searcher, "user lives").hits == []


def test_fresher_memory_wins_a_tie(conn, searcher):
    old = seed(conn, "User likes green tea.", age_days=90)
    new = seed(conn, "User likes green tea.")

    hits = search(conn, searcher, "green tea").hits

    assert [h.memory.id for h in hits] == [new, old]
    assert hits[0].breakdown.recency > hits[1].breakdown.recency


def test_more_confident_memory_wins_a_tie(conn, searcher):
    shaky = seed(conn, "User likes green tea.", confidence=0.55)
    sure = seed(conn, "User likes green tea.", confidence=0.95)

    assert [h.memory.id for h in search(conn, searcher, "green tea").hits] == [sure, shaky]


# --- What counts as a current belief -------------------------------------------------


def test_superseded_memories_only_appear_with_history(conn, searcher):
    seed(conn, "User has a dog.", status="superseded")
    seed(conn, "User has a beagle dog.")

    assert texts(search(conn, searcher, "dog")) == ["User has a beagle dog."]
    assert set(texts(search(conn, searcher, "dog", include_history=True))) == {
        "User has a dog.",
        "User has a beagle dog.",
    }


def test_conflicted_memories_are_returned_and_flagged(conn, searcher):
    seed(conn, "User lives in Bengaluru.", status="conflicted")

    hit = search(conn, searcher, "user lives").hits[0]

    assert hit.memory.status == "conflicted"


def test_closed_validity_window_hides_a_memory(conn, searcher):
    memory_id = seed(conn, "User lives in Pune.")
    conn.execute("UPDATE memories SET valid_to = now() WHERE id = %s", (memory_id,))

    assert search(conn, searcher, "user lives").hits == []


def test_forgotten_memories_never_appear(conn, searcher, session):
    seed(conn, "User lives in Pune.")
    session.memories.forget_user_memories("asha")

    assert search(conn, searcher, "user lives", include_history=True).hits == []


# --- Audit trail ---------------------------------------------------------------------


def test_each_search_is_one_entry_listing_every_hit_with_its_score(conn, searcher, session):
    seed(conn, "User lives in Pune.")
    seed(conn, "User works at Acme.")

    result = search(conn, searcher, "user", k=2)

    rows = conn.execute(
        "SELECT memory_id, action, user_id, payload_json FROM audit_log ORDER BY seq"
    ).fetchall()
    # One entry for the search (not one per memory), filed under the owner.
    [(memory_id, action, user_id, payload)] = rows
    assert (memory_id, action, user_id) == (None, "ACCESS", "asha")
    listed = payload["memories"]
    assert [m["memory_id"] for m in listed] == [str(h.memory.id) for h in result.hits]
    assert listed[0]["rank"] == 1
    assert listed[0]["score"] == result.hits[0].breakdown.score
    assert payload["k"] == 2
    assert verify_log(session).ok


def test_search_updates_access_stats(conn, searcher):
    memory_id = seed(conn, "User lives in Pune.")

    search(conn, searcher, "user lives")
    search(conn, searcher, "user lives")

    count, touched = conn.execute(
        "SELECT access_count, last_accessed_at FROM memories WHERE id = %s", (memory_id,)
    ).fetchone()
    assert count == 2
    assert touched is not None


def test_query_text_is_not_written_to_the_audit_log(conn, searcher):
    seed(conn, "User lives in Pune.")

    search(conn, searcher, "secret question about pune")

    dumped = conn.execute("SELECT string_agg(payload_json::text, ' ') FROM audit_log").fetchone()
    assert "secret" not in dumped[0]


def test_empty_result_writes_nothing(conn, searcher):
    search(conn, searcher, "anything")

    assert conn.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 0


def test_a_rare_name_pulls_in_a_memory_the_embedding_misses(conn, searcher, session):
    # The hashing embedder sees no shared words between the query and this memory,
    # so only the keyword and entity signals can find it.
    target = session.memories.insert_memory(
        scope=Scope(user_id="asha"),
        text="Visited Lisbon with Meera.",
        entities=["Lisbon", "Meera"],
        embedding=HashingEmbedder().embed(["unrelated words entirely"])[0],
        confidence=0.9,
    )
    for i in range(60):
        seed(conn, f"User likes topic number {i} about travel plans.")

    result = search(conn, searcher, "what happened in lisbon", k=5)

    hit = next(h for h in result.hits if h.memory.id == target)
    assert hit.breakdown.keyword == 1.0  # "lisbon" is the query's only content word
    assert hit.breakdown.entity == 1.0


def test_turns_match_rare_words_too(conn, session):
    embedder = HashingEmbedder()
    keyword_on = MemorySearcher(
        embedder, NoGraph(), Settings(_env_file=None, turn_keyword_weight=0.5)
    )
    messages = [
        Message(id=f"t{i}", role="user", content=f"We talked about plans number {i}.")
        for i in range(60)
    ] + [Message(id="lisbon", role="user", content="Meera loved Lisbon.")]
    vectors = embedder.embed(["filler"] * 60 + ["something else"])
    session.turns.insert_turns(ASHA, messages, vectors)

    result = search(conn, keyword_on, "lisbon", k=1, turns_k=1)

    assert result.turns[0].turn.message_id == "lisbon"
    assert result.turns[0].keyword == 1.0
