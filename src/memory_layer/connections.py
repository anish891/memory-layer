"""Session helpers. Mainly for code that waits on an LLM between database steps.

Such code (adding memories, reflecting, refreshing a profile) takes a session only
around each step, so no connection sits idle, checked out of the pool, while the LLM
works. It is given either one session (a script's, or a test's transaction) or a
source of pooled ones (Storage.session), and uses checkout() for each step.
"""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any

from memory_layer.storage import Session

# Opens a pooled session; it goes back to the pool when the block ends.
Sessions = Callable[[], AbstractContextManager[Session]]
DB = Session | Sessions


def one(cursor: Any) -> tuple:
    """The row a statement always returns (INSERT/UPDATE ... RETURNING, a count)."""
    row = cursor.fetchone()
    if row is None:
        raise RuntimeError("the statement returned no row")
    return row


@contextmanager
def checkout(db: DB) -> Iterator[Session]:
    """The session given, or one from the source, handed back when the block ends."""
    if callable(db):
        with db() as session:
            yield session
    else:
        yield db
