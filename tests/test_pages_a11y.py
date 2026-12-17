"""The console and inspector: stale renders, contrast, keyboard access. Static checks
of the shipped files; the behaviour was also checked in a browser."""

import re
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parents[1] / "src" / "memory_layer"
CONSOLE_JS = (PKG / "console" / "app.js").read_text()
INSPECTOR_JS = (PKG / "inspector" / "app.js").read_text()

VIEWS = [
    "overview",
    "memories",
    "review",
    "conversation",
    "changes",
    "graph",
    "lab",
    "profile",
    "audit",
    "people",
]


def body(name: str) -> str:
    start = CONSOLE_JS.index(f"async function {name}(main) {{")
    return CONSOLE_JS[start : CONSOLE_JS.index("\n}\n", start)]


def test_a_render_only_shows_if_no_newer_one_started():
    render = CONSOLE_JS[CONSOLE_JS.index("async function render()") :]
    render = render[: render.index("\n}\n")]
    assert "await VIEWS[state.view](stage)" in render  # views draw into their own stage
    assert "if (isCurrent(stage))" in render  # and it goes on the page only if current


@pytest.mark.parametrize("view", VIEWS)
def test_a_stale_views_snapshot_is_dropped(view):
    # Every snapshot a view takes names its render, so a stale one can't describe
    # another user's page to an agent.
    calls = re.findall(r"(?<![\w.])snapshot\(", body(view))
    assert calls, view
    assert body(view).count(", main);") + body(view).count(", main)") >= len(calls)


def test_views_about_one_person_ask_for_one_first():
    assert 'if (!state.user && state.view !== "people")' in CONSOLE_JS
    assert "Pick a person first" in CONSOLE_JS


def _tokens(css: str) -> tuple[dict[str, str], dict[str, str]]:
    light_part, dark_part = css.split("@media (prefers-color-scheme: dark)", 1)
    grab = lambda part: dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})", part))  # noqa: E731
    light = grab(light_part)
    return light, {**light, **grab(dark_part.split("\n}\n", 1)[0])}


def _contrast(a: str, b: str) -> float:
    def lum(hex_: str) -> float:
        rgb = [int(hex_[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


@pytest.mark.parametrize(
    ("page", "fills"),
    [("console", ["--s-conflicted", "--s-unconfirmed"]), ("inspector", ["--bad"])],
)
def test_text_on_status_fills_meets_wcag_aa_in_both_themes(page, fills):
    css = (PKG / page / "style.css").read_text()
    for theme in _tokens(css):
        for fill in fills:
            assert _contrast(theme["--on-fill"], theme[fill]) >= 4.5, (page, fill, theme[fill])
    # No solid fill keeps hard-coded white text.
    assert "color: #fff" not in css


def test_inspector_clickables_work_from_the_keyboard():
    # Anything clickable that isn't a button is given a role, a tab stop and Enter/Space.
    assert 'node.setAttribute("role", "button")' in INSPECTOR_JS
    assert 'node.setAttribute("tabindex", "0")' in INSPECTOR_JS
    assert 'event.key === "Enter" || event.key === " "' in INSPECTOR_JS
    assert 'el("span", { class: "link' not in INSPECTOR_JS  # inline links are buttons


def test_inputs_with_only_a_placeholder_also_have_a_label():
    # Labelled by aria-label, or by being placed inside an el("label", ...).
    pattern = r'(?:const (\w+) = )?el\("(?:input|textarea)", \{(.*?)\}\s*[,)]'
    for script in (CONSOLE_JS, INSPECTOR_JS):
        for name, attrs in re.findall(pattern, script):
            if "placeholder" not in attrs or "aria-label" in attrs:
                continue
            wrapped = name and re.search(r'el\("label"[^\n]*\b' + name + r"\)", script)
            assert wrapped, f"{name or attrs[:60]} has only a placeholder"
