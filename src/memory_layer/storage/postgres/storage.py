import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any

import psycopg
from pgvector.psycopg import register_vector
from psycopg_pool import ConnectionPool, PoolTimeout

from memory_layer.storage.base import Readiness
from memory_layer.storage.postgres.migrate import migrate, pending_migrations
from memory_layer.storage.postgres.session import PostgresSession


def configure_connection(conn: psycopg.Connection[Any]) -> None:
    """Teach the connection about the vector type, once the extension exists, and make
    filtered vector searches complete."""
    # Before migrations run the type doesn't exist yet; /health/ready reports that.
    with suppress(psycopg.ProgrammingError):
        register_vector(conn)
    # memory_layer's own rankings are exact (migration 0017 dropped the memories HNSW
    # index). For any HNSW index (the evaluation's baseline tables): it returns its
    # nearest ~40 rows before WHERE filters apply, so a filtered search can come back
    # short. strict_order keeps scanning until enough rows pass, in exact distance
    # order (pgvector 0.8+).
    conn.execute("SET hnsw.iterative_scan = strict_order")


class PostgresStorage:
    """Owns the connection pool. The pool opens on first use, so the app (and any test
    that never touches the database) starts fine without Postgres running.

    Connections are in autocommit mode: code that writes opens its own short
    transaction, so nothing stays open while an LLM call runs. Requests that call an
    LLM take a connection per step (db.get_connections), so none is checked out of the
    pool while the LLM works.
    """

    # Every pooled connection is in use: an overload, so 503 and retry.
    busy_errors: tuple[type[Exception], ...] = (PoolTimeout,)
    # A value Postgres can't hold (a NUL in text, a number out of range): 422.
    value_errors: tuple[type[Exception], ...] = (psycopg.DataError,)

    def __init__(self, url: str, connect_timeout: float = 5.0, max_size: int = 10) -> None:
        self._url = url
        self._connect_timeout = connect_timeout
        self._max_size = max_size
        self._pool: ConnectionPool | None = None
        # Requests run on several threads: the first few must not each open a pool.
        self._opening = threading.Lock()

    def connection(self):
        """A pooled psycopg connection, for code not yet behind the storage interface."""
        return self._get_pool().connection()

    @contextmanager
    def session(self) -> Iterator[PostgresSession]:
        with self.connection() as conn:
            yield PostgresSession(conn)

    def migrate(self, *, lock_timeout_seconds: float = 10.0) -> list[str]:
        # Its own connection, not the pool's: run before the app serves requests.
        with psycopg.connect(self._url, autocommit=True) as conn:
            return migrate(conn, lock_timeout_seconds=lock_timeout_seconds)

    def pending_migrations(self) -> list[str]:
        with psycopg.connect(self._url, autocommit=True) as conn:
            return pending_migrations(conn)

    def readiness(self, embedding_model: str | None = None) -> Readiness:
        try:
            with self.connection() as conn:
                pending = pending_migrations(conn)
                if pending or embedding_model is None:
                    recorded = None
                else:
                    vectors = PostgresSession(conn).vectors
                    vectors.record_if_unset(embedding_model)
                    recorded = vectors.model()
        except (psycopg.OperationalError, PoolTimeout):
            return "unreachable"
        # Pending files too: with MEMORY_LAYER_AUTO_MIGRATE=false the app can start before
        # its migrations ran, and shouldn't get traffic until they have.
        if pending:
            return "not migrated"
        # Vectors from another model can't be compared with this one's queries:
        # python -m memory_layer.reembed rewrites them.
        if embedding_model is not None and recorded != embedding_model:
            return "embedding model changed"
        return "ok"

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    def _get_pool(self) -> ConnectionPool:
        with self._opening:
            if self._pool is None:
                self._pool = self._open_pool()
        return self._pool

    def _open_pool(self) -> ConnectionPool:
        return ConnectionPool(
            self._url,
            min_size=1,
            max_size=self._max_size,
            timeout=self._connect_timeout,
            kwargs={"autocommit": True},
            configure=configure_connection,
            open=True,
        )
