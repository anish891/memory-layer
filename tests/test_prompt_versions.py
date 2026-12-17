"""A prompt version names one exact text (AI-009). Every evaluation run records the
versions it used, so editing a measured prompt in place would silently make its numbers
describe a prompt that no longer exists. Each text's sha256 is pinned in
evaluation/prompt_hashes.json; a change fails here until it gets a new version name (or,
for a prompt not yet measured, the pin is updated on purpose).

Update the pins: uv run python tests/test_prompt_versions.py"""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PINS = ROOT / "evaluation" / "prompt_hashes.json"
sys.path.insert(0, str(ROOT))

from evaluation import prompts as eval_prompts  # noqa: E402
from memory_layer.memory import prompts  # noqa: E402


def current() -> dict[str, str]:
    texts = {
        **prompts.EXTRACT_PROMPTS,
        **prompts.CLASSIFY_PROMPTS,
        prompts.PROFILE_VERSION: prompts.PROFILE_SYSTEM,
        "document-extract": prompts.DOCUMENT_EXTRACT_PROMPT,  # unversioned: pinned anyway
        eval_prompts.ANSWER_VERSION: eval_prompts.ANSWER_SYSTEM,
        eval_prompts.JUDGE_VERSION: eval_prompts.JUDGE_SYSTEM,
    }
    return {name: hashlib.sha256(text.encode()).hexdigest() for name, text in sorted(texts.items())}


def measured() -> dict[str, list[str]]:
    """Which evaluation runs used each version, from their config.json."""
    runs: dict[str, list[str]] = {}
    for config in sorted((ROOT / "evaluation" / "runs").glob("*/config.json")):
        versions = json.loads(config.read_text()).get("prompt_versions", "")
        for version in filter(None, versions.split("/")):
            runs.setdefault(version, []).append(config.parent.name)
    return runs


def test_no_prompt_version_changed_in_place():
    pins = json.loads(PINS.read_text())["sha256"]
    now = current()
    runs = measured()
    changed = sorted(name for name in now.keys() & pins.keys() if now[name] != pins[name])
    assert not changed, (
        f"prompt text changed under the same name: {changed}. "
        + "; ".join(f"{n} was measured by {runs[n]}" for n in changed if n in runs)
        + ". Give the new text a new version (e.g. extract-v9) instead."
    )
    added = sorted(now.keys() - pins.keys())
    assert not added, f"new prompts {added}: pin them (see this file's docstring)"
    gone = sorted(pins.keys() - now.keys())
    assert not gone, f"pinned prompts {gone} were removed; runs that used them can't be rerun"


def test_every_measured_version_still_exists():
    # Older runs may name versions retired before the pins existed; those are listed.
    retired = set(json.loads(PINS.read_text())["retired"])
    missing = sorted(set(measured()) - current().keys() - retired)
    assert not missing, f"evaluation runs used {missing}, which no longer exist"


if __name__ == "__main__":
    retired = sorted(set(measured()) - current().keys())
    PINS.write_text(json.dumps({"sha256": current(), "retired": retired}, indent=2) + "\n")
    print(f"pinned {len(current())} prompts in {PINS.relative_to(ROOT)}; retired {retired}")
