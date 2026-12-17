"""POST /memories/{id}/release over the API, and revoking a key that doesn't exist
(QA-007): the paths only the library-level tests covered before."""

import uuid

from test_auth import put
from test_screening_gaps import NEW, bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.auth import revoke_key
from memory_layer.storage.postgres import PostgresSession


def test_an_admin_releases_a_quarantined_fact_after_review(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "reviewer")
    planted = put(conn, "Refunds take 14 days.", "acme:asha", status="quarantined")
    llm.queue(NEW)  # compared with current memories first: nothing similar

    released = client.post(f"/memories/{planted}/release", json={"actor": "dana"}, headers=admin)

    assert released.status_code == 200, released.text
    assert released.json()["id"] == str(planted) and released.json()["status"] == "active"
    actions = conn.execute(
        "SELECT action, actor FROM audit_log WHERE memory_id = %s ORDER BY seq", (planted,)
    ).fetchall()
    assert actions[-1][0] == "CONFIRM" and "dana" in actions[-1][1]  # a release confirms


def test_release_refuses_what_isnt_quarantined_and_what_doesnt_exist(client, conn):  # noqa: F811
    admin = bearer(conn, "reviewer")
    active = put(conn, "Asha lives in Pune.", "acme:asha")

    assert client.post(f"/memories/{active}/release", headers=admin).status_code == 409
    missing = client.post(f"/memories/{uuid.uuid4()}/release", headers=admin)
    assert missing.status_code == 404


def test_revoking_an_unknown_key_changes_nothing(conn, capsys, monkeypatch):
    session = PostgresSession(conn)
    before = conn.execute("SELECT count(*) FROM audit_log").fetchone()

    assert revoke_key(session, "no-such-key", actor="test") is False
    assert conn.execute("SELECT count(*) FROM audit_log").fetchone() == before
