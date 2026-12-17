"""GET /audit/verify without since_seq (a full check) is bounded: one at a time per
process, and a recent passing one is reused plus a check of what was added since."""

from test_screening_gaps import bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.config import get_settings
from memory_layer.routes import audit as audit_route


def event(api, headers, n=1):
    for i in range(n):
        response = api.post(
            "/audit/events", json={"action": "APP_NOTE", "actor": f"t{i}"}, headers=headers
        )
        assert response.status_code == 200, response.text


def verify(api, headers, **params):
    response = api.get("/audit/verify", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_a_second_full_check_reuses_the_first_and_reads_only_whats_new(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")
    event(client, admin, 5)
    first = verify(client, admin)
    event(client, admin, 2)

    second = verify(client, admin)

    assert first["ok"] and first["full_check_at"] is None
    assert first["entries_checked"] == first["head_seq"]  # read everything
    assert second["ok"] and second["full_check_at"] is not None
    assert second["since_seq"] == first["head_seq"]
    assert second["entries_checked"] == 2  # only what was added
    assert second["head_seq"] == first["head_seq"] + 2


def test_a_receipt_inside_the_reused_check_is_still_compared_exactly(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")
    receipt = client.post("/scopes/asha/forget", json={"reason": "ticket 1"}, headers=admin).json()
    verify(client, admin)  # the full check a later one reuses
    event(client, admin, 3)

    anchor = {"anchor_seq": receipt["audit_seq"], "anchor_hash": receipt["chain_head"]}
    good = verify(client, admin, **anchor)
    bad = verify(client, admin, anchor_seq=receipt["audit_seq"], anchor_hash="0" * 64)

    assert good["full_check_at"] and good["ok"]
    assert good["anchor"] == {"seq": receipt["audit_seq"], "found": True, "matches": True}
    assert not bad["ok"] and bad["anchor"]["matches"] is False


def test_a_receipt_issued_after_the_reused_check_is_checked_with_the_new_entries(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")
    verify(client, admin)
    receipt = client.post("/scopes/asha/forget", json={"reason": "ticket 1"}, headers=admin).json()

    report = verify(
        client, admin, anchor_seq=receipt["audit_seq"], anchor_hash=receipt["chain_head"]
    )

    assert report["full_check_at"] and report["ok"] and report["anchor"]["matches"]


def test_tampering_after_the_reused_head_is_still_found(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")
    event(client, admin, 2)
    head = verify(client, admin)["head_seq"]
    event(client, admin, 2)
    conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only")
    conn.execute("UPDATE audit_log SET actor = 'someone else' WHERE seq = %s", (head + 1,))
    conn.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_log_append_only")

    report = verify(client, admin)

    assert not report["ok"] and report["first_break"]["seq"] == head + 1


def tamper(conn, sql, *args):
    conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only")
    conn.execute(sql, args)
    conn.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_log_append_only")


def test_a_receipt_entry_altered_inside_the_reused_check_is_found(client, conn):  # noqa: F811
    # The database owner edits the receipt's own entry but leaves its hash column alone,
    # within the window where the last full check is reused: still caught.
    admin = bearer(conn, "ops")
    receipt = client.post("/scopes/asha/forget", json={"reason": "ticket 1"}, headers=admin).json()
    event(client, admin, 2)
    verify(client, admin)  # the full check a later one reuses
    tamper(
        conn, "UPDATE audit_log SET reason = 'routine cleanup' WHERE seq = %s", receipt["audit_seq"]
    )

    report = verify(
        client, admin, anchor_seq=receipt["audit_seq"], anchor_hash=receipt["chain_head"]
    )

    assert report["full_check_at"] is not None  # answered from the reused check
    assert not report["ok"]
    assert report["first_break"]["seq"] == receipt["audit_seq"]
    assert "altered" in report["first_break"]["reason"]
    assert report["anchor"] == {"seq": receipt["audit_seq"], "found": True, "matches": False}


def test_a_receipt_entry_relinked_inside_the_reused_check_is_found(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")
    event(client, admin, 2)
    receipt = client.post("/scopes/asha/forget", json={"reason": "ticket 1"}, headers=admin).json()
    verify(client, admin)
    tamper(
        conn, "UPDATE audit_log SET hash = %s WHERE seq = %s", "f" * 64, receipt["audit_seq"] - 1
    )

    report = verify(
        client, admin, anchor_seq=receipt["audit_seq"], anchor_hash=receipt["chain_head"]
    )

    assert report["full_check_at"] is not None
    assert not report["ok"] and report["first_break"]["seq"] == receipt["audit_seq"]
    assert "prev_hash" in report["first_break"]["reason"]


def test_an_altered_receipt_entry_is_reported_as_found_in_a_full_check(client, conn):  # noqa: F811
    # A full check stops at the altered entry; the receipt's entry is still there, so
    # found is True, and it doesn't match because it can't be vouched for.
    admin = bearer(conn, "ops")
    receipt = client.post("/scopes/asha/forget", json={"reason": "ticket 1"}, headers=admin).json()
    tamper(
        conn, "UPDATE audit_log SET reason = 'routine cleanup' WHERE seq = %s", receipt["audit_seq"]
    )

    report = verify(
        client, admin, anchor_seq=receipt["audit_seq"], anchor_hash=receipt["chain_head"]
    )

    assert report["full_check_at"] is None
    assert not report["ok"] and report["first_break"]["seq"] == receipt["audit_seq"]
    assert report["anchor"] == {"seq": receipt["audit_seq"], "found": True, "matches": False}


def test_a_receipt_past_the_head_is_reported_as_missing(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")
    event(client, admin, 2)

    report = verify(client, admin, anchor_seq=999, anchor_hash="0" * 64)

    assert not report["ok"] and report["anchor"]["found"] is False


def test_while_a_full_check_runs_another_gets_503_soon(client, conn, monkeypatch):  # noqa: F811
    admin = bearer(conn, "ops")
    event(client, admin, 2)
    (first_hash,) = conn.execute("SELECT hash FROM audit_log WHERE seq = 1").fetchone()
    monkeypatch.setattr(audit_route, "_WAIT_SECONDS", 0.1)
    checks = audit_route._FullChecks()
    client.app.state.audit_full_checks = checks  # type: ignore[attr-defined]

    checks.running.acquire()  # a full check is running
    try:
        busy = client.get("/audit/verify", headers=admin)
        since = verify(client, admin, since_seq=1, since_hash=first_hash)
    finally:
        checks.running.release()

    assert busy.status_code == 503 and busy.headers["Retry-After"] == "10"
    assert since["ok"]  # a check since an earlier head never waits for one


def test_reuse_can_be_turned_off(client, conn, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MEMORY_LAYER_AUDIT_VERIFY_REUSE_SECONDS", "0")
    get_settings.cache_clear()
    admin = bearer(conn, "ops")
    event(client, admin, 2)
    verify(client, admin)

    again = verify(client, admin)

    assert again["full_check_at"] is None and again["entries_checked"] == again["head_seq"]
