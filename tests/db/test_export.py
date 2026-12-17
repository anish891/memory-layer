"""GET /scopes/{user_id}/export: everything stored about a user, as JSON Lines, for an
access or portability request. Admin keys only, audited, paged through every table."""

import json

import pytest
from test_imports import FIRST, LATER, REPLY, THREAD, facts, post, thread
from test_screening_gaps import NEW, bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.memory import export as export_module


def export(api, headers, user_id="acme:asha", reason="DSAR ticket 7"):
    response = api.get(f"/scopes/{user_id}/export", params={"reason": reason}, headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/x-ndjson")
    return [json.loads(line) for line in response.text.splitlines()]


def rows(lines, kind):
    return [line["row"] for line in lines if line["type"] == kind]


def seed(api, admin, llm):  # noqa: F811
    llm.queue(facts(("User lives in Bengaluru.", f"{THREAD}#g1")))
    assert post(api, admin, thread(FIRST, REPLY)).status_code == 200


def test_everything_about_the_user_is_exported(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    seed(client, admin, llm)
    document = client.post(
        "/documents",
        json={
            "user_id": "acme:asha",
            "title": "Lease",
            "text": "The lease ends in March.",
            "extract_facts": False,
        },
        headers=admin,
    )
    assert document.status_code == 200, document.text

    lines = export(client, admin)

    header, end = lines[0], lines[-1]
    assert header["type"] == "export" and header["user_id"] == "acme:asha"
    assert end["type"] == "end"
    assert [row["text"] for row in rows(lines, "memory")] == ["User lives in Bengaluru."]
    assert sorted(row["message_id"] for row in rows(lines, "turn")) == [
        f"{THREAD}#g1",
        f"{THREAD}#g2",
    ]
    assert [row["source_message_id"] for row in rows(lines, "provenance")] == [f"{THREAD}#g1"]
    assert [row["source_id"] for row in rows(lines, "import")] == [THREAD]
    assert [row["title"] for row in rows(lines, "document")] == ["Lease"]
    assert [row["text"] for row in rows(lines, "document_version")] == ["The lease ends in March."]
    assert [row["text"] for row in rows(lines, "chunk")] == ["The lease ends in March."]
    # The counts say what was sent, so a cut-off download can be told from a short one.
    sent = {kind: len(rows(lines, kind)) for kind in header["kinds"]}
    assert end["counts"] == sent
    # Search machinery isn't personal data, and is large.
    for row in rows(lines, "memory") + rows(lines, "turn"):
        assert "embedding" not in row and "text_tsv" not in row and "content_tsv" not in row


def test_the_export_is_audited_before_anything_is_sent(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    seed(client, admin, llm)

    lines = export(client, admin, reason="DSAR ticket 7")

    entry = conn.execute(
        "SELECT seq, user_id, reason, actor FROM audit_log WHERE action = 'EXPORT'"
    ).fetchone()
    assert entry[1:] == ("acme:asha", "DSAR ticket 7", "ops")
    assert lines[0]["audit_seq"] == entry[0]
    # The export's own entry is among the audit entries it exports.
    assert entry[0] in [row["seq"] for row in rows(lines, "audit_entry")]


def test_every_page_of_a_large_user_is_exported(client, conn, llm, monkeypatch):  # noqa: F811
    monkeypatch.setattr(export_module, "PAGE_ROWS", 2)
    admin = bearer(conn, "ops")
    seed(client, admin, llm)
    llm.queue(facts(("User's plan will be Pro.", f"{THREAD}#g3")), NEW)
    post(client, admin, thread(FIRST, REPLY, LATER, version="140"))

    lines = export(client, admin)

    turns = rows(lines, "turn")
    assert len(turns) == 3 and len({row["id"] for row in turns}) == 3
    assert lines[-1]["counts"]["turn"] == 3
    assert len(rows(lines, "audit_entry")) == lines[-1]["counts"]["audit_entry"] > 2


def test_only_admin_keys_may_export_and_a_reason_is_required(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    agent = bearer(conn, "bot", prefix="acme:")
    seed(client, admin, llm)

    refused = client.get("/scopes/acme:asha/export", params={"reason": "x"}, headers=agent)
    no_reason = client.get("/scopes/acme:asha/export", headers=admin)

    assert refused.status_code == 403
    assert no_reason.status_code == 422
    assert conn.execute("SELECT count(*) FROM audit_log WHERE action = 'EXPORT'").fetchone() == (0,)


def test_a_forgotten_user_exports_nothing_but_audit_entries(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    seed(client, admin, llm)
    client.post("/scopes/acme:asha/forget", json={"reason": "ticket 1"}, headers=admin)

    lines = export(client, admin)

    counts = lines[-1]["counts"]
    assert {kind: n for kind, n in counts.items() if n} == {"audit_entry": counts["audit_entry"]}


@pytest.mark.parametrize("user_id", ["acme:ravi", "acme/with/slashes"])
def test_a_user_with_nothing_stored_exports_an_empty_set(client, conn, user_id):  # noqa: F811
    admin = bearer(conn, "ops")

    lines = export(client, admin, user_id=user_id.replace("/", "%2F"))

    assert lines[0]["user_id"] == user_id
    assert set(lines[-1]["counts"].values()) <= {0, 1}  # only the export's own entry
