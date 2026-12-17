from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any

import psycopg

from memory_layer.memory.models import Scope
from memory_layer.storage.postgres.audit import PostgresAuditRepo
from memory_layer.storage.postgres.connectors import PostgresConnectorRepo
from memory_layer.storage.postgres.documents import PostgresDocumentRepo
from memory_layer.storage.postgres.export import PostgresExportRepo
from memory_layer.storage.postgres.idempotency import PostgresIdempotencyRepo
from memory_layer.storage.postgres.imports import PostgresImportRepo
from memory_layer.storage.postgres.jobs import PostgresJobRepo
from memory_layer.storage.postgres.keys import PostgresKeyRepo
from memory_layer.storage.postgres.memories import PostgresMemoryRepo
from memory_layer.storage.postgres.profiles import PostgresProfileRepo
from memory_layer.storage.postgres.turns import PostgresTurnRepo
from memory_layer.storage.postgres.vectors import PostgresVectorRepo


class PostgresSession:
    """A Session on one psycopg connection (autocommit; transaction() opens a real
    transaction, or a savepoint inside one)."""

    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        # The connection itself, for the Postgres backend's own code and for tests that
        # look at the database directly. Code outside storage/postgres never uses it.
        self.conn = conn
        self._audit = PostgresAuditRepo(conn)
        self._memories = PostgresMemoryRepo(conn)
        self._turns = PostgresTurnRepo(conn)
        self._keys = PostgresKeyRepo(conn)
        self._profiles = PostgresProfileRepo(conn)
        self._imports = PostgresImportRepo(conn)
        self._documents = PostgresDocumentRepo(conn)
        self._connectors = PostgresConnectorRepo(conn)
        self._export = PostgresExportRepo(conn)
        self._vectors = PostgresVectorRepo(conn)
        self._jobs = PostgresJobRepo(conn)
        self._idempotency = PostgresIdempotencyRepo(conn)

    @property
    def audit(self) -> PostgresAuditRepo:
        return self._audit

    @property
    def memories(self) -> PostgresMemoryRepo:
        return self._memories

    @property
    def turns(self) -> PostgresTurnRepo:
        return self._turns

    @property
    def keys(self) -> PostgresKeyRepo:
        return self._keys

    @property
    def profiles(self) -> PostgresProfileRepo:
        return self._profiles

    @property
    def imports(self) -> PostgresImportRepo:
        return self._imports

    @property
    def documents(self) -> PostgresDocumentRepo:
        return self._documents

    @property
    def connectors(self) -> PostgresConnectorRepo:
        return self._connectors

    @property
    def export(self) -> PostgresExportRepo:
        return self._export

    @property
    def vectors(self) -> PostgresVectorRepo:
        return self._vectors

    @property
    def jobs(self) -> PostgresJobRepo:
        return self._jobs

    @property
    def idempotency(self) -> PostgresIdempotencyRepo:
        return self._idempotency

    def transaction(self, *, force_rollback: bool = False) -> AbstractContextManager[object]:
        return self.conn.transaction(force_rollback=force_rollback)

    @contextmanager
    def lock_scope(self, scope: Scope) -> Iterator[None]:
        """A session-level advisory lock, taken before the transaction opens: inside
        one, now() is the transaction's start, so the "current" filter (valid_from <=
        now()) would miss a memory committed by whoever held the lock."""
        # As wide as what a new fact is compared with: a user's memories across agents
        # and sessions (find_similar leaves unset columns out of the filter).
        if scope.user_id is not None:
            key = f"reconcile:user:{scope.user_id}"
        else:
            key = f"reconcile:{scope.agent_id}:{scope.session_id}"
        self.conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (key,))
        try:
            yield
        finally:
            self.conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))
