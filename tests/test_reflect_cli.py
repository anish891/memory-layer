"""The scheduled reflect job: which users it reflects for, and that observations reach
the entity graph when it's enabled."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from memory_layer import reflect as job
from memory_layer.config import Settings


class FakeSession:
    """A session whose memories know which users were recently active."""

    def __init__(self, recent_users):
        self.queries = []
        self.memories = SimpleNamespace(recently_active_users=self._recent)
        self._recent_users = recent_users

    def _recent(self, within):
        self.queries.append(within)
        return list(self._recent_users)


class FakeGraph:
    closed = False

    def close(self):
        self.closed = True


@pytest.fixture
def run(monkeypatch):
    seen = {}
    graph = FakeGraph()
    session = FakeSession(["asha", "ravi"])

    def fake_reflect(session, writer, user_id, *, actor):
        seen.setdefault("users", []).append(user_id)
        seen["graph"] = writer._graph
        return SimpleNamespace(kept=1, proposed=2)

    monkeypatch.setattr(job, "get_settings", lambda: Settings(_env_file=None, graph_enabled=True))
    monkeypatch.setattr(job, "graph_from_settings", lambda settings: graph)
    monkeypatch.setattr(job, "build_llm", lambda settings: object())
    monkeypatch.setattr(job, "SentenceTransformerEmbedder", lambda name, revision=None: object())
    monkeypatch.setattr(job, "script_session", lambda settings: nullcontext(session))
    monkeypatch.setattr(job, "reflect", fake_reflect)
    return seen, graph, session


def test_named_users_are_reflected_with_the_graph_and_it_is_closed(run, capsys):
    seen, graph, _ = run

    job.main(["--user", "asha"])

    assert seen["users"] == ["asha"]
    assert seen["graph"] is graph
    assert graph.closed
    assert "asha: 1 of 2 observations kept" in capsys.readouterr().out


def test_all_reflects_every_user_with_recent_memories(run):
    seen, _, session = run

    job.main(["--all", "--since", "6h"])

    assert seen["users"] == ["asha", "ravi"]
    assert session.queries[0].total_seconds() == 6 * 3600


def test_a_bad_since_is_refused(run):
    with pytest.raises(SystemExit):
        job.main(["--all", "--since", "yesterday"])
