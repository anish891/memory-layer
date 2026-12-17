from fastapi.testclient import TestClient

from memory_layer.main import create_app


def test_inspector_is_served_with_a_strict_policy():
    client = TestClient(create_app())

    page = client.get("/inspect")
    script = client.get("/inspect/app.js")

    assert page.status_code == 200
    assert "memory_layer inspector" in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    # Same as the console: no inline styles either, so style="" from data can't apply.
    assert "unsafe-inline" not in page.headers["content-security-policy"]
    assert "style:" not in script.text and 'setAttribute("style"' not in script.text
    assert script.headers["content-type"].startswith("text/javascript")
    assert client.get("/inspect/../config.py").status_code == 404
    assert client.get("/inspect/secrets.txt").status_code == 404


def test_the_page_never_writes_html_from_data():
    # Memories can hold an attacker's text; the script only uses textContent.
    script = TestClient(create_app()).get("/inspect/app.js").text
    assert "innerHTML" not in script
    assert "insertAdjacentHTML" not in script
    writes = ('"PATCH"', '"DELETE"', "/forget", "/revert", "/confirm", "/release", "/reject")
    connector_writes = ("/disconnect", "/pause", "/resume", "/sync-runs")
    for write in writes + connector_writes:
        assert write not in script


def test_documents_connectors_and_lineage_are_shown_read_only():
    client = TestClient(create_app())
    page = client.get("/inspect").text
    script = client.get("/inspect/app.js").text

    for tab in ('data-tab="documents"', 'data-tab="connectors"', 'id="chunks"'):
        assert tab in page
    # Every document view is a GET; passages come from search; lineage from explain.
    assert 'api("GET", `/documents?user_id=' in script
    assert 'api("GET", `/documents/${encodeURIComponent(id)}`)' in script
    assert 'api("GET", `/connectors?user_id=' in script
    assert "body.chunks_k = 5" in script
    assert "s.document" in script and "source_changed_at" in script
    assert '"POST", "/documents' not in script and '"POST", `/connectors' not in script
