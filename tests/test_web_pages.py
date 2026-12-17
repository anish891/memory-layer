"""The web-page findings from the low-severity triage: stale inspector responses
(FE-002), its tab bar before sign-in (FE-003), readable errors (UX-007), single
confirm and reject (UX-006), the 800px layout (UX-005), the people filter (FE-006),
/docs (FE-004) and noindex (SEO-007). Static checks of the shipped files, and the
server's own behaviour; the pages were also checked in a browser."""

import re
from pathlib import Path

from fastapi.testclient import TestClient

from memory_layer.config import get_settings
from memory_layer.main import create_app

PKG = Path(__file__).resolve().parents[1] / "src" / "memory_layer"
INSPECTOR_JS = (PKG / "inspector" / "app.js").read_text()
INSPECTOR_CSS = (PKG / "inspector" / "style.css").read_text()
CONSOLE_JS = (PKG / "console" / "app.js").read_text()
CONSOLE_CSS = (PKG / "console" / "style.css").read_text()


def body_of(source: str, name: str) -> str:
    start = source.index(f"async function {name}(")
    following = source.find("\nasync function ", start + 1)
    following = source.find("\nfunction ", start + 1) if following < 0 else following
    return source[start:following]


def test_every_inspector_panel_draws_only_its_newest_answer():
    loaders = re.findall(r"async function (\w+)\(", INSPECTOR_JS)
    for name in (n for n in loaders if n not in ("api", "openDocument", "openAudit")):
        body = body_of(INSPECTOR_JS, name)
        assert "ticket(" in body and "if (!current()) return;" in body, name


def test_the_inspector_honours_hidden():
    assert "[hidden] { display: none !important; }" in INSPECTOR_CSS


def test_validation_errors_read_as_field_and_message():
    assert "readable((await response.json()).detail)" in INSPECTOR_JS
    assert "d.msg" in INSPECTOR_JS and "setTimeout(() => (box.hidden = true)" not in INSPECTOR_JS


def test_a_single_confirm_or_reject_asks_first():
    act = CONSOLE_JS[CONSOLE_JS.index("async function act(") :]
    act = act[: act.index("\n}\n")]
    assert "await modal(" in act and "if (!ok) return;" in act
    assert "There's no undo" in act
    assert CONSOLE_JS.count('act(m.id, "reject", m.text)') == 2


def test_the_people_filter_drops_late_answers_and_shows_failures():
    view = CONSOLE_JS[CONSOLE_JS.index("async function people(") :]
    view = view[: view.index("\n// ----")]
    assert "if (mine !== asked) return;" in view
    assert "table.replaceChildren(failure(error))" in view


def test_two_column_panels_can_shrink():
    # Checked in a browser at 800, 1000 and 1280 px: no panel's content overflows.
    assert ".grid-2 > * { min-width: 0; }" in CONSOLE_CSS
    assert "max-width: 520px; min-width: 0; }" in CONSOLE_CSS  # the form itself
    assert "minmax(170px, 1fr)" in CONSOLE_CSS  # the two dates wrap when narrow


def test_every_response_says_noindex_and_robots_txt_disallows_all():
    client = TestClient(create_app())

    for path in ("/console", "/inspect", "/health", "/openapi.json"):
        assert client.get(path).headers["x-robots-tag"] == "noindex, nofollow", path
    robots = client.get("/robots.txt")
    assert robots.text == "User-agent: *\nDisallow: /\n"


def test_api_docs_are_off_in_production_unless_asked_for(monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_ENVIRONMENT", "development")
    get_settings.cache_clear()
    assert TestClient(create_app()).get("/docs").status_code == 200

    monkeypatch.setattr(
        "memory_layer.main.get_settings",
        lambda: get_settings().model_copy(update={"environment": "production"}),
    )
    production = TestClient(create_app())
    assert production.get("/docs").status_code == 404
    assert production.get("/redoc").status_code == 404
    assert production.get("/openapi.json").status_code == 200

    monkeypatch.setattr(
        "memory_layer.main.get_settings",
        lambda: get_settings().model_copy(update={"environment": "production", "api_docs": True}),
    )
    assert TestClient(create_app()).get("/docs").status_code == 200
    get_settings.cache_clear()
