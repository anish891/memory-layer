"""`python -m memory_layer.keys`: the only way to make a key (README quickstart, step 2)."""

import re
from contextlib import contextmanager

import pytest

from memory_layer import keys as cli
from memory_layer.auth import authenticate


@pytest.fixture
def run(session, monkeypatch, capsys):
    """Run the command on the test's session; returns what it printed."""

    @contextmanager
    def same(_settings):
        yield session

    monkeypatch.setattr(cli, "script_session", same)

    def invoke(*args: str) -> str:
        monkeypatch.setattr("sys.argv", ["keys", *args])
        cli.main()
        return capsys.readouterr().out

    return invoke


def printed_key(output: str) -> str:
    (key,) = re.findall(r"^\s{4}(\S+)$", output, re.MULTILINE)
    return key


def printed_id(output: str) -> str:
    match = re.search(r"\(id ([0-9a-f]+)\)", output)
    assert match, output
    return match[1]


def test_an_admin_key_is_printed_once_and_works(run, session):
    made = run("create", "--name", "me", "--admin")

    key = printed_key(made)
    principal = authenticate(session, key)
    assert principal is not None and principal.role == "admin" and principal.name == "me"
    assert "won't be shown again" in made
    assert "access erase" in made and "every user" in made


def test_an_agent_key_is_limited_to_its_prefix_and_writes_by_default(run, session):
    made = run("create", "--name", "bot", "--user-prefix", "acme:", "--deny-sensitivity", "health")

    principal = authenticate(session, printed_key(made))
    assert principal is not None
    assert principal.user_prefix == "acme:" and principal.access == "write"
    assert principal.deny_sensitivity == frozenset({"health"})
    assert "user ids starting 'acme:'" in made and "never reading health" in made


@pytest.mark.parametrize("prefix", ["", "a", "*"])
def test_a_prefix_that_would_cover_too_much_is_refused(run, prefix):
    with pytest.raises(SystemExit, match="not created"):
        run("create", "--name", "loose", "--user-prefix", prefix)


def test_the_list_shows_keys_but_never_their_secrets(run):
    assert run("list").strip() == "no keys"
    made = run("create", "--name", "bot", "--user-prefix", "acme:")

    listed = run("list")

    key = printed_key(made)
    assert "bot" in listed and "active" in listed and "last used never" in listed
    assert key not in listed and key.rsplit("_", 1)[-1] not in listed


def test_a_revoked_key_stops_working_and_says_so_in_the_list(run, session):
    made = run("create", "--name", "bot", "--user-prefix", "acme:")
    key, key_id = printed_key(made), printed_id(made)

    assert run("revoke", key_id).strip() == f"revoked {key_id}"

    assert authenticate(session, key) is None
    assert "revoked" in run("list")
    assert run("revoke", key_id).strip() == f"no active key with id {key_id}"


def test_an_expired_key_is_listed_as_expired(run, session):
    made = run("create", "--name", "old", "--user-prefix", "acme:", "--expires-in", "1")
    session.conn.execute("UPDATE api_keys SET expires_at = now() - interval '1 day'")

    assert "expired" in run("list")
    assert authenticate(session, printed_key(made)) is None


def test_a_key_made_before_prefixes_were_checked_is_flagged(run, session):
    run("create", "--name", "bot", "--user-prefix", "acme:")
    session.conn.execute("UPDATE api_keys SET user_prefix = 'a'")  # as an old release allowed

    assert "WARNING: prefix too broad" in run("list")
