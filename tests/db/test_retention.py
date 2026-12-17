"""Expiry and retention (memory/retention.py): idle and session memories, old turns,
the audit entries they leave, and the API's own thread running it."""

import threading
from contextlib import contextmanager
from types import SimpleNamespace

from fakes import FakeGraph, HashingEmbedder
from seeding import seed

from memory_layer.audit.log import entries_for_user
from memory_layer.config import Settings
from memory_layer.memory.models import Message, Scope
from memory_layer.memory.retention import run_expiry
from memory_layer.worker import JobWorker

_embed = HashingEmbedder()


def settings(**retention) -> Settings:
    return Settings(_env_file=None, **retention)  # type: ignore[arg-type]


def status(session, memory_id):
    return session.memories.get_memory(memory_id).status


def run(session, **retention):
    return run_expiry(session, settings=settings(**retention), graph=FakeGraph(), actor="t")


def test_without_retention_settings_only_what_has_expired_goes(conn, session):
    old = seed(conn, "User lived in Pune in 2019.", age_days=900)

    done = run(session)

    assert (done.memories, done.documents, done.turns) == ([], [], 0)
    assert status(session, old) == "active"


def test_memories_no_search_returned_in_the_idle_window_are_forgotten(conn, session):
    never_returned = seed(conn, "User lived in Pune.", age_days=400)
    returned_lately = seed(conn, "User likes tea.", age_days=400)
    conn.execute(
        "UPDATE memories SET last_accessed_at = now() - interval '10 days' WHERE id = %s",
        (returned_lately,),
    )
    returned_long_ago = seed(conn, "User owns a bike.", age_days=400)
    conn.execute(
        "UPDATE memories SET last_accessed_at = now() - interval '380 days' WHERE id = %s",
        (returned_long_ago,),
    )
    new = seed(conn, "User moved to Goa.", age_days=3)

    done = run(session, retention_idle_days=365)

    assert sorted(done.memories, key=str) == sorted([never_returned, returned_long_ago], key=str)
    assert status(session, returned_lately) == status(session, new) == "active"
    gone = session.memories.get_memory(never_returned)
    assert (gone.status, gone.text) == ("forgotten", None)
    reasons = {e.reason for e in entries_for_user(session, "asha", action="EXPIRE")}
    assert reasons == {"not returned by a search in 365 days"}


def test_session_memories_go_after_the_session_window(conn, session):
    in_session = seed(
        conn, "User is on hold.", scope=Scope(user_id="asha", session_id="call-1"), age_days=40
    )
    recent_session = seed(
        conn,
        "User asked for a refund.",
        scope=Scope(user_id="asha", session_id="call-2"),
        age_days=2,
    )
    lasting = seed(conn, "User lives in Pune.", age_days=40)

    done = run(session, retention_session_days=30)

    assert done.memories == [in_session]
    assert status(session, recent_session) == status(session, lasting) == "active"
    [entry] = entries_for_user(session, "asha", action="EXPIRE")
    assert entry.reason == "session memory older than 30 days"


def keep_turn(conn, session, user_id, message_id, age_days):
    message = Message(id=message_id, role="Asha Rao", content=f"{message_id} from {user_id}")
    session.turns.insert_turns(Scope(user_id=user_id), [message], _embed.embed([message.content]))
    conn.execute(
        "UPDATE turns SET created_at = now() - make_interval(days => %s) WHERE message_id = %s",
        (age_days, message_id),
    )


def test_old_turns_are_erased_with_one_entry_per_user(conn, session):
    keep_turn(conn, session, "asha", "m1", 100)
    keep_turn(conn, session, "asha", "m2", 100)
    keep_turn(conn, session, "ravi", "m3", 100)
    keep_turn(conn, session, "ravi", "m4", 1)

    done = run(session, retention_turn_days=90)

    assert done.turns == 3
    left = conn.execute(
        "SELECT user_id, content, role FROM turns WHERE forgotten_at IS NULL"
    ).fetchall()
    assert left == [("ravi", "m4 from ravi", "Asha Rao")]
    assert conn.execute(
        "SELECT count(*) FROM turns WHERE content IS NULL AND role = 'forgotten'"
    ).fetchone() == (3,)
    [asha] = entries_for_user(session, "asha", action="EXPIRE")
    assert asha.payload == {"turns_forgotten": 2}
    assert asha.reason == "turns older than 90 days"


def test_a_second_run_finds_nothing_left_to_do(conn, session):
    seed(conn, "User lived in Pune.", age_days=400)
    assert len(run(session, retention_idle_days=365).memories) == 1

    again = run(session, retention_idle_days=365)

    assert again.memories == [] and len(entries_for_user(session, "asha", action="EXPIRE")) == 1


def test_the_settings_refuse_a_zero_day_window():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        settings(retention_idle_days=0)


def test_the_apis_thread_runs_expiry_on_its_interval(conn, session, monkeypatch):
    old = seed(conn, "User lived in Pune.", age_days=400)
    lock = threading.Lock()

    @contextmanager
    def one_session():
        with lock:
            yield session

    app = SimpleNamespace(state=SimpleNamespace(storage=SimpleNamespace(session=one_session)))
    monkeypatch.setattr(
        "memory_layer.worker.get_settings", lambda: settings(retention_idle_days=365)
    )
    monkeypatch.setattr("memory_layer.routes.memories.app_graph", lambda _app: FakeGraph())
    monkeypatch.setattr("memory_layer.worker.run_next", lambda *a, **k: None)

    worker = JobWorker(app, poll_seconds=0.02, expire_seconds=3600, first_expiry_seconds=0)
    worker.start()
    try:
        for _ in range(100):
            with lock:
                done = status(session, old) == "forgotten"
            if done:
                break
            threading.Event().wait(0.02)
    finally:
        worker.stop()
    assert done
