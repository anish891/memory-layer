"""Offline tests for documents and connectors: what the client sends and how it reads
the answers. tests/db/test_sdk_end_to_end.py in the main repo covers the real API."""

import json

import httpx
import pytest

from memory_layer_client import AsyncMemoryLayer, ConflictError, MemoryLayer, types

INGEST = {
    "document_id": "d1",
    "version_id": "v1",
    "version": 1,
    "status": "added",
    "chunks": 3,
    "chunks_quarantined": 1,
    "facts": None,
    "chunks_pending": 2,
}
CONNECTOR = {
    "id": "c1",
    "type": "gdrive",
    "name": "Support drive",
    "user_id": "acme:asha",
    "status": "active",
    "created_by": "acme",
    "created_at": "2026-12-10T09:00:00Z",
    "updated_at": "2026-12-10T09:00:00Z",
    "disconnected_at": None,
    "last_sync_at": None,
    "last_sync": None,
    "documents": {"active": 4},
}


class Recorder:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses.pop(0)

    def body(self, index=-1):
        return json.loads(self.requests[index].content)


def make(*responses):
    recorder = Recorder(*responses)
    http = httpx.Client(transport=httpx.MockTransport(recorder))
    return MemoryLayer(http_client=http, base_url="https://mem.test"), recorder


def test_text_is_sent_as_json_with_only_the_fields_given():
    client, rec = make(httpx.Response(200, json=INGEST))

    result = client.add_document(
        "Refunds take 14 days.", user_id="asha", title="Policy", external_id="kb:refunds"
    )

    assert str(rec.requests[0].url) == "https://mem.test/documents"
    assert rec.body() == {
        "user_id": "asha",
        "title": "Policy",
        "external_id": "kb:refunds",
        "extract_facts": True,
        "text": "Refunds take 14 days.",
    }
    assert isinstance(result, types.IngestResult)
    assert (result.chunks_quarantined, result.chunks_pending) == (1, 2)


def test_a_file_is_uploaded_as_multipart(tmp_path):
    path = tmp_path / "policy.md"
    path.write_text("# Refunds\nRefunds take 14 days.")
    client, rec = make(httpx.Response(200, json=INGEST))

    client.add_document(
        path=path,
        user_id="acme:asha",
        connector_id="c1",
        metadata={"team": "support"},
        extract_facts=False,
    )

    request = rec.requests[0]
    assert request.headers["content-type"].startswith("multipart/form-data")
    body = request.content.decode()
    assert 'name="file"; filename="policy.md"' in body
    assert "Refunds take 14 days." in body
    assert 'name="connector_id"\r\n\r\nc1' in body
    assert 'name="extract_facts"\r\n\r\nfalse' in body
    assert 'name="metadata"\r\n\r\n{"team": "support"}' in body


def test_bytes_need_a_filename_and_text_or_file_not_both():
    client, _ = make()

    with pytest.raises(ValueError, match="filename"):
        client.add_document(data=b"%PDF", user_id="asha")
    with pytest.raises(ValueError):
        client.add_document("text", data=b"x", filename="a.txt", user_id="asha")
    with pytest.raises(ValueError):
        client.add_document(user_id="asha")


def test_listing_reading_and_deleting_documents():
    summary = {
        "id": "d1",
        "source_type": "text",
        "trust": "external",
        "status": "active",
        "created_at": "2026-12-10T09:00:00Z",
        "updated_at": "2026-12-10T09:00:00Z",
        "chunks": 3,
        "facts_learned": 2,
    }
    detail = {
        "id": "d1",
        "source_type": "text",
        "trust": "external",
        "status": "active",
        "versions": [
            {
                "id": "v1",
                "version": 1,
                "status": "current",
                "extractor": "text",
                "created_at": "2026-12-10T09:00:00Z",
            }
        ],
        "chunks": [
            {
                "id": "k1",
                "version_id": "v1",
                "ordinal": 0,
                "char_start": 0,
                "char_end": 21,
                "status": "active",
            }
        ],
        "audit": [],
    }
    receipt = {
        "document_id": "d1",
        "revert_id": "r1",
        "dry_run": True,
        "chunks_removed": 3,
        "memories_reverted": ["m1"],
        "memories_restored": [],
        "memories_kept": ["m2"],
        "audit_seq": None,
        "chain_head": None,
    }
    client, rec = make(
        httpx.Response(200, json=[summary]),
        httpx.Response(200, json=detail),
        httpx.Response(200, json=receipt),
    )

    [listed] = client.documents("asha", limit=5)
    shown = client.document("d1")
    deleted = client.delete_document("d1", reason="ticket 3", dry_run=True)

    assert listed.facts_learned == 2
    assert shown.chunks[0].char_end == 21
    assert deleted.memories_kept == ["m2"]
    assert rec.requests[0].url.params["limit"] == "5"
    assert rec.requests[2].method == "DELETE"
    assert rec.body(2) == {"reason": "ticket 3", "dry_run": True}


def test_connectors_and_sync_runs():
    client, rec = make(
        httpx.Response(201, json=CONNECTOR),
        httpx.Response(200, json={**CONNECTOR, "status": "paused"}),
        httpx.Response(200, json={**CONNECTOR, "last_sync": {"added": 2}}),
        httpx.Response(409, json={"detail": "the connector is disconnected"}),
    )

    made = client.create_connector("gdrive", "Support drive", user_id="acme:asha")
    paused = client.pause_connector("c1")
    synced = client.report_sync_run(
        "c1", started_at="2026-12-10T09:00:00Z", finished_at="2026-12-10T09:01:00Z", added=2
    )

    assert made.documents == {"active": 4}
    assert paused.status == "paused"
    assert synced.last_sync == {"added": 2}
    assert rec.body(0) == {"user_id": "acme:asha", "type": "gdrive", "name": "Support drive"}
    assert str(rec.requests[1].url) == "https://mem.test/connectors/c1/pause"
    assert rec.body(2)["added"] == 2 and rec.body(2)["skipped"] == 0
    with pytest.raises(ConflictError):
        client.resume_connector("c1")


def test_disconnect_with_forget_returns_one_receipt():
    receipt = {
        "receipt_id": "r1",
        "connector_id": "c1",
        "forget": True,
        "dry_run": False,
        "reason": "ticket 11",
        "documents_forgotten": 2,
        "chunks_forgotten": 5,
        "memories_reverted": ["m1", "m2"],
        "memories_forgotten": ["m1", "m2"],
        "memories_restored": ["m0"],
        "memories_kept": ["m3"],
        "disconnected_at": "2026-12-10T10:00:00Z",
        "audit_seq": 42,
        "chain_head": "cd" * 32,
    }
    client, rec = make(httpx.Response(200, json=receipt))

    result = client.disconnect_connector("c1", reason="ticket 11", forget=True)

    assert str(rec.requests[0].url) == "https://mem.test/connectors/c1/disconnect"
    assert rec.body() == {"reason": "ticket 11", "forget": True, "dry_run": False}
    assert isinstance(result, types.ConnectorReceipt)
    assert result.memories_restored == ["m0"] and result.audit_seq == 42


def test_search_sends_chunks_k_only_when_asked_and_reads_chunks():
    plain = {"hits": [], "turns": [], "include_history": False, "ranked": True}
    with_chunks = {
        **plain,
        "chunks": [
            {
                "rank": 1,
                "chunk": {
                    "id": "k1",
                    "document_id": "d1",
                    "version_id": "v1",
                    "version": 1,
                    "title": "Policy",
                    "heading": "Refunds",
                    "text": "Refunds take 14 days.",
                    "char_start": 0,
                    "char_end": 21,
                    "trust": "external",
                    "status": "active",
                    "valid_from": "2026-12-10T09:00:00Z",
                },
                "breakdown": {
                    "cosine": 0.9,
                    "recency": 1,
                    "confidence": 1,
                    "graph": 0,
                    "score": 0.8,
                },
            }
        ],
    }
    client, rec = make(httpx.Response(200, json=plain), httpx.Response(200, json=with_chunks))

    first = client.search("refunds", user_id="asha")
    second = client.search("refunds", user_id="asha", chunks_k=3, include_sources=["chunks"])

    assert "chunks_k" not in rec.body(0) and "include_sources" not in rec.body(0)
    assert rec.body(1)["chunks_k"] == 3 and rec.body(1)["include_sources"] == ["chunks"]
    assert first.chunks is None
    assert second.chunks and second.chunks[0].chunk.heading == "Refunds"


def test_revert_by_document():
    report = {
        "revert_id": "r1",
        "user_id": "asha",
        "dry_run": False,
        "sources_matched": 2,
        "reverted": ["m1"],
        "restored": ["m0"],
        "kept": [],
        "turns_hidden": 0,
        "reason": "poisoned",
        "audit_seq": 9,
        "chain_head": "ab" * 32,
    }
    client, rec = make(httpx.Response(200, json=report))

    result = client.revert("asha", reason="poisoned", document_ids=["d1"])

    assert rec.body()["document_ids"] == ["d1"]
    assert result.chain_head == "ab" * 32


@pytest.mark.anyio
async def test_the_async_client_uploads_too(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("Asha prefers email.")
    recorder = Recorder(httpx.Response(200, json=INGEST))
    http = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    client = AsyncMemoryLayer(http_client=http, base_url="https://mem.test")

    result = await client.add_document(path=path, user_id="asha")

    assert result.document_id == "d1"
    assert 'filename="notes.txt"' in recorder.requests[0].content.decode()


@pytest.fixture
def anyio_backend():
    return "asyncio"
