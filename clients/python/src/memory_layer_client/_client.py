"""The sync (MemoryLayer) and async (AsyncMemoryLayer) clients.

Both send exactly the same requests (built in _requests.py); only the transport differs.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import warnings
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from memory_layer_client import _requests as r
from memory_layer_client import types as t
from memory_layer_client._errors import APIConnectionError, error_for
from memory_layer_client._requests import NOT_GIVEN, Fact, Messages, NotGiven, Order
from memory_layer_client._version import __version__

DEFAULT_BASE_URL = "http://localhost:8000"
# add waits on the server's LLM, which can take a while on a slow or free model.
DEFAULT_TIMEOUT = 120.0
DEFAULT_MAX_RETRIES = 2

# Only failures where the request never reached the server are retried, so a retry
# can't store the same conversation twice.
_RETRYABLE = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _warn_if_clear_text(base_url: str) -> None:
    """The key travels in a header: over plain http to another machine, anyone on the
    path can read it. Loopback is fine (a local server or an SSH tunnel)."""
    parts = urlsplit(base_url)
    host = (parts.hostname or "").lower()
    local = host in _LOOPBACK_HOSTS or host.endswith(".localhost") or host.startswith("127.")
    if parts.scheme == "http" and not local:
        warnings.warn(
            f"sending an API key over plain http to {host}: use https (put a TLS proxy "
            "in front of memory_layer), or silence this with warnings.filterwarnings",
            UserWarning,
            stacklevel=4,
        )


class _Base:
    def __init__(
        self,
        api_key: str | None,
        base_url: str | None,
        max_retries: int,
    ) -> None:
        self.api_key = api_key if api_key is not None else os.environ.get("MEMORY_LAYER_API_KEY")
        self.base_url = (
            base_url or os.environ.get("MEMORY_LAYER_API_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.max_retries = max_retries
        if self.api_key:
            _warn_if_clear_text(self.base_url)

    def _headers(self) -> dict[str, str]:
        headers = {"User-Agent": f"memory-layer-client-python/{__version__}"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _url(self, request: r.Request) -> str:
        return self.base_url + request.path

    @staticmethod
    def _parse(request: r.Request, response: httpx.Response) -> Any:
        if response.is_error:
            raise error_for(response)
        result = request.result(response.json())
        if request.paged:
            page = t.Page(result)
            page.next_cursor = response.headers.get("X-Next-Cursor")
            return page
        return result

    @staticmethod
    def _backoff(attempt: int) -> float:
        return min(0.5 * 2**attempt, 8.0)

    def __repr__(self) -> str:
        return f"{type(self).__name__}(base_url={self.base_url!r})"


class MemoryLayer(_Base):
    """Client for a memory_layer server.

        from memory_layer_client import MemoryLayer

        client = MemoryLayer(api_key="mr_...", base_url="http://localhost:8000")
        client.add("I moved to Pune last month.", user_id="asha")
        for memory in client.search("where does she live", user_id="asha").memories:
            print(memory.text)

    api_key and base_url default to MEMORY_LAYER_API_KEY and MEMORY_LAYER_API_URL.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        timeout: float | httpx.Timeout = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        http_client: httpx.Client | None = None,
    ) -> None:
        super().__init__(api_key, base_url, max_retries)
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(timeout=timeout)

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> MemoryLayer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _send(self, request: r.Request) -> Any:
        attempt = 0
        while True:
            try:
                response = self._http.request(
                    request.method,
                    self._url(request),
                    json=request.json,
                    params=request.params or None,
                    files=request.files,
                    data=request.data,
                    headers=self._headers() | request.headers,
                )
            except _RETRYABLE as exc:
                if attempt >= self.max_retries:
                    raise APIConnectionError(f"memory_layer API unreachable: {exc}") from exc
                time.sleep(self._backoff(attempt))
                attempt += 1
                continue
            except httpx.HTTPError as exc:
                raise APIConnectionError(f"memory_layer API request failed: {exc}") from exc
            return self._parse(request, response)

    # --- Memories -----------------------------------------------------------------

    def add(
        self,
        messages: Messages,
        *,
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        observed_at: datetime | str | None = None,
        project: str | None = None,
        idempotency_key: str | None = None,
    ) -> t.AddResult:
        """Extract facts from conversation turns and reconcile them with what's stored.

        messages is a string (one user turn) or a list of {"role", "content"} dicts,
        optionally with "id" and "timestamp". Give at least one of user_id, agent_id,
        session_id. observed_at: when the conversation took place, for messages
        without a timestamp (defaults to now); set it when importing past ones.
        project (e.g. "github.com/owner/repo"): tag the facts learned with it, and
        compare them only with that project's memories and those in no project.
        idempotency_key: send the same one when you retry this add (after a timeout,
        say): if the first finished, you get its answer instead of a second extraction.
        """
        return self._send(
            r.add(
                messages,
                r.scope(user_id, agent_id, session_id),
                observed_at,
                project,
                idempotency_key,
            )
        )

    def add_facts(
        self,
        facts: Sequence[Fact | Mapping[str, Any]],
        *,
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        project: str | None = None,
    ) -> t.AddResult:
        """Store facts you extracted yourself. They skip extraction but are still
        compared with existing memories (duplicate, refines, contradicts)."""
        return self._send(r.add_facts(facts, r.scope(user_id, agent_id, session_id), project))

    def search(
        self,
        query: str,
        *,
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        k: int = 10,
        include_history: bool = False,
        kinds: Sequence[str] | None = None,
        open_items_only: bool = False,
        include_unconfirmed: bool = True,
        metadata: Mapping[str, Any] | None = None,
        where: Mapping[str, Any] | None = None,
        turns_k: int = 0,
        include_quarantined: bool = False,
        trust: Sequence[str] | None = None,
        as_of: datetime | str | None = None,
        valid_at: datetime | str | None = None,
        sensitivity: Sequence[str] | None = None,
        exclude_sensitivity: Sequence[str] | None = None,
        chunks_k: int = 0,
        include_sources: Sequence[str] | None = None,
        project: str | None = None,
    ) -> t.SearchResult:
        """Memories ranked for a query, best first, each with its score breakdown.
        turns_k also returns that many of the closest stored conversation turns,
        chunks_k that many of the closest document chunks (in result.chunks).
        include_sources, e.g. ["chunks"], limits what comes back. project: only that
        project's memories and those in no project."""
        body = r.search_body(
            query,
            r.scope(user_id, agent_id, session_id),
            k=k,
            include_history=include_history,
            kinds=kinds,
            open_items_only=open_items_only,
            include_unconfirmed=include_unconfirmed,
            metadata=metadata,
            where=where,
            turns_k=turns_k,
            order_by="created_at",
            include_quarantined=include_quarantined,
            trust=trust,
            as_of=as_of,
            valid_at=valid_at,
            sensitivity=sensitivity,
            exclude_sensitivity=exclude_sensitivity,
            chunks_k=chunks_k,
            include_sources=include_sources,
            project=project,
        )
        return self._send(r.search(body))

    def list_memories(
        self,
        *,
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        k: int = 10,
        include_history: bool = False,
        kinds: Sequence[str] | None = None,
        open_items_only: bool = False,
        include_unconfirmed: bool = True,
        metadata: Mapping[str, Any] | None = None,
        where: Mapping[str, Any] | None = None,
        order_by: Order = "created_at",
        include_quarantined: bool = False,
        trust: Sequence[str] | None = None,
        as_of: datetime | str | None = None,
        valid_at: datetime | str | None = None,
        sensitivity: Sequence[str] | None = None,
        exclude_sensitivity: Sequence[str] | None = None,
    ) -> t.SearchResult:
        """Memories matching filters, without ranking: newest first, or soonest due
        first with order_by="due_at"."""
        body = r.search_body(
            None,
            r.scope(user_id, agent_id, session_id),
            k=k,
            include_history=include_history,
            kinds=kinds,
            open_items_only=open_items_only,
            include_unconfirmed=include_unconfirmed,
            metadata=metadata,
            where=where,
            turns_k=0,
            order_by=order_by,
            include_quarantined=include_quarantined,
            trust=trust,
            as_of=as_of,
            valid_at=valid_at,
            sensitivity=sensitivity,
            exclude_sensitivity=exclude_sensitivity,
        )
        return self._send(r.search(body))

    def batch_search(self, queries: Mapping[str, Mapping[str, Any]]) -> dict[str, t.SearchResult]:
        """Several named searches or listings in one round trip. Each value takes the
        same fields as search's arguments, e.g.
        {"open": {"user_id": "asha", "open_items_only": True}}."""
        return self._send(r.batch_search(queries))

    def explain(self, memory_id: str) -> t.Explanation:
        """Why a memory is believed: its sources, versions, conflicts, last ranking."""
        return self._send(r.explain(memory_id))

    def history(self, memory_id: str, *, accesses: int | None = None) -> t.History:
        """Every version of a memory, every audit entry that changed them, and the newest
        `accesses` searches that returned them (the server's default: 20; at most 500).
        `more_accesses` says whether older ones were left out."""
        return self._send(r.history(memory_id, accesses))

    def confirm(
        self,
        memory_id: str,
        *,
        source_message_id: str | None = None,
        source_excerpt: str | None = None,
        actor: str | None = None,
    ) -> t.Memory:
        """Confirm an unconfirmed fact, or settle a conflict in favour of this memory.
        A quarantined fact is released with release() instead."""
        return self._send(r.confirm(memory_id, source_message_id, source_excerpt, actor))

    def release(self, memory_id: str, *, actor: str | None = None) -> t.Memory:
        """Admin keys only: release a quarantined fact after review. It is compared with
        current memories first; returns the memory now believed (the fact, or the
        memory it repeated)."""
        return self._send(r.release(memory_id, actor))

    def reject(self, memory_id: str, *, actor: str | None = None) -> t.Memory:
        """Discard a misheard fact; the earlier belief stays."""
        return self._send(r.reject(memory_id, actor))

    def update(
        self,
        memory_id: str,
        *,
        metadata: Mapping[str, Any] | None = None,
        expires_at: datetime | str | NotGiven | None = NOT_GIVEN,
        actor: str | None = None,
        reason: str | None = None,
    ) -> t.Memory:
        """Change a memory's metadata (merged; a key set to None is removed) or expiry
        (None clears it). Text changes go through add, so they're versioned."""
        return self._send(r.update(memory_id, metadata, expires_at, actor, reason))

    def close_item(self, memory_id: str, *, note: str | None = None) -> t.Memory:
        """Mark a commitment as done or a complaint as resolved."""
        return self._send(r.close(memory_id, note))

    # --- Users --------------------------------------------------------------------

    def import_source(
        self,
        user_id: str,
        *,
        source_id: str,
        kind: str,
        version: str,
        messages: Messages | None = None,
        document: str | None = None,
        observed_at: datetime | str | None = None,
    ) -> t.ImportResult:
        """Import one version of a source (an email thread, a page, a file) about a user.
        Give messages (each with a stable "id") or a document's text. The same version
        again is skipped; a new version extracts only messages not imported before.
        source_id must be opaque (no email addresses or titles)."""
        return self._send(
            r.import_source(
                user_id,
                source_id,
                kind,
                version,
                messages=messages,
                document=document,
                observed_at=observed_at,
            )
        )

    def imports(
        self,
        user_id: str,
        *,
        kind: str | None = None,
        source_id: str | None = None,
        limit: int = 100,
    ) -> list[t.ImportRecord]:
        """What was imported about a user, newest first."""
        return self._send(r.imports(user_id, kind, source_id, limit))

    def revert_imports(
        self,
        user_id: str,
        *,
        reason: str,
        source_id: str | None = None,
        kind: str | None = None,
        dry_run: bool = True,
    ) -> t.RevertReport:
        """Undo what a source, or every source of a kind, taught about a user. A dry run
        unless dry_run=False."""
        return self._send(r.revert_imports(user_id, reason, source_id, kind, dry_run))

    def users(
        self, *, contains: str | None = None, limit: int = 100, cursor: str | None = None
    ) -> t.UserList:
        """Users with current memories, most recently active first (an agent key sees
        only its own users). For the next page, pass the result's next_cursor."""
        return self._send(r.users(contains, limit, cursor))

    def turns(self, user_id: str, *, limit: int = 200, cursor: str | None = None) -> t.Conversation:
        """The user's conversation as kept: the newest turns, oldest first, after
        sensitive-data screening, each with the memories it led to. For reviewers and
        consoles; agents should use search. Audited as a read. For older turns, pass
        the result's next_cursor."""
        return self._send(r.turns(user_id, limit, cursor))

    def prefetch(self, user_id: str, *, project: str | None = None) -> t.Prefetch:
        """What an agent should know at conversation start, without a query. project:
        only that project's memories and those in no project."""
        return self._send(r.prefetch(user_id, project))

    def forget(self, user_id: str, *, reason: str) -> t.ForgetReceipt:
        """Erase everything remembered about a user. Keep the receipt. The reason is
        stored forever, so describe the request, not the person."""
        return self._send(r.forget(user_id, reason))

    def forget_memory(
        self, memory_id: str, *, reason: str, versions: str = "all", sources: bool = True
    ) -> t.MemoryForgetReceipt:
        """Forget one memory, not the whole user: it and its versions (versions="this"
        for only this one, e.g. a corrected fact's old wording), the observations drawn
        from them, and the messages they came from (sources=False keeps those). Needs a
        key with erase access. Keep the receipt."""
        return self._send(r.forget_memory(memory_id, reason, versions, sources))

    def forget_session(
        self, session_id: str, *, reason: str, agent_id: str | None = None
    ) -> t.SessionForgetReceipt:
        """Forget what a session stored with no user id (an anonymous chat, a call before
        the caller was identified): no user's forget reaches it. agent_id: only that
        agent's rows. Admin keys only. Keep the receipt."""
        return self._send(r.forget_session(session_id, reason, agent_id))

    def export(self, user_id: str, *, reason: str) -> Iterator[dict[str, Any]]:
        """Everything stored about a user, for an access or portability request
        (admin keys only; audited). Yields the export's lines as they arrive: a
        header, {"type": kind, "row": {...}} per stored row, then {"type": "end",
        "counts": ...}. Without the end line, the export was cut short."""
        with self._http.stream(
            "GET",
            self.base_url + r.export_path(user_id),
            params={"reason": reason},
            headers=self._headers(),
        ) as response:
            if response.is_error:
                response.read()
                raise error_for(response)
            for line in response.iter_lines():
                if line:
                    yield json.loads(line)

    def revert(
        self,
        user_id: str,
        *,
        reason: str,
        source_message_ids: Sequence[str] | None = None,
        session_id: str | None = None,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
        trust: Sequence[str] | None = None,
        dry_run: bool = False,
        document_ids: Sequence[str] | None = None,
    ) -> t.RevertReport:
        """Undo what some sources taught memory_layer about a user (a poisoned document,
        a session): their memories stop being believed, the versions they replaced come
        back, and their turns stop being returned. dry_run reports without changing."""
        return self._send(
            r.revert(
                user_id,
                reason,
                source_message_ids=source_message_ids,
                session_id=session_id,
                since=since,
                until=until,
                trust=trust,
                dry_run=dry_run,
                document_ids=document_ids,
            )
        )

    # --- Documents and connectors ----------------------------------------------------

    def add_document(
        self,
        text: str | None = None,
        *,
        path: str | os.PathLike[str] | None = None,
        data: bytes | None = None,
        filename: str | None = None,
        content_type: str | None = None,
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        title: str | None = None,
        external_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        trust: str | None = None,
        expires_at: datetime | str | None = None,
        connector_id: str | None = None,
        extract_facts: bool = True,
        actor: str | None = None,
    ) -> t.IngestResult:
        """Give memory_layer a document to read: its text, a file's path, or a file's
        bytes (data, with filename). It is versioned by content, cut into searchable
        chunks and, unless extract_facts is False, facts are learned from it (held
        unconfirmed: documents are external). external_id makes a re-send of the same
        source a new version; connector_id names the connector pushing it."""
        if text is not None and (path is not None or data is not None):
            raise ValueError("give the document's text, or a file, not both")
        file = _file(path, data, filename, content_type) if text is None else None
        return self._send(
            r.add_document(
                r.scope(user_id, agent_id, session_id),
                text=text,
                file=file,
                title=title,
                external_id=external_id,
                metadata=metadata,
                trust=trust,
                expires_at=expires_at,
                connector_id=connector_id,
                extract_facts=extract_facts,
                actor=actor,
            )
        )

    def documents(
        self,
        user_id: str,
        *,
        limit: int = 100,
        include_forgotten: bool = False,
        cursor: str | None = None,
    ) -> t.Page[t.DocumentSummary]:
        """A user's documents, newest change first. A list; its next_cursor, passed as
        cursor=, gets the next page."""
        return self._send(r.documents(user_id, limit, include_forgotten, cursor))

    def document(self, document_id: str) -> t.DocumentDetail:
        """A document's versions, chunk offsets (never text) and audit entries."""
        return self._send(r.document(document_id))

    def job(self, job_id: str) -> t.Job:
        """A background job's status and, once done, its result."""
        return self._send(r.job(job_id))

    def delete_document(
        self, document_id: str, *, reason: str, dry_run: bool = False
    ) -> t.DeleteReceipt:
        """Delete a document: facts it alone taught are reverted (what they replaced
        comes back); facts with other sources stay. Returns a receipt."""
        return self._send(r.delete_document(document_id, reason, dry_run))

    def create_connector(
        self,
        type: str,
        name: str,
        *,
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
    ) -> t.Connector:
        """Record a connector that will push documents with its connector_id. Its
        credentials stay with it: the server keeps none."""
        return self._send(r.create_connector(r.scope(user_id, agent_id, session_id), type, name))

    def connectors(
        self, user_id: str, *, include_disconnected: bool = False, limit: int = 100
    ) -> list[t.Connector]:
        return self._send(r.connectors(user_id, include_disconnected, limit))

    def connector(self, connector_id: str) -> t.Connector:
        return self._send(r.connector(connector_id))

    def pause_connector(self, connector_id: str) -> t.Connector:
        """Refuse the connector's documents until it is resumed."""
        return self._send(r.connector(connector_id, "pause"))

    def disconnect_connector(
        self, connector_id: str, *, reason: str, forget: bool = False, dry_run: bool = False
    ) -> t.ConnectorReceipt:
        """Stop a connector; with forget, also undo and erase everything it taught.
        Returns one receipt. Revoke the connector's own credentials where it runs."""
        return self._send(r.disconnect_connector(connector_id, reason, forget, dry_run))

    def resume_connector(self, connector_id: str) -> t.Connector:
        return self._send(r.connector(connector_id, "resume"))

    def report_sync_run(
        self,
        connector_id: str,
        *,
        started_at: datetime | str,
        finished_at: datetime | str,
        added: int = 0,
        updated: int = 0,
        deleted: int = 0,
        skipped: int = 0,
        failed: int = 0,
    ) -> t.Connector:
        """Record what a run did, as counts (an audit entry and the connector's last
        sync)."""
        return self._send(
            r.report_sync_run(
                connector_id,
                started_at=started_at,
                finished_at=finished_at,
                added=added,
                updated=updated,
                deleted=deleted,
                skipped=skipped,
                failed=failed,
            )
        )

    def profile(self, user_id: str) -> t.Profile:
        """The user's profile card: lines citing the memories they rest on."""
        return self._send(r.profile(user_id))

    def refresh_profile(self, user_id: str) -> t.Profile:
        """Rewrite the profile from current memories (one LLM call on the server)."""
        return self._send(r.refresh_profile(user_id))

    def reflect(self, user_id: str) -> t.ReflectionResult:
        """Derive observations that follow from several memories together."""
        return self._send(r.reflect(user_id))

    # --- Audit --------------------------------------------------------------------

    def record_event(
        self,
        action: str,
        *,
        actor: str,
        user_id: str | None = None,
        memory_id: str | None = None,
        reason: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> t.AuditEntry:
        """Add your app's own APP_* event (e.g. APP_CONSENT) to the hash-chained log.
        The log is never erased, so keep personal details out of payload."""
        return self._send(r.record_event(action, actor, user_id, memory_id, reason, payload))

    def audit_entries(
        self,
        user_id: str,
        *,
        action: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> t.Page[t.AuditEntry]:
        """Newest first: what the log records about one user. A list; its next_cursor,
        passed as cursor=, gets older entries."""
        return self._send(r.audit_entries(user_id, action, limit, cursor))

    def verify_audit(
        self,
        receipt: t.ForgetReceipt | None = None,
        *,
        anchor_seq: int | None = None,
        anchor_hash: str | None = None,
    ) -> t.ChainReport:
        """Recompute the hash chain. With a forget receipt, also check the log still
        contains that point."""
        return self._send(r.verify_audit(receipt, anchor_seq, anchor_hash))

    def health(self) -> t.Health:
        return self._send(r.health())


class AsyncMemoryLayer(_Base):
    """The asyncio version of MemoryLayer, with the same methods.

    async with AsyncMemoryLayer() as client:
        await client.add("I moved to Pune last month.", user_id="asha")
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        timeout: float | httpx.Timeout = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(api_key, base_url, max_retries)
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=timeout)

    async def close(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> AsyncMemoryLayer:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def _send(self, request: r.Request) -> Any:
        attempt = 0
        while True:
            try:
                response = await self._http.request(
                    request.method,
                    self._url(request),
                    json=request.json,
                    params=request.params or None,
                    files=request.files,
                    data=request.data,
                    headers=self._headers() | request.headers,
                )
            except _RETRYABLE as exc:
                if attempt >= self.max_retries:
                    raise APIConnectionError(f"memory_layer API unreachable: {exc}") from exc
                await asyncio.sleep(self._backoff(attempt))
                attempt += 1
                continue
            except httpx.HTTPError as exc:
                raise APIConnectionError(f"memory_layer API request failed: {exc}") from exc
            return self._parse(request, response)

    async def add(
        self,
        messages: Messages,
        *,
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        observed_at: datetime | str | None = None,
        project: str | None = None,
        idempotency_key: str | None = None,
    ) -> t.AddResult:
        return await self._send(
            r.add(
                messages,
                r.scope(user_id, agent_id, session_id),
                observed_at,
                project,
                idempotency_key,
            )
        )

    async def add_facts(
        self,
        facts: Sequence[Fact | Mapping[str, Any]],
        *,
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        project: str | None = None,
    ) -> t.AddResult:
        return await self._send(r.add_facts(facts, r.scope(user_id, agent_id, session_id), project))

    async def search(
        self,
        query: str,
        *,
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        k: int = 10,
        include_history: bool = False,
        kinds: Sequence[str] | None = None,
        open_items_only: bool = False,
        include_unconfirmed: bool = True,
        metadata: Mapping[str, Any] | None = None,
        where: Mapping[str, Any] | None = None,
        turns_k: int = 0,
        include_quarantined: bool = False,
        trust: Sequence[str] | None = None,
        as_of: datetime | str | None = None,
        valid_at: datetime | str | None = None,
        sensitivity: Sequence[str] | None = None,
        exclude_sensitivity: Sequence[str] | None = None,
        chunks_k: int = 0,
        include_sources: Sequence[str] | None = None,
        project: str | None = None,
    ) -> t.SearchResult:
        body = r.search_body(
            query,
            r.scope(user_id, agent_id, session_id),
            k=k,
            include_history=include_history,
            kinds=kinds,
            open_items_only=open_items_only,
            include_unconfirmed=include_unconfirmed,
            metadata=metadata,
            where=where,
            turns_k=turns_k,
            order_by="created_at",
            include_quarantined=include_quarantined,
            trust=trust,
            as_of=as_of,
            valid_at=valid_at,
            sensitivity=sensitivity,
            exclude_sensitivity=exclude_sensitivity,
            chunks_k=chunks_k,
            include_sources=include_sources,
            project=project,
        )
        return await self._send(r.search(body))

    async def list_memories(
        self,
        *,
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        k: int = 10,
        include_history: bool = False,
        kinds: Sequence[str] | None = None,
        open_items_only: bool = False,
        include_unconfirmed: bool = True,
        metadata: Mapping[str, Any] | None = None,
        where: Mapping[str, Any] | None = None,
        order_by: Order = "created_at",
        include_quarantined: bool = False,
        trust: Sequence[str] | None = None,
        as_of: datetime | str | None = None,
        valid_at: datetime | str | None = None,
        sensitivity: Sequence[str] | None = None,
        exclude_sensitivity: Sequence[str] | None = None,
    ) -> t.SearchResult:
        body = r.search_body(
            None,
            r.scope(user_id, agent_id, session_id),
            k=k,
            include_history=include_history,
            kinds=kinds,
            open_items_only=open_items_only,
            include_unconfirmed=include_unconfirmed,
            metadata=metadata,
            where=where,
            turns_k=0,
            order_by=order_by,
            include_quarantined=include_quarantined,
            trust=trust,
            as_of=as_of,
            valid_at=valid_at,
            sensitivity=sensitivity,
            exclude_sensitivity=exclude_sensitivity,
        )
        return await self._send(r.search(body))

    async def batch_search(
        self, queries: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, t.SearchResult]:
        return await self._send(r.batch_search(queries))

    async def explain(self, memory_id: str) -> t.Explanation:
        return await self._send(r.explain(memory_id))

    async def history(self, memory_id: str, *, accesses: int | None = None) -> t.History:
        return await self._send(r.history(memory_id, accesses))

    async def confirm(
        self,
        memory_id: str,
        *,
        source_message_id: str | None = None,
        source_excerpt: str | None = None,
        actor: str | None = None,
    ) -> t.Memory:
        return await self._send(r.confirm(memory_id, source_message_id, source_excerpt, actor))

    async def release(self, memory_id: str, *, actor: str | None = None) -> t.Memory:
        return await self._send(r.release(memory_id, actor))

    async def reject(self, memory_id: str, *, actor: str | None = None) -> t.Memory:
        return await self._send(r.reject(memory_id, actor))

    async def update(
        self,
        memory_id: str,
        *,
        metadata: Mapping[str, Any] | None = None,
        expires_at: datetime | str | NotGiven | None = NOT_GIVEN,
        actor: str | None = None,
        reason: str | None = None,
    ) -> t.Memory:
        return await self._send(r.update(memory_id, metadata, expires_at, actor, reason))

    async def close_item(self, memory_id: str, *, note: str | None = None) -> t.Memory:
        return await self._send(r.close(memory_id, note))

    async def import_source(
        self,
        user_id: str,
        *,
        source_id: str,
        kind: str,
        version: str,
        messages: Messages | None = None,
        document: str | None = None,
        observed_at: datetime | str | None = None,
    ) -> t.ImportResult:
        return await self._send(
            r.import_source(
                user_id,
                source_id,
                kind,
                version,
                messages=messages,
                document=document,
                observed_at=observed_at,
            )
        )

    async def imports(
        self,
        user_id: str,
        *,
        kind: str | None = None,
        source_id: str | None = None,
        limit: int = 100,
    ) -> list[t.ImportRecord]:
        return await self._send(r.imports(user_id, kind, source_id, limit))

    async def revert_imports(
        self,
        user_id: str,
        *,
        reason: str,
        source_id: str | None = None,
        kind: str | None = None,
        dry_run: bool = True,
    ) -> t.RevertReport:
        return await self._send(r.revert_imports(user_id, reason, source_id, kind, dry_run))

    async def users(
        self, *, contains: str | None = None, limit: int = 100, cursor: str | None = None
    ) -> t.UserList:
        return await self._send(r.users(contains, limit, cursor))

    async def turns(
        self, user_id: str, *, limit: int = 200, cursor: str | None = None
    ) -> t.Conversation:
        return await self._send(r.turns(user_id, limit, cursor))

    async def prefetch(self, user_id: str, *, project: str | None = None) -> t.Prefetch:
        return await self._send(r.prefetch(user_id, project))

    async def forget(self, user_id: str, *, reason: str) -> t.ForgetReceipt:
        return await self._send(r.forget(user_id, reason))

    async def forget_memory(
        self, memory_id: str, *, reason: str, versions: str = "all", sources: bool = True
    ) -> t.MemoryForgetReceipt:
        return await self._send(r.forget_memory(memory_id, reason, versions, sources))

    async def forget_session(
        self, session_id: str, *, reason: str, agent_id: str | None = None
    ) -> t.SessionForgetReceipt:
        return await self._send(r.forget_session(session_id, reason, agent_id))

    async def export(self, user_id: str, *, reason: str) -> AsyncIterator[dict[str, Any]]:
        async with self._http.stream(
            "GET",
            self.base_url + r.export_path(user_id),
            params={"reason": reason},
            headers=self._headers(),
        ) as response:
            if response.is_error:
                await response.aread()
                raise error_for(response)
            async for line in response.aiter_lines():
                if line:
                    yield json.loads(line)

    async def revert(
        self,
        user_id: str,
        *,
        reason: str,
        source_message_ids: Sequence[str] | None = None,
        session_id: str | None = None,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
        trust: Sequence[str] | None = None,
        dry_run: bool = False,
        document_ids: Sequence[str] | None = None,
    ) -> t.RevertReport:
        """Undo what some sources taught memory_layer about a user (a poisoned document,
        a session): their memories stop being believed, the versions they replaced come
        back, and their turns stop being returned. dry_run reports without changing."""
        return await self._send(
            r.revert(
                user_id,
                reason,
                source_message_ids=source_message_ids,
                session_id=session_id,
                since=since,
                until=until,
                trust=trust,
                dry_run=dry_run,
                document_ids=document_ids,
            )
        )

    # --- Documents and connectors ----------------------------------------------------

    async def add_document(
        self,
        text: str | None = None,
        *,
        path: str | os.PathLike[str] | None = None,
        data: bytes | None = None,
        filename: str | None = None,
        content_type: str | None = None,
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        title: str | None = None,
        external_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        trust: str | None = None,
        expires_at: datetime | str | None = None,
        connector_id: str | None = None,
        extract_facts: bool = True,
        actor: str | None = None,
    ) -> t.IngestResult:
        """Give memory_layer a document to read: its text, a file's path, or a file's
        bytes (data, with filename). It is versioned by content, cut into searchable
        chunks and, unless extract_facts is False, facts are learned from it (held
        unconfirmed: documents are external). external_id makes a re-send of the same
        source a new version; connector_id names the connector pushing it."""
        if text is not None and (path is not None or data is not None):
            raise ValueError("give the document's text, or a file, not both")
        file = _file(path, data, filename, content_type) if text is None else None
        return await self._send(
            r.add_document(
                r.scope(user_id, agent_id, session_id),
                text=text,
                file=file,
                title=title,
                external_id=external_id,
                metadata=metadata,
                trust=trust,
                expires_at=expires_at,
                connector_id=connector_id,
                extract_facts=extract_facts,
                actor=actor,
            )
        )

    async def documents(
        self,
        user_id: str,
        *,
        limit: int = 100,
        include_forgotten: bool = False,
        cursor: str | None = None,
    ) -> t.Page[t.DocumentSummary]:
        """A user's documents, newest change first. A list with next_cursor."""
        return await self._send(r.documents(user_id, limit, include_forgotten, cursor))

    async def document(self, document_id: str) -> t.DocumentDetail:
        """A document's versions, chunk offsets (never text) and audit entries."""
        return await self._send(r.document(document_id))

    async def job(self, job_id: str) -> t.Job:
        return await self._send(r.job(job_id))

    async def delete_document(
        self, document_id: str, *, reason: str, dry_run: bool = False
    ) -> t.DeleteReceipt:
        """Delete a document: facts it alone taught are reverted (what they replaced
        comes back); facts with other sources stay. Returns a receipt."""
        return await self._send(r.delete_document(document_id, reason, dry_run))

    async def create_connector(
        self,
        type: str,
        name: str,
        *,
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
    ) -> t.Connector:
        """Record a connector that will push documents with its connector_id. Its
        credentials stay with it: the server keeps none."""
        return await self._send(
            r.create_connector(r.scope(user_id, agent_id, session_id), type, name)
        )

    async def connectors(
        self, user_id: str, *, include_disconnected: bool = False, limit: int = 100
    ) -> list[t.Connector]:
        return await self._send(r.connectors(user_id, include_disconnected, limit))

    async def connector(self, connector_id: str) -> t.Connector:
        return await self._send(r.connector(connector_id))

    async def pause_connector(self, connector_id: str) -> t.Connector:
        """Refuse the connector's documents until it is resumed."""
        return await self._send(r.connector(connector_id, "pause"))

    async def disconnect_connector(
        self, connector_id: str, *, reason: str, forget: bool = False, dry_run: bool = False
    ) -> t.ConnectorReceipt:
        """Stop a connector; with forget, also undo and erase everything it taught.
        Returns one receipt. Revoke the connector's own credentials where it runs."""
        return await self._send(r.disconnect_connector(connector_id, reason, forget, dry_run))

    async def resume_connector(self, connector_id: str) -> t.Connector:
        return await self._send(r.connector(connector_id, "resume"))

    async def report_sync_run(
        self,
        connector_id: str,
        *,
        started_at: datetime | str,
        finished_at: datetime | str,
        added: int = 0,
        updated: int = 0,
        deleted: int = 0,
        skipped: int = 0,
        failed: int = 0,
    ) -> t.Connector:
        """Record what a run did, as counts (an audit entry and the connector's last
        sync)."""
        return await self._send(
            r.report_sync_run(
                connector_id,
                started_at=started_at,
                finished_at=finished_at,
                added=added,
                updated=updated,
                deleted=deleted,
                skipped=skipped,
                failed=failed,
            )
        )

    async def profile(self, user_id: str) -> t.Profile:
        """The user's profile card: lines citing the memories they rest on."""
        return await self._send(r.profile(user_id))

    async def refresh_profile(self, user_id: str) -> t.Profile:
        """Rewrite the profile from current memories (one LLM call on the server)."""
        return await self._send(r.refresh_profile(user_id))

    async def reflect(self, user_id: str) -> t.ReflectionResult:
        """Derive observations that follow from several memories together."""
        return await self._send(r.reflect(user_id))

    async def record_event(
        self,
        action: str,
        *,
        actor: str,
        user_id: str | None = None,
        memory_id: str | None = None,
        reason: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> t.AuditEntry:
        return await self._send(r.record_event(action, actor, user_id, memory_id, reason, payload))

    async def audit_entries(
        self,
        user_id: str,
        *,
        action: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> t.Page[t.AuditEntry]:
        return await self._send(r.audit_entries(user_id, action, limit, cursor))

    async def verify_audit(
        self,
        receipt: t.ForgetReceipt | None = None,
        *,
        anchor_seq: int | None = None,
        anchor_hash: str | None = None,
    ) -> t.ChainReport:
        return await self._send(r.verify_audit(receipt, anchor_seq, anchor_hash))

    async def health(self) -> t.Health:
        return await self._send(r.health())


def _file(
    path: str | os.PathLike[str] | None,
    data: bytes | None,
    filename: str | None,
    content_type: str | None,
) -> tuple[str, bytes, str | None]:
    """A multipart file: from a path, or from bytes with a filename."""
    if (path is None) == (data is None):
        raise ValueError("give the document's text, a path, or data (bytes with a filename)")
    if path is not None:
        with open(path, "rb") as handle:
            data = handle.read()
        filename = filename or os.path.basename(os.fspath(path))
    if not filename:
        raise ValueError("data needs a filename, so the server can tell its type")
    assert data is not None
    return filename, data, content_type
