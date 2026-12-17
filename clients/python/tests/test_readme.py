"""README.md's method table must name real methods, and both clients must have them."""

import inspect
import re
from pathlib import Path

from memory_layer_client import AsyncMemoryLayer, MemoryLayer

README = Path(__file__).resolve().parent.parent / "README.md"


def _public(cls) -> set[str]:
    return {name for name, _ in inspect.getmembers(cls, callable) if not name.startswith("_")}


def test_readme_names_only_real_methods():
    section = README.read_text().split("## What you can call", 1)[1].split("\n## ", 1)[0]
    named = set(re.findall(r"`(\w+)\(", section))
    missing = named - _public(MemoryLayer)
    assert named and not missing, (
        f"clients/python/README.md lists {sorted(missing)}, which MemoryLayer doesn't have"
    )
    undocumented = _public(MemoryLayer) - named - {"close"}  # close(): releases the HTTP client
    assert not undocumented, (
        f"add {sorted(undocumented)} to the 'What you can call' table in README.md"
    )


def test_sync_and_async_clients_have_the_same_methods():
    sync_only = _public(MemoryLayer) - _public(AsyncMemoryLayer)
    async_only = _public(AsyncMemoryLayer) - _public(MemoryLayer)
    assert not sync_only and not async_only, (
        "README.md says the two clients have the same methods: "
        f"only sync {sorted(sync_only)}, only async {sorted(async_only)}"
    )
