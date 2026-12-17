"""Limits applied to every request before any route runs (middleware.py): body size,
response headers, and the rate limit on requests with a bad API key."""

import resource

import pytest
from fastapi.testclient import TestClient

from memory_layer.config import get_settings
from memory_layer.db import get_session
from memory_layer.main import create_app
from memory_layer.middleware import MAX_REQUEST_BYTES_DEFAULT


def _peak_rss_mb() -> float:
    # ru_maxrss is bytes on macOS, kilobytes on Linux.
    import sys

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


def test_an_oversized_body_is_refused_before_it_is_read(monkeypatch):
    # SEC-001: without a limit, a body of any size was read into memory before the key
    # was checked (a 200 MB body with no key grew the process by ~380 MB).
    monkeypatch.setenv("MEMORY_LAYER_AUTH_REQUIRED", "true")
    get_settings.cache_clear()
    client = TestClient(create_app())
    body = b'{"user_id":"x","messages":[{"role":"user","content":"' + b"a" * 64_000_000 + b'"}]}'
    before = _peak_rss_mb()

    response = client.post("/memories/add", content=body)

    assert response.status_code == 413
    assert "MEMORY_LAYER_MAX_REQUEST_BYTES" in response.json()["detail"]
    # TestClient holds the 64 MB request itself; the server must not add copies of it.
    assert _peak_rss_mb() - before < 200


def test_a_streamed_body_without_length_is_cut_off(monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_MAX_REQUEST_BYTES", "2048")
    get_settings.cache_clear()
    client = TestClient(create_app())

    def chunks():
        for _ in range(10):
            yield b"x" * 500

    response = client.post("/memories/search", content=chunks())

    assert response.status_code == 413


def test_a_body_under_the_limit_reaches_the_route(monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_MAX_REQUEST_BYTES", "2048")
    # No database: this is about the middleware, so the route mustn't need one (a
    # database left on the default port made it pass locally and fail in CI).
    monkeypatch.setenv("MEMORY_LAYER_DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    get_settings.cache_clear()
    app = create_app()
    app.dependency_overrides[get_session] = lambda: None
    client = TestClient(app)

    response = client.post("/memories/search", json={"query": "x"})  # no scope: 422

    assert response.status_code == 422


def test_default_limit_fits_the_largest_valid_add():
    from memory_layer.routes.memories import MAX_MESSAGE_CHARS, MAX_MESSAGES_PER_ADD

    # ASCII text at every cap, plus JSON framing per message.
    assert MAX_REQUEST_BYTES_DEFAULT > MAX_MESSAGES_PER_ADD * (MAX_MESSAGE_CHARS + 200)


def test_responses_carry_security_headers():
    # SEC-005: API responses hold memory text; no sniffing, no caching by proxies.
    response = TestClient(create_app()).get("/health")

    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"


def test_console_keeps_its_own_content_security_policy():
    response = TestClient(create_app()).get("/console")

    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("header", [None, "Bearer mr_000000000000_wrong", "Basic abc"])
def test_requests_with_a_bad_key_are_rate_limited_per_address(monkeypatch, header):
    # SEC-003: only accepted keys were counted, so bad keys could be sent without limit.
    monkeypatch.setenv("MEMORY_LAYER_AUTH_REQUIRED", "true")
    monkeypatch.setenv("MEMORY_LAYER_AUTH_FAILURES_PER_MINUTE", "3")
    get_settings.cache_clear()
    app = create_app()

    from contextlib import nullcontext

    from memory_layer.db import get_sessions

    class NoKeys:
        """A session whose key table is empty."""

        class keys:
            @staticmethod
            def find_active(key_id):
                return None

    app.dependency_overrides[get_sessions] = lambda: lambda: nullcontext(NoKeys())
    client = TestClient(app)
    headers = {"Authorization": header} if header else {}

    codes = [client.get("/scopes", headers=headers).status_code for _ in range(5)]

    assert codes == [401, 401, 401, 429, 429]
