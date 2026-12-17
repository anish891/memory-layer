"""Offline tests: what the client sends, and how it reads answers and errors.
The server-side end-to-end test lives in the main repo (tests/db/test_sdk_end_to_end.py)."""

import json

import httpx
import pytest

from memory_layer_client import (
    APIConnectionError,
    AsyncMemoryLayer,
    AuthenticationError,
    ConflictError,
    MemoryLayer,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    UpstreamError,
    types,
)

MEMORY = {
    "id": "6f1c3a52-6a0e-4c43-9a8e-1f2d3c4b5a69",
    "user_id": "asha",
    "text": "User lives in Pune.",
    "confidence": 0.9,
    "status": "active",
    "created_at": "2026-11-29T10:00:00Z",
    "a_field_from_a_newer_server": 1,
}
SEARCH = {
    "hits": [
        {
            "rank": 1,
            "memory": MEMORY,
            "breakdown": {
                "cosine": 0.8,
                "recency": 1,
                "confidence": 0.9,
                "graph": 0,
                "score": 0.77,
            },
        }
    ],
    "turns": [],
    "weights": {"cosine": 0.6, "recency": 0.2, "confidence": 0.1, "graph": 0.1},
    "include_history": False,
    "ranked": True,
}


class Recorder:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def body(self, index=-1):
        return json.loads(self.requests[index].content)


def make(*responses, **kwargs):
    recorder = Recorder(*responses)
    http = httpx.Client(transport=httpx.MockTransport(recorder))
    kwargs.setdefault("base_url", "https://mem.test/")
    return MemoryLayer(http_client=http, **kwargs), recorder


def test_add_a_string_is_one_user_turn_and_sends_the_key():
    client, rec = make(
        httpx.Response(200, json={"changes": [], "facts_extracted": 0, "facts_dropped": 0}),
        api_key="mr_abc_def",
    )
    result = client.add("I moved to Pune.", user_id="asha")

    request = rec.requests[0]
    assert str(request.url) == "https://mem.test/memories/add"
    assert request.headers["authorization"] == "Bearer mr_abc_def"
    assert request.headers["user-agent"].startswith("memory-layer-client-python/")
    assert rec.body() == {
        "user_id": "asha",
        "messages": [{"role": "user", "content": "I moved to Pune."}],
    }
    assert isinstance(result, types.AddResult)


def test_an_idempotency_key_is_sent_only_when_given():
    empty = {"changes": [], "facts_extracted": 0, "facts_dropped": 0}
    client, rec = make(httpx.Response(200, json=empty), httpx.Response(200, json=empty))

    client.add("I moved to Pune.", user_id="asha", idempotency_key="add-1")
    client.add("I moved to Pune.", user_id="asha")

    assert rec.requests[0].headers["idempotency-key"] == "add-1"
    assert "idempotency-key" not in rec.requests[1].headers
    assert rec.requests[0].headers["user-agent"].startswith("memory-layer-client-python/")


def test_no_key_sends_no_authorization_header(monkeypatch):
    monkeypatch.delenv("MEMORY_LAYER_API_KEY", raising=False)
    client, rec = make(httpx.Response(200, json={"status": "ok", "version": "0.4.0"}))
    client.health()
    assert "authorization" not in rec.requests[0].headers


def test_key_and_url_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_API_KEY", "mr_env_key")
    monkeypatch.setenv("MEMORY_LAYER_API_URL", "https://from-env:9000")
    recorder = Recorder(httpx.Response(200, json={"status": "ok", "version": "0.4.0"}))
    client = MemoryLayer(http_client=httpx.Client(transport=httpx.MockTransport(recorder)))
    client.health()
    assert str(recorder.requests[0].url) == "https://from-env:9000/health"
    assert recorder.requests[0].headers["authorization"] == "Bearer mr_env_key"


def test_search_parses_hits_and_tolerates_unknown_fields():
    client, rec = make(httpx.Response(200, json=SEARCH))
    result = client.search("where does she live", user_id="asha", k=3, kinds=["fact"])

    assert rec.body() == {
        "user_id": "asha",
        "query": "where does she live",
        "k": 3,
        "include_history": False,
        "kinds": ["fact"],
        "open_items_only": False,
        "include_unconfirmed": True,
        "turns_k": 0,
        "order_by": "created_at",
    }
    assert result.memories[0].text == "User lives in Pune."
    assert result.hits[0].breakdown.score == pytest.approx(0.77)


def test_list_memories_sends_no_query():
    client, rec = make(httpx.Response(200, json={**SEARCH, "ranked": False}))
    client.list_memories(user_id="asha", order_by="due_at", open_items_only=True)
    body = rec.body()
    assert "query" not in body
    assert body["order_by"] == "due_at"
    assert body["open_items_only"] is True


def test_batch_search_names_each_query():
    client, rec = make(httpx.Response(200, json={"results": {"open": SEARCH, "recent": SEARCH}}))
    results = client.batch_search(
        {"open": {"user_id": "asha", "open_items_only": True}, "recent": {"user_id": "asha"}}
    )
    assert rec.body() == {
        "queries": [
            {"user_id": "asha", "open_items_only": True, "name": "open"},
            {"user_id": "asha", "name": "recent"},
        ]
    }
    assert set(results) == {"open", "recent"}
    assert results["open"].memories[0].id == MEMORY["id"]


def test_update_without_expiry_leaves_it_alone_and_none_clears_it():
    client, rec = make(httpx.Response(200, json=MEMORY), httpx.Response(200, json=MEMORY))
    client.update("m1", metadata={"tier": "gold"})
    assert rec.body(0) == {"metadata": {"tier": "gold"}}
    client.update("m1", expires_at=None)
    assert rec.body(1) == {"expires_at": None}
    assert rec.requests[1].method == "PATCH"


def test_path_segments_are_escaped():
    receipt = {
        "receipt_id": "r1",
        "user_id": "supportbot:a/b",
        "memories_forgotten": 2,
        "turns_forgotten": 3,
        "graph_purged": False,
        "reason": "ticket 12",
        "forgotten_at": "2026-11-29T10:00:00Z",
        "audit_seq": 41,
        "chain_head": "a" * 64,
    }
    client, rec = make(httpx.Response(200, json=receipt))
    result = client.forget("supportbot:a/b", reason="ticket 12")
    assert rec.requests[0].url.raw_path == b"/scopes/supportbot%3Aa%2Fb/forget"
    assert result.audit_seq == 41


def test_turns_reads_the_conversation_with_its_memories():
    conversation = {
        "user_id": "acme:42",
        "turns": [
            {
                "id": "0b5e7c1a-2d4f-4e6a-8b9c-1d2e3f4a5b6c",
                "user_id": "acme:42",
                "message_id": "m1",
                "role": "user",
                "content": "My card is [payment card ending 1111].",
                "said_at": None,
                "created_at": "2026-12-08T10:00:00Z",
                "source": "user",
                "sensitivity": ["payment_card"],
                "memories": [{"id": MEMORY["id"], "status": "active", "kind": "fact", "text": "x"}],
            }
        ],
        "truncated": True,
        "withheld": 2,
    }
    client, rec = make(httpx.Response(200, json=conversation))
    result = client.turns("acme:42", limit=50)

    request = rec.requests[0]
    assert request.method == "GET"
    assert request.url.raw_path == b"/scopes/acme%3A42/turns?limit=50"
    assert result.turns[0].sensitivity == ["payment_card"]
    assert result.turns[0].memories[0].kind == "fact"
    assert result.truncated is True
    assert result.withheld == 2


def test_verify_audit_with_a_receipt_sends_its_anchor():
    receipt = types.ForgetReceipt(
        receipt_id="r1",
        user_id="asha",
        memories_forgotten=1,
        graph_purged=False,
        reason="asked",
        forgotten_at="2026-11-29T10:00:00Z",
        audit_seq=7,
        chain_head="b" * 64,
    )
    report = {
        "ok": True,
        "entries_checked": 7,
        "head_hash": "b" * 64,
        "anchor": {"seq": 7, "found": True, "matches": True},
    }
    client, rec = make(httpx.Response(200, json=report))
    result = client.verify_audit(receipt)
    assert dict(rec.requests[0].url.params) == {"anchor_seq": "7", "anchor_hash": "b" * 64}
    assert result.anchor.matches

    with pytest.raises(ValueError):
        client.verify_audit(anchor_seq=3)


@pytest.mark.parametrize(
    ("status", "error"),
    [(401, AuthenticationError), (404, NotFoundError), (409, ConflictError), (502, UpstreamError)],
)
def test_errors_carry_status_and_detail(status, error):
    client, _ = make(httpx.Response(status, json={"detail": "nope"}))
    with pytest.raises(error) as caught:
        client.explain("m1")
    assert caught.value.status_code == status
    assert caught.value.detail == "nope"


def test_connection_failures_are_retried_then_raised(monkeypatch):
    monkeypatch.setattr("memory_layer_client._client.time.sleep", lambda _: None)
    refused = httpx.ConnectError("refused")
    client, rec = make(refused, httpx.Response(200, json={"status": "ok", "version": "x"}))
    assert client.health().status == "ok"
    assert len(rec.requests) == 2

    client, rec = make(refused, refused, refused, max_retries=2)
    with pytest.raises(APIConnectionError):
        client.health()
    assert len(rec.requests) == 3


def test_a_read_timeout_is_not_retried():
    # The server may have stored the conversation already; sending it again would
    # store its turns twice.
    client, rec = make(httpx.ReadTimeout("slow"), httpx.Response(200, json={}))
    with pytest.raises(APIConnectionError):
        client.add("hello", user_id="asha")
    assert len(rec.requests) == 1


@pytest.mark.anyio
async def test_async_client_sends_the_same_request():
    recorder = Recorder(httpx.Response(200, json=SEARCH))
    http = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    async with AsyncMemoryLayer("mr_k", base_url="https://mem.test", http_client=http) as client:
        result = await client.search("pune", user_id="asha")
    assert recorder.requests[0].headers["authorization"] == "Bearer mr_k"
    assert json.loads(recorder.requests[0].content)["query"] == "pune"
    assert result.memories[0].status == "active"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize("user_id", [".", ".."])
def test_dot_ids_are_refused_before_sending(user_id):
    client, rec = make(httpx.Response(200, json={}))
    with pytest.raises(ValueError, match="can't be used as an id"):
        client.forget(user_id, reason="x")
    assert rec.requests == []


def test_where_is_sent_for_search_and_listing():
    where = {"priority": {"gte": 2}, "or": [{"status": "open"}, {"due_at": {"lt": "2027-01-01"}}]}
    client, rec = make(httpx.Response(200, json=SEARCH), httpx.Response(200, json=SEARCH))

    client.search("refunds", user_id="asha", where=where)
    client.list_memories(user_id="asha", where=where)

    assert rec.body(0)["where"] == where
    assert rec.body(1)["where"] == where and "query" not in rec.body(1)


def test_rate_limit_error_says_when_to_retry():
    client, rec = make(
        httpx.Response(429, json={"detail": "rate limit"}, headers={"Retry-After": "12"})
    )
    with pytest.raises(RateLimitError) as caught:
        client.search("x", user_id="asha")
    assert caught.value.retry_after == 12
    assert len(rec.requests) == 1  # not retried: the server said to wait


# --- SEC-008: an API key sent in clear text to another machine is warned about -------


@pytest.mark.parametrize(
    "url",
    ["http://memory.example.com", "http://10.0.0.5:8000"],
)
def test_plain_http_to_another_host_with_a_key_warns(url):
    with pytest.warns(UserWarning, match="https"):
        MemoryLayer(api_key="mr_x_y", base_url=url)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://[::1]:8000",
        "http://api.localhost",
        "https://memory.example.com",
    ],
)
def test_loopback_or_https_does_not_warn(url, recwarn):
    MemoryLayer(api_key="mr_x_y", base_url=url)
    AsyncMemoryLayer(api_key="mr_x_y", base_url=url)

    assert not [w for w in recwarn if "https" in str(w.message)]


PREFETCH = {
    "user_id": "ani",
    "open_commitments": [],
    "open_complaints": [],
    "to_confirm": [],
    "recent_facts": [],
    "took_ms": 1.0,
}


def test_project_is_sent_by_add_search_and_prefetch_and_left_out_without_one():
    added = httpx.Response(200, json={"changes": [], "facts_extracted": 0, "facts_dropped": 0})
    client, rec = make(
        added,
        added,
        httpx.Response(200, json=SEARCH),
        httpx.Response(200, json=PREFETCH),
        httpx.Response(200, json=PREFETCH),
    )
    project = "github.com/team/api"

    client.add("we use Go", user_id="ani", project=project)
    client.add("we use Go", user_id="ani")
    client.search("language", user_id="ani", project=project)
    client.prefetch("ani", project=project)
    client.prefetch("ani")

    assert rec.body(0)["project"] == project
    assert "project" not in rec.body(1)
    assert rec.body(2)["project"] == project
    assert rec.requests[3].url.params["project"] == project
    assert "project" not in rec.requests[4].url.params


EXPORT_LINES = (
    '{"type": "export", "user_id": "acme/asha", "kinds": ["memory"]}\n'
    '{"type": "memory", "row": {"text": "User lives in Pune."}}\n'
    '{"type": "end", "counts": {"memory": 1}}\n'
)


def test_export_streams_the_lines_and_sends_the_reason():
    client, rec = make(httpx.Response(200, text=EXPORT_LINES))

    lines = list(client.export("acme/asha", reason="DSAR 7"))

    assert [line["type"] for line in lines] == ["export", "memory", "end"]
    sent = rec.requests[0]
    assert sent.url.raw_path.startswith(b"/scopes/acme%2Fasha/export?")
    assert sent.url.params["reason"] == "DSAR 7"


def test_an_export_refused_raises_like_any_call():
    client, _ = make(httpx.Response(403, json={"detail": "this needs an admin key"}))
    with pytest.raises(PermissionDeniedError) as caught:
        list(client.export("asha", reason="x"))
    assert caught.value.status_code == 403


@pytest.mark.anyio
async def test_async_export_streams_the_lines():
    recorder = Recorder(httpx.Response(200, text=EXPORT_LINES))
    http = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    async with AsyncMemoryLayer("mr_k", base_url="https://mem.test", http_client=http) as client:
        lines = [line async for line in client.export("acme/asha", reason="DSAR 7")]
    assert lines[-1] == {"type": "end", "counts": {"memory": 1}}
