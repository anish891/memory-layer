"""Bring the database schema up to date.

    uv run python -m memory_layer.migrate               # apply pending migrations
    uv run python -m memory_layer.migrate --check       # exit 1 if any are pending
    uv run python -m memory_layer.migrate --if-enabled  # only if MEMORY_LAYER_AUTO_MIGRATE

The image runs the --if-enabled form before it starts serving.
"""

import argparse
import sys

from memory_layer.config import get_settings
from memory_layer.storage import open_storage
from memory_layer.storage.base import MigrationError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bring the database schema up to date.")
    parser.add_argument("--check", action="store_true", help="exit 1 if any are pending")
    parser.add_argument(
        "--if-enabled", action="store_true", help="do nothing if MEMORY_LAYER_AUTO_MIGRATE=false"
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    if args.if_enabled and not settings.auto_migrate:
        print("MEMORY_LAYER_AUTO_MIGRATE is false: not migrating")
        return 0
    storage = open_storage(settings)
    try:
        if args.check:
            pending = storage.pending_migrations()
            print(f"{len(pending)} pending migration(s): {', '.join(pending) or 'none'}")
            return 1 if pending else 0
        applied = storage.migrate(lock_timeout_seconds=settings.migration_lock_timeout_seconds)
    except MigrationError as exc:
        print(f"not migrating: {exc}", file=sys.stderr)
        return 2
    finally:
        storage.close()
    print(f"applied {len(applied)} migration(s): {', '.join(applied) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
