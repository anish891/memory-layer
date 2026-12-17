"""A fake web site, a fake memory_layer, and a fake clock."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import httpx

from memory_layer_web.fetch import Fetcher


@dataclass
class Site:
    """url -> (status, headers, body). A callable body gets the request. Records every
    request."""

    pages: dict[str, tuple[int, dict[str, str], Any]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def page(self, url, body="", *, status=200, content_type="text/html", **headers):
        self.pages[url] = (status, {"content-type": content_type, **headers}, body)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url not in self.pages:
            return httpx.Response(404, headers={"content-type": "text/html"}, content=b"gone")
        status, headers, body = self.pages[url]
        if callable(body):
            return body(request)
        content = body.encode() if isinstance(body, str) else body
        return httpx.Response(status, headers=headers, content=content)

    def fetched(self) -> list[str]:
        return [str(r.url) for r in self.requests if not str(r.url).endswith("/robots.txt")]

    def fetcher(self, **kwargs) -> Fetcher:
        return Fetcher(httpx.Client(transport=httpx.MockTransport(self)), **kwargs)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(round(seconds, 3))
        self.now += seconds


class FakeMemory:
    """The parts of memory_layer_client.MemoryLayer the connector uses."""

    def __init__(self, status="active", known: dict[str, str] | None = None) -> None:
        self.status = status
        self.added: list[dict[str, Any]] = []
        self.deleted: list[tuple[str, str]] = []
        self.runs: list[dict[str, Any]] = []
        self.known = dict(known or {})  # external_id -> content, to answer unchanged
        self.ids: dict[str, str] = {}

    def connector(self, connector_id):
        return SimpleNamespace(id=connector_id, status=self.status)

    def create_connector(self, type, name, *, user_id=None):
        return SimpleNamespace(id="c1", type=type, name=name, user_id=user_id)

    def add_document(self, text=None, **kwargs):
        self.added.append(kwargs)
        url = kwargs["external_id"]
        before = self.known.get(url)
        self.known[url] = kwargs["data"]
        document_id = self.ids.setdefault(url, f"d{len(self.ids) + 1}")
        status = (
            "added"
            if before is None
            else "unchanged"
            if before == kwargs["data"]
            else "new_version"
        )
        return SimpleNamespace(document_id=document_id, status=status)

    def delete_document(self, document_id, *, reason, dry_run=False):
        self.deleted.append((document_id, reason))

    def report_sync_run(self, connector_id, **counts):
        self.runs.append(counts)

    def disconnect_connector(self, connector_id, *, reason, forget=False, dry_run=False):
        return SimpleNamespace(
            receipt_id="r1",
            documents_forgotten=2 if forget else 0,
            memories_forgotten=["m1"] if forget else [],
            memories_restored=[],
            audit_seq=7,
            chain_head="ab" * 32,
        )
