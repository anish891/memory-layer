"""One run: crawl, upload what changed, delete what the site says is gone, report.

- Pages are fetched with a conditional GET from what the state file remembers (ETag,
  Last-Modified); a 304 uploads nothing. memory_layer also recognises unchanged content
  itself, so a page the site re-sends without validators costs nothing to store.
- A changed page is uploaded as it was fetched (HTML, PDF, DOCX, Markdown, text): the
  server reads it, versions it by content and, unless facts are off, learns from it.
  Its canonical URL is the document's external_id.
- A page is deleted only when the site says it is gone (404 or 410), whether found so
  during the crawl or when a page the state remembers is checked again. A page simply
  not reached (limits, a broken link elsewhere) is left alone.
- The state file keeps, per URL, the document id, the validators and the URLs the page
  linked to (so pages past an unchanged one are still visited): never content. It is
  written readable by you only.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from urllib.parse import urlsplit

from memory_layer_client import APIStatusError

from memory_layer_web.crawl import Crawled, Crawler, canonical
from memory_layer_web.fetch import Blocked, Fetcher, FetchError

GONE = (404, 410)


class Memory(Protocol):
    """What this connector uses of memory_layer_client.MemoryLayer."""

    def connector(self, connector_id: str) -> Any: ...
    def add_document(self, text: str | None = None, **kwargs: Any) -> Any: ...
    def delete_document(self, document_id: str, *, reason: str, dry_run: bool = False) -> Any: ...
    def report_sync_run(self, connector_id: str, **kwargs: Any) -> Any: ...


class ConnectorNotActive(Exception):
    """The connector is paused or disconnected: nothing is sent."""


@dataclass
class State:
    path: Path
    pages: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> State:
        if not path.exists():
            return cls(path)
        return cls(path, json.loads(path.read_text()).get("pages", {}))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump({"pages": self.pages}, handle, indent=2, sort_keys=True)
        os.replace(tmp, self.path)

    def links(self, url: str) -> list[str]:
        """What the page linked to when it was last read (URLs only)."""
        return list(self.pages.get(url, {}).get("links", []))

    def conditional(self, url: str) -> dict[str, str]:
        known = self.pages.get(url, {})
        headers = {}
        if known.get("etag"):
            headers["If-None-Match"] = known["etag"]
        if known.get("last_modified"):
            headers["If-Modified-Since"] = known["last_modified"]
        return headers


@dataclass
class Summary:
    added: int = 0
    updated: int = 0
    deleted: int = 0
    skipped: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)  # shown to you, never sent

    def line(self) -> str:
        return (
            f"{self.added} added, {self.updated} updated, {self.deleted} deleted, "
            f"{self.skipped} unchanged or skipped, {self.failed} failed"
        )


def sync(
    crawler: Crawler,
    fetcher: Fetcher,
    memory: Memory,
    state: State,
    *,
    connector_id: str,
    user_id: str,
    seeds: list[str],
    extract_facts: bool = True,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> Summary:
    connector = memory.connector(connector_id)
    if getattr(connector, "status", "active") != "active":
        raise ConnectorNotActive(f"the connector is {connector.status}: nothing was sent")
    started = now()
    summary = Summary()
    visited: set[str] = set()
    try:
        for crawled in crawler.crawl(seeds, conditional=state.conditional, known_links=state.links):
            visited.add(crawled.url)
            _handle(crawled, memory, state, summary, connector_id, user_id, extract_facts, now)
        for url in sorted(set(state.pages) - visited):
            _recheck(url, fetcher, memory, state, summary)
    finally:
        state.save()
    memory.report_sync_run(
        connector_id,
        started_at=started,
        finished_at=now(),
        added=summary.added,
        updated=summary.updated,
        deleted=summary.deleted,
        skipped=summary.skipped,
        failed=summary.failed,
    )
    return summary


def _handle(
    crawled: Crawled,
    memory: Memory,
    state: State,
    summary: Summary,
    connector_id: str,
    user_id: str,
    extract_facts: bool,
    now: Callable[[], datetime],
) -> None:
    page = crawled.page
    if page is None:
        summary.failed += 1
        summary.errors.append(crawled.error or crawled.url)
        return
    if page.status in GONE:
        _delete(crawled.url, memory, state, summary, page.status)
        return
    if page.status == 304:
        summary.skipped += 1
        if crawled.url in state.pages:
            state.pages[crawled.url]["seen"] = now().isoformat()
        return
    if not crawled.index:
        summary.skipped += 1
        return
    if page.status != 200:
        summary.failed += 1
        summary.errors.append(f"{crawled.url}: HTTP {page.status}")
        return
    try:
        result = memory.add_document(
            data=page.content,
            filename=_filename(crawled.url, page.content_type),
            content_type=page.content_type,
            user_id=user_id,
            connector_id=connector_id,
            external_id=crawled.url,
            title=crawled.title,
            extract_facts=extract_facts,
        )
    except APIStatusError as exc:
        # The server refused this page (unreadable, too large, a type it doesn't read):
        # count it and go on. Anything else (a paused connector, a bad key, the server
        # down) stops the run.
        if exc.status_code not in (413, 415, 422):
            raise
        summary.failed += 1
        summary.errors.append(f"{crawled.url}: {exc}")
        return
    status = getattr(result, "status", "added")
    if status == "added":
        summary.added += 1
    elif status == "new_version":
        summary.updated += 1
    else:
        summary.skipped += 1
    state.pages[crawled.url] = {
        "document_id": str(result.document_id),
        "etag": page.headers.get("etag", ""),
        "last_modified": page.headers.get("last-modified", ""),
        "seen": now().isoformat(),
        "links": crawled.links,
    }


def _recheck(url: str, fetcher: Fetcher, memory: Memory, state: State, summary: Summary) -> None:
    """A page the state remembers but the crawl didn't reach: gone only if the site
    says so."""
    try:
        page = fetcher.get(url, content_types=set())  # status only: no body kept
    except (Blocked, FetchError):
        return
    if page.status in GONE:
        _delete(url, memory, state, summary, page.status)


def _delete(url: str, memory: Memory, state: State, summary: Summary, status: int) -> None:
    known = state.pages.pop(url, None)
    if not known:
        return
    memory.delete_document(known["document_id"], reason=f"the page is gone (HTTP {status})")
    summary.deleted += 1


_EXTENSIONS = {
    "text/html": ".html",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
}


def _filename(url: str, content_type: str) -> str:
    """A file name the server can read the type from, without the URL's query."""
    name = PurePosixPath(urlsplit(canonical(url)).path).name or "index"
    extension = _EXTENSIONS.get(content_type, "")
    return name if extension and name.endswith(extension) else f"{name}{extension}"
