"""After a restore: the forget ledger, and forgetting again whoever the restore brought
back. A savepoint rolled back stands in for "restore a backup taken before this"."""

import json

from seeding import seed

from memory_layer import reforget as cli
from memory_layer.audit.log import append_entry, verify_log
from memory_layer.memory.forget import ForgetReceipt, forget_user
from memory_layer.memory.models import Scope
from memory_layer.memory.reforget import forget_ledger, replay

ASHA, RAVI = Scope(user_id="asha"), Scope(user_id="ravi")


def current(conn, user_id):
    return conn.execute(
        "SELECT count(*) FROM memories WHERE user_id = %s AND forgotten_at IS NULL", (user_id,)
    ).fetchone()[0]


def restored_after_forgetting_asha(conn, session):
    """Ravi was forgotten before the backup, Asha after it. Returns both receipts (as
    kept outside the database) with the database as the backup left it."""
    seed(conn, "User lives in Pune.", scope=ASHA)
    seed(conn, "User likes tea.", scope=RAVI)
    ravi = forget_user(session, "ravi", reason="ticket 1", actor="ops")
    with conn.transaction(force_rollback=True):  # everything here is lost in the restore
        asha = forget_user(session, "asha", reason="ticket 2", actor="ops")
    assert current(conn, "asha") == 1  # the restore brought her back
    return ravi, asha


def test_the_ledger_holds_every_forget_as_its_receipt(conn, session):
    seed(conn, "User lives in Pune.", scope=ASHA)
    receipt = forget_user(session, "asha", reason="ticket 2", actor="ops")

    [ledger] = forget_ledger(session)

    assert ledger == receipt
    assert forget_ledger(session, after_seq=receipt.audit_seq) == []


def test_replay_forgets_again_only_who_the_restore_brought_back(conn, session):
    ravi, asha = restored_after_forgetting_asha(conn, session)

    results = replay(session, [asha, ravi], actor="restore-replay")

    assert [(r.user_id, r.outcome) for r in results] == [
        ("ravi", "in_log"),
        ("asha", "forgotten"),
    ]
    assert current(conn, "asha") == 0
    new = results[1].new_receipt
    assert isinstance(new, ForgetReceipt) and new.memories_forgotten == 1
    assert new.reason == f"re-applied after a restore: receipt {asha.receipt_id}"
    assert verify_log(session).ok


def test_replaying_twice_forgets_nobody_twice(conn, session):
    ravi, asha = restored_after_forgetting_asha(conn, session)
    replay(session, [ravi, asha], actor="restore-replay")

    again = replay(session, [ravi, asha], actor="restore-replay")

    assert [r.outcome for r in again] == ["in_log", "replayed_before"]
    assert len(forget_ledger(session)) == 2  # Ravi's, and Asha's re-applied one


def test_a_dry_run_changes_nothing(conn, session):
    ravi, asha = restored_after_forgetting_asha(conn, session)

    results = replay(session, [ravi, asha], actor="restore-replay", dry_run=True)

    assert [r.outcome for r in results] == ["in_log", "would_forget"]
    assert current(conn, "asha") == 1


def test_a_receipt_whose_seq_was_reused_is_forgotten_again_to_be_safe(conn, session):
    _, asha = restored_after_forgetting_asha(conn, session)
    for _ in range(2):  # the API ran before the replay, reusing the forget's seqs
        append_entry(session, action="APP_STARTED", actor="api")

    results = replay(session, [asha], actor="restore-replay")

    assert results[0].outcome == "log_differs"
    assert current(conn, "asha") == 0


def test_the_command_writes_a_ledger_and_replays_it(conn, session, monkeypatch, capsys, tmp_path):
    from contextlib import contextmanager

    @contextmanager
    def same_session(_settings):
        yield session

    monkeypatch.setattr(cli, "script_session", same_session)
    seed(conn, "User likes tea.", scope=RAVI)
    forget_user(session, "ravi", reason="ticket 1", actor="ops")
    seed(conn, "User lives in Pune.", scope=ASHA)
    with conn.transaction(force_rollback=True):
        forget_user(session, "asha", reason="ticket 2", actor="ops")
        assert cli.main(["ledger"]) == 0
        ledger = capsys.readouterr().out
    path = tmp_path / "forget-ledger.jsonl"
    path.write_text(ledger)
    assert [json.loads(line)["user_id"] for line in ledger.splitlines()] == ["ravi", "asha"]

    assert cli.main(["replay", str(path)]) == 0

    out = capsys.readouterr()
    [new] = [ForgetReceipt.model_validate_json(line) for line in out.out.splitlines()]
    assert new.user_id == "asha" and current(conn, "asha") == 0
    assert "2 receipts: 1 forgotten, 1 in_log" in out.err
    assert "audit chain: ok" in out.err
