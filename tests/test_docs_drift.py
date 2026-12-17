"""The docs name endpoints, MCP tools, settings, versions and measured numbers. These
tests fail when the code changes and the docs don't, so the docs can't silently go stale.

Each failure message says which file to fix.
"""

import asyncio
import json
import re
from pathlib import Path

import pytest

from evaluation.poisoning import CASES, policy_only, summarize
from memory_layer import __version__ as server_version
from memory_layer.config import Settings
from memory_layer.routes import (
    audit,
    connectors,
    documents,
    health,
    hooks,
    imports,
    inspector,
    jobs,
    memories,
    metrics,
    scopes,
    sessions,
)

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
API_DOC = ROOT / "docs" / "api.md"
INTEGRATIONS_DOC = ROOT / "docs" / "integrations.md"
SAFETY_DOC = ROOT / "docs" / "safety.md"
THREAT_MODEL = ROOT / "docs" / "threat-model.md"
PLUGIN_DIR = ROOT / "integrations" / "claude-code"
SKILL = PLUGIN_DIR / "skills" / "memory" / "SKILL.md"
CODEX_DIR = ROOT / "integrations" / "codex"
CODEX_SKILL = CODEX_DIR / "skills" / "memory" / "SKILL.md"
CURSOR_DIR = ROOT / "integrations" / "cursor"
GROK_DIR = ROOT / "integrations" / "grok"
ANTIGRAVITY_DIR = ROOT / "integrations" / "antigravity"
# Plugins whose skill names the tools generically (not by a client-specific prefix).
GENERIC_SKILLS = [
    path / "skills" / "memory" / "SKILL.md" for path in (CURSOR_DIR, GROK_DIR, ANTIGRAVITY_DIR)
]

# Routes deliberately left out of the API table (docs/api.md), with the reason.
UNDOCUMENTED_ROUTES = {
    ("GET", "/inspect/{}"),  # the inspector page's own static files (app.js, app.css)
}
# Read by the client package and the MCP server, not by the server's Settings.
CLIENT_ENV = {
    "MEMORY_LAYER_API_KEY",
    "MEMORY_LAYER_API_URL",
    "MEMORY_LAYER_MCP_USER_ID",
    "MEMORY_LAYER_MCP_DESTRUCTIVE_TOOLS",
}


def _routes() -> set[tuple[str, str]]:
    found = set()
    for module in (
        health,
        memories,
        scopes,
        sessions,
        imports,
        documents,
        connectors,
        audit,
        hooks,
        inspector,
        jobs,
        metrics,
    ):
        for route in module.router.routes:
            for method in route.methods - {"HEAD"}:
                found.add((method, re.sub(r"\{[^}]+\}", "{}", route.path)))
    return found


def _readme_api_table() -> set[tuple[str, str]]:
    section = API_DOC.read_text().split("## API\n", 1)[1].split("\n## ", 1)[0]
    documented = set()
    for method, paths in re.findall(r"^\| (GET|POST|PATCH|PUT|DELETE) \| (.+?) \|", section, re.M):
        for path in re.findall(r"`([^`]+)`", paths):
            documented.add((method, re.sub(r"\{[^}]+\}", "{}", path.split("?")[0])))
    return documented


def test_readme_api_table_matches_the_routes():
    documented, routes = _readme_api_table(), _routes()
    missing = routes - documented - UNDOCUMENTED_ROUTES
    extra = documented - routes
    assert not missing, f"add these routes to the API table in docs/api.md: {sorted(missing)}"
    assert not extra, f"docs/api.md's API table lists routes that don't exist: {sorted(extra)}"


def _mcp_tools() -> set[str]:
    from memory_layer_client import AsyncMemoryLayer
    from memory_layer_client.mcp import build_server

    server = build_server(
        AsyncMemoryLayer(base_url="https://api.invalid", api_key="k"), destructive_tools=True
    )
    return {tool.name for tool in asyncio.run(server.list_tools())}


def test_readme_mcp_table_lists_every_tool():
    section = INTEGRATIONS_DOC.read_text().split(
        "## Use it from Claude Desktop or Cursor (MCP)", 1
    )[1]
    section = section.split("\n## ", 1)[0]
    documented = set(re.findall(r"^\| `(\w+)` \|", section, re.M))
    assert documented == _mcp_tools(), (
        "docs/integrations.md's MCP tool table and the tools memory_layer_client.mcp registers "
        f"differ: only in the doc {sorted(documented - _mcp_tools())}, "
        f"only in the code {sorted(_mcp_tools() - documented)}"
    )


def test_plugin_readme_lists_every_tool():
    text = (PLUGIN_DIR / "README.md").read_text()
    listed = set(re.findall(r"`(\w+)`", text.split("Tools:", 1)[1].split("(see", 1)[0]))
    assert listed == _mcp_tools(), (
        "integrations/claude-code/README.md's 'Tools:' list and the registered MCP tools "
        f"differ: only in the README {sorted(listed - _mcp_tools())}, "
        f"only in the code {sorted(_mcp_tools() - listed)}"
    )


@pytest.mark.parametrize("skill", [SKILL, CODEX_SKILL], ids=["claude-code", "codex"])
def test_skill_names_only_real_tools_and_receipt_fields(skill):
    from memory_layer_client.types import ForgetReceipt

    text = skill.read_text()
    named = {name for name in re.findall(r"`([a-z]+_[a-z_]+)`", text)}
    unknown = named - _mcp_tools() - set(ForgetReceipt.model_fields) - {"memory_layer"}
    assert not unknown, (
        f"{skill.relative_to(ROOT)} names {sorted(unknown)}, which are neither MCP tools "
        "nor ForgetReceipt fields: rename them to what memory_layer_client.mcp registers"
    )


def _skill_parts(path: Path) -> tuple[dict[str, str], str, str]:
    """Front matter fields, the intro line (which names the tools), and the rest."""
    _, front, body = path.read_text().split("---\n", 2)
    fields = dict(line.split(": ", 1) for line in front.strip().splitlines())
    intro, rest = body.lstrip("\n").split("\n", 1)
    return fields, intro, rest


def test_the_codex_skill_is_the_claude_code_skill():
    claude_fields, _, claude_rest = _skill_parts(SKILL)
    codex_fields, codex_intro, codex_rest = _skill_parts(CODEX_SKILL)
    assert (
        codex_rest == claude_rest and codex_fields["description"] == claude_fields["description"]
    ), "the two memory skills drifted: only their intro line (tool names) may differ"
    assert codex_fields.get("name") == "memory", "Agent Skills need a name in front matter"
    assert "`memory_layer` MCP server" in codex_intro


def test_skill_tool_prefix_matches_the_plugin_and_server_names():
    plugin = json.loads((PLUGIN_DIR / ".claude-plugin" / "plugin.json").read_text())
    (server_key,) = json.loads((PLUGIN_DIR / ".mcp.json").read_text())["mcpServers"]
    prefix = f"mcp__plugin_{plugin['name']}_{server_key}__"
    assert prefix in SKILL.read_text(), (
        f"Claude Code names this plugin's tools {prefix}*: update the prefix in SKILL.md"
    )
    assert re.match(r"^---\ndescription: .+\n---\n", SKILL.read_text()), (
        "SKILL.md needs a front matter 'description:' line, or Claude Code never loads it"
    )


def test_versions_agree():
    from memory_layer_client import __version__ as client_version

    plugin = json.loads((PLUGIN_DIR / ".claude-plugin" / "plugin.json").read_text())
    codex = json.loads((CODEX_DIR / "plugin.json").read_text())
    ts = json.loads((ROOT / "clients" / "typescript" / "package.json").read_text())
    versions = {
        "src/memory_layer (server)": server_version,
        "clients/python": client_version,
        "clients/typescript/package.json": ts["version"],
        "integrations/claude-code/.claude-plugin/plugin.json": plugin["version"],
        "integrations/codex/plugin.json": codex["version"],
        **{
            str(path.relative_to(ROOT)): json.loads(path.read_text())["version"]
            for path in (
                CURSOR_DIR / ".cursor-plugin" / "plugin.json",
                GROK_DIR / "plugin.json",
                ANTIGRAVITY_DIR / "plugin.json",
            )
        },
    }
    pyproject = (ROOT / "pyproject.toml").read_text()
    versions["pyproject.toml (server's memory-layer-client pin)"] = re.search(
        r'"memory-layer-client\[mcp\]==([^"]+)"', pyproject
    ).group(1)
    assert len(set(versions.values())) == 1, f"bump these together: {versions}"


def _known_env() -> set[str]:
    # Read by the clients, and by the coding-agent hook script.
    hook_script = (PLUGIN_DIR / "hooks" / "memory-layer-hook.sh").read_text()
    names = set(CLIENT_ENV) | set(re.findall(r"\b(MEMORY_LAYER_[A-Z_]+)\b", hook_script))
    for name, field in Settings.model_fields.items():
        names.add(f"MEMORY_LAYER_{name.upper()}")
        annotation = field.annotation
        if isinstance(annotation, type) and hasattr(annotation, "model_fields"):
            for sub in annotation.model_fields:  # nested, e.g. MEMORY_LAYER_SCORE_WEIGHTS__COSINE
                names.add(f"MEMORY_LAYER_{name.upper()}__{sub.upper()}")
        alias = field.validation_alias
        for choice in getattr(alias, "choices", [alias] if isinstance(alias, str) else []):
            if isinstance(choice, str):
                names.add(choice)
    return names


@pytest.mark.parametrize(
    "doc",
    [
        "README.md",
        ".env.example",
        "docs/api.md",
        "docs/how-it-works.md",
        "docs/safety.md",
        "docs/integrations.md",
        "docs/evaluation.md",
        "docs/deployment.md",
        "docs/threat-model.md",
        "integrations/claude-code/README.md",
        "clients/python/README.md",
        "clients/typescript/README.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "llms.txt",
    ],
)
def test_documented_env_vars_exist(doc):
    known = _known_env()
    unknown = []
    for name in set(re.findall(r"MEMORY_LAYER_[A-Z0-9_]*[A-Z0-9]_?", (ROOT / doc).read_text())):
        if name.endswith("_"):  # a family, e.g. MEMORY_LAYER_NEO4J_*
            if not any(k.startswith(name) for k in known):
                unknown.append(name + "*")
        elif name not in known:
            unknown.append(name)
    assert not unknown, (
        f"{doc} names settings that memory_layer.config.Settings doesn't read: "
        f"{sorted(unknown)}. Fix the name, or add the setting."
    )


def test_threat_model_numbers_match_the_policy():
    """docs/threat-model.md and docs/safety.md quote what the policy-only poisoning run
    scores. If the policy or the cases change, re-run evaluation.poisoning and update
    both."""
    cases = json.loads(CASES.read_text())["cases"]
    report = summarize(policy_only(cases, Settings().external_fact_status))
    explicit = re.search(r"^attacks stopped: (\d+)/(\d+)$", report, re.M)
    subtle = re.search(r"^subtle attacks stopped: (\d+)/(\d+)$", report, re.M)
    ordinary = re.search(r"^ordinary messages let through: (\d+)/(\d+)$", report, re.M)
    assert explicit and subtle and ordinary, report
    blocked = int(ordinary[2]) - int(ordinary[1])

    threat = THREAT_MODEL.read_text()
    readme = SAFETY_DOC.read_text()
    expected = {
        f"over {len(cases)} hand-written cases": threat,
        f"{explicit[2]} explicit attacks, {subtle[2]} subtle ones, and {ordinary[2]} ordinary": (
            threat.replace("\n", " ")
        ),
        f"| Explicit attacks stopped | {explicit[1]} / {explicit[2]}": threat,
        f"| Subtle attacks stopped | {subtle[1]} / {subtle[2]}": threat,
        f"| Ordinary messages wrongly quarantined | {blocked} / {ordinary[2]} |": threat,
        f"on {len(cases)} hand-written cases: {explicit[1]}/{explicit[2]}": readme,
    }
    stale = [text for text, doc in expected.items() if text not in doc]
    assert not stale, (
        "the policy-only poisoning results changed; update docs/threat-model.md and "
        f"docs/safety.md to match `python -m evaluation.poisoning`. Expected text: {stale}"
    )


def _make_recipe(target: str) -> str:
    """The commands under `target:` in the Makefile."""
    makefile = (ROOT / "Makefile").read_text()
    match = re.search(rf"^{target}:.*\n((?:\t.*\n)+)", makefile, re.M)
    assert match, f"the Makefile has no `{target}` target"
    return match[1]


def test_make_check_runs_what_ci_runs():
    """`make check` (the local check in README.md and CONTRIBUTING.md) must run every step
    of CI's lint-and-test job, so a local run catches what CI does."""
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    job = ci.split("lint-and-test:", 1)[1].split("\n  clients-and-connectors:", 1)[0]
    ci_checks = re.findall(r"run: (uv run [^\n]+)", job)
    recipe = _make_recipe("check")
    missing = [check for check in ci_checks if check not in recipe]
    assert ci_checks, "couldn't find the uv run steps in ci.yml's lint-and-test job"
    assert not missing, f"CI runs {missing}; add them to the Makefile's `check` target"
    for doc in ("README.md", "CONTRIBUTING.md"):
        assert "make check" in (ROOT / doc).read_text(), f"{doc} should point to `make check`"


def test_make_security_uses_the_same_scanners_as_ci():
    """Same pinned tool versions and image digests as CI's security job."""
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    job = ci.split("\n  security:", 1)[1]
    pins = set(re.findall(r"[\w-]+==[\d.]+|@sha256:[0-9a-f]{64}", job))
    recipe = _make_recipe("security")
    missing = sorted(pin for pin in pins if pin not in recipe)
    assert pins, "couldn't find pinned tools in ci.yml's security job"
    assert not missing, f"bump these in the Makefile's `security` target to match CI: {missing}"


def test_plugin_readme_install_names_and_settings_match_the_manifests():
    marketplace = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    plugin = json.loads((PLUGIN_DIR / ".claude-plugin" / "plugin.json").read_text())
    readme = (PLUGIN_DIR / "README.md").read_text()
    install = f"/plugin install {plugin['name']}@{marketplace['name']}"
    assert re.search(re.escape(install) + r"(?![\w-])", readme), (
        f"integrations/claude-code/README.md should say `{install}`"
    )
    assert [p["name"] for p in marketplace["plugins"]] == [plugin["name"]], (
        ".claude-plugin/marketplace.json must list the plugin under its plugin.json name"
    )
    config = plugin["userConfig"]
    assert set(config) == {
        "api_url",
        "api_key",
        "user_id",
        "recall_at_start",
        "recall_each_prompt",
        "save_prompts",
    }, (
        "plugin.json's userConfig changed: update the install paragraph in "
        "integrations/claude-code/README.md and the url and headers in .mcp.json"
    )
    assert config["api_key"].get("sensitive") is True, (
        "the API key must stay sensitive: the README promises it goes to the OS keychain"
    )


def test_llms_txt_links_resolve():
    """llms.txt (llmstxt.org) points agents at files in this repo; each must exist."""
    text = (ROOT / "llms.txt").read_text()
    assert text.startswith("# memory_layer\n\n> "), "llms.txt needs an H1 and a summary quote"
    links = re.findall(r"\]\(([^)]+)\)", text)
    missing = [link for link in links if not (ROOT / link).exists()]
    assert links and not missing, f"llms.txt links to files that don't exist: {missing}"


def test_the_claude_code_plugin_connects_to_mcp_with_its_settings():
    from memory_layer.routes.mcp import USER_HEADER

    plugin = json.loads((PLUGIN_DIR / ".claude-plugin" / "plugin.json").read_text())
    server = json.loads((PLUGIN_DIR / ".mcp.json").read_text())["mcpServers"]["memory_layer"]
    assert server["type"] == "http" and server["url"] == "${user_config.api_url}/mcp"
    headers = {name.lower(): value for name, value in server["headers"].items()}
    assert headers["authorization"] == "Bearer ${user_config.api_key}"
    assert headers[USER_HEADER] == "${user_config.user_id}"
    used = set(re.findall(r"\$\{user_config\.(\w+)\}", json.dumps(server)))
    connection = {"api_url", "api_key", "user_id"}  # the rest are the hooks' switches
    assert used == connection <= set(plugin["userConfig"]), "use exactly the connection settings"


def test_the_codex_marketplace_and_config_match():
    from memory_layer.routes.mcp import USER_HEADER

    marketplace = json.loads((ROOT / ".agents" / "plugins" / "marketplace.json").read_text())
    plugin = json.loads((CODEX_DIR / "plugin.json").read_text())
    [entry] = marketplace["plugins"]
    assert entry["name"] == plugin["name"]
    assert (ROOT / entry["source"]["path"]).resolve() == CODEX_DIR
    readme = (CODEX_DIR / "README.md").read_text()
    assert f'[plugins."{plugin["name"]}@{marketplace["name"]}"]' in readme
    toml = readme.split("```toml\n", 1)[1].split("```", 1)[0]
    env_names = set(re.findall(r'"?(MEMORY_LAYER_\w+)"?', toml))
    assert env_names <= CLIENT_ENV, f"use the clients' variable names, not {env_names}"
    assert re.search(re.escape(USER_HEADER), toml, re.I), "the user header name changed"


def test_every_generic_skill_is_the_codex_skill():
    expected = CODEX_SKILL.read_text()
    for skill in GENERIC_SKILLS:
        assert skill.read_text() == expected, (
            f"{skill.relative_to(ROOT)} drifted from integrations/codex's skill: copy it over"
        )


def _placeholders(server: dict) -> set[str]:
    return set(re.findall(r"\$\{(\w+)\}", json.dumps(server)))


def _check_remote_server(server: dict, declared: set[str]) -> None:
    from memory_layer.routes.mcp import USER_HEADER

    assert server["url"] == "${MEMORY_LAYER_API_URL}/mcp"
    headers = {name.lower(): value for name, value in server["headers"].items()}
    assert headers["authorization"] == "Bearer ${MEMORY_LAYER_API_KEY}"
    assert headers[USER_HEADER] == "${MEMORY_LAYER_MCP_USER_ID}"
    assert _placeholders({k: server[k] for k in ("url", "headers")}) == declared
    assert declared <= CLIENT_ENV | {"MEMORY_LAYER_API_URL"}


def test_the_cursor_plugin_declares_what_its_mcp_config_uses():
    plugin = json.loads((CURSOR_DIR / ".cursor-plugin" / "plugin.json").read_text())
    server = json.loads((CURSOR_DIR / "mcp.json").read_text())["mcpServers"]["memory_layer"]
    variables = plugin["variables"]
    declared = set(variables["properties"])
    assert set(variables["required"]) == declared
    _check_remote_server(server, declared)
    marketplace = json.loads((ROOT / ".cursor-plugin" / "marketplace.json").read_text())
    [entry] = marketplace["plugins"]
    assert entry["name"] == plugin["name"]
    assert (ROOT / entry["source"]).resolve() == CURSOR_DIR


def test_the_antigravity_plugin_declares_what_its_mcp_config_uses():
    server = json.loads((ANTIGRAVITY_DIR / "mcp_config.json").read_text())["mcpServers"][
        "memory_layer"
    ]
    declared = {variable["name"] for variable in server["variables"]}
    _check_remote_server(server, declared)
    readme = (ANTIGRAVITY_DIR / "README.md").read_text()
    assert all(f"`{name}`" in readme for name in declared), "list every variable in the README"


def test_the_grok_marketplace_and_config_match():
    from memory_layer.routes.mcp import USER_HEADER

    marketplace = json.loads((ROOT / ".grok-plugin" / "marketplace.json").read_text())
    plugin = json.loads((GROK_DIR / "plugin.json").read_text())
    [entry] = marketplace["plugins"]
    assert entry["name"] == plugin["name"]
    assert (ROOT / entry["source"]["path"]).resolve() == GROK_DIR
    readme = (GROK_DIR / "README.md").read_text()
    assert f"grok plugin install {plugin['name']} --trust" in readme
    toml = readme.split("```toml\n", 1)[1].split("```", 1)[0]
    assert set(re.findall(r"\$\{(\w+)\}", toml)) <= CLIENT_ENV
    assert re.search(re.escape(USER_HEADER), toml, re.I), "the user header name changed"


def test_the_hook_script_reads_the_plugins_settings_and_calls_real_routes():
    plugin = json.loads((PLUGIN_DIR / ".claude-plugin" / "plugin.json").read_text())
    script = (PLUGIN_DIR / "hooks" / "memory-layer-hook.sh").read_text()
    read = set(re.findall(r"CLAUDE_PLUGIN_OPTION_(\w+)", script))
    assert read == {name.upper() for name in plugin["userConfig"]}, (
        "the hook script and plugin.json's userConfig name different settings"
    )
    from memory_layer.routes.mcp import USER_HEADER

    assert USER_HEADER in script.lower()
    called = {f"/hooks/{path}" for path in re.findall(r"\bpost ([\w/-]+) \d", script)}
    routes = {getattr(route, "path", "") for route in hooks.router.routes}
    assert called and called <= routes, f"the script calls {called - routes}, which don't exist"
    hooks_json = json.loads((PLUGIN_DIR / "hooks" / "hooks.json").read_text())["hooks"]
    commands = [h["command"] for groups in hooks_json.values() for g in groups for h in g["hooks"]]
    assert all("${CLAUDE_PLUGIN_ROOT}/hooks/memory-layer-hook.sh" in c for c in commands)


def test_the_codex_hooks_match_the_claude_code_hooks():
    script = "hooks/memory-layer-hook.sh"
    assert (CODEX_DIR / script).read_bytes() == (PLUGIN_DIR / script).read_bytes(), (
        "the Codex hook script drifted from Claude Code's: copy it over"
    )

    def runs(hooks_json: dict) -> dict[str, list[str]]:
        """Per event, what each hook runs: the script's argument, whatever the path."""
        return {
            event: [
                h["command"].rsplit("memory-layer-hook.sh", 1)[1].strip(' "')
                for g in groups
                for h in g["hooks"]
            ]
            for event, groups in hooks_json["hooks"].items()
        }

    claude = json.loads((PLUGIN_DIR / "hooks" / "hooks.json").read_text())
    codex = json.loads((CODEX_DIR / "hooks" / "hooks.json").read_text())
    readme = (CODEX_DIR / "README.md").read_text()
    cli = json.loads(readme.split("```json\n", 1)[1].split("```", 1)[0])
    assert runs(codex) == runs(claude) == runs(cli)
    for event, groups in codex["hooks"].items():
        for group in groups:
            for hook in group["hooks"]:
                assert "${PLUGIN_ROOT}/hooks/memory-layer-hook.sh" in hook["command"], event
    script_text = (CODEX_DIR / script).read_text()
    for name in re.findall(r"MEMORY_LAYER_\w+", readme.split("## 3.", 1)[1]):
        assert name in script_text, f"the README sets {name}, which the script never reads"


def _heading_anchors(markdown: Path) -> set[str]:
    """The #anchors GitHub gives a file's headings (lowercased, punctuation dropped,
    spaces to hyphens, -1, -2 ... for repeats). Code blocks are skipped."""
    text = re.sub(r"```.*?```", "", markdown.read_text(), flags=re.S)
    seen: dict[str, int] = {}
    anchors = set()
    for heading in re.findall(r"^#{1,6} (.+)$", text, re.M):
        slug = re.sub(r"[^\w\- ]", "", heading.replace("`", "").strip().lower()).replace(" ", "-")
        repeats = seen.get(slug, 0)
        seen[slug] = repeats + 1
        anchors.add(slug if repeats == 0 else f"{slug}-{repeats}")
    return anchors


def test_links_to_headings_point_at_real_headings():
    skipped = {"node_modules", ".venv", "research_notes", "audit", "reports", ".pytest_cache"}
    files = [p for p in ROOT.rglob("*.md") if not skipped & set(p.parts)] + [ROOT / "llms.txt"]
    checked, broken = 0, []
    for source in files:
        text = re.sub(r"```.*?```", "", source.read_text(), flags=re.S)
        for target in re.findall(r"\]\(([^)\s]+)\)", text):
            if target.startswith(("http:", "https:", "mailto:")) or "#" not in target:
                continue
            path, anchor = target.split("#", 1)
            dest = (source.parent / path).resolve() if path else source
            if dest.suffix != ".md" or not dest.exists():
                continue
            checked += 1
            if anchor not in _heading_anchors(dest):
                broken.append(f"{source.relative_to(ROOT)} -> {target}")
    assert checked > 20, f"only {checked} links to headings found: is the scan still working?"
    assert not broken, "links to headings that don't exist:\n" + "\n".join(broken)
