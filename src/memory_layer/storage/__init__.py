"""Storage backends behind one interface (see storage.base)."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from memory_layer.storage.base import AuditRepo, Session, Storage

if TYPE_CHECKING:
    from memory_layer.config import Settings

__all__ = [
    "AuditRepo",
    "Session",
    "Storage",
    "open_storage",
    "script_session",
]


def open_storage(settings: "Settings") -> Storage:
    """The storage the settings describe. Opens no connection until first used."""
    from memory_layer.storage.postgres import PostgresStorage

    return PostgresStorage(settings.database_url, max_size=settings.db_pool_size)


@contextmanager
def script_session(settings: "Settings") -> Iterator[Session]:
    """One session for a command-line job, its storage closed when the job ends."""
    storage = open_storage(settings)
    try:
        with storage.session() as session:
            yield session
    finally:
        storage.close()
