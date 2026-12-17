"""Only the Postgres backend may depend on Postgres, so another backend (SQLite, for
embedded mode) can run everything else. Imports under `if TYPE_CHECKING:` don't count.
The one exception is storage.open_storage, the factory that picks the backend."""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "memory_layer"
BACKEND = SRC / "storage" / "postgres"
FACTORY = SRC / "storage" / "__init__.py"
POSTGRES_PACKAGES = {"psycopg", "psycopg_pool", "pgvector"}
POSTGRES_BACKEND = "memory_layer.storage.postgres"


def _runtime_imports(tree: ast.Module) -> list[tuple[str, str | None]]:
    """(module imported, enclosing function or None) for every runtime import."""
    found = []

    def visit(nodes, function):
        for node in nodes:
            if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
                visit(node.orelse, function)
                continue
            if isinstance(node, ast.Import):
                found.extend((alias.name, function) for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                found.append((node.module, function))
            inner = node.name if isinstance(node, ast.FunctionDef) else function
            visit(ast.iter_child_nodes(node), inner)

    visit(tree.body, None)
    return found


def _postgres(module: str) -> bool:
    return module.split(".")[0] in POSTGRES_PACKAGES or module.startswith(POSTGRES_BACKEND)


def test_only_the_postgres_backend_imports_postgres():
    offending = []
    for path in sorted(SRC.rglob("*.py")):
        if path.is_relative_to(BACKEND):
            continue
        for module, function in _runtime_imports(ast.parse(path.read_text())):
            if not _postgres(module):
                continue
            if path == FACTORY and function == "open_storage":
                continue
            offending.append(f"{path.relative_to(SRC)} imports {module}")
    assert not offending, "\n".join(offending)


def test_the_check_finds_a_postgres_import(tmp_path):
    tree = ast.parse("import psycopg\nfrom memory_layer.storage.postgres import X\n")
    assert [m for m, _ in _runtime_imports(tree) if _postgres(m)] == [
        "psycopg",
        "memory_layer.storage.postgres",
    ]
