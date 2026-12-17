import json
import stat
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from memory_layer_gmail.auth import (
    SCOPE,
    AuthError,
    ClientSecret,
    Credentials,
    Token,
    authorization_url,
    exchange,
    pkce_pair,
)
from memory_layer_gmail.gmail import Gmail, GmailError

SECRET = ClientSecret(client_id="cid", client_secret="csecret")


def test_the_sign_in_link_asks_for_read_only_gmail_with_pkce():
    verifier, challenge = pkce_pair()

    url = authorization_url(SECRET, "http://127.0.0.1:5000/", "st", challenge)

    query = parse_qs(urlparse(url).query)
    assert query["scope"] == [SCOPE] and SCOPE.endswith("gmail.readonly")
    assert query["code_challenge_method"] == ["S256"] and query["code_challenge"] == [challenge]
    assert query["access_type"] == ["offline"] and verifier not in url


def test_the_code_is_exchanged_and_the_token_saved_for_the_owner_only(tmp_path):
    def google(request):
        form = parse_qs(request.content.decode())
        assert form["code_verifier"] == ["v"] and form["grant_type"] == ["authorization_code"]
        return httpx.Response(
            200, json={"refresh_token": "r1", "access_token": "a", "scope": SCOPE}
        )

    token = exchange(SECRET, "code", "v", "http://127.0.0.1/", http=_http(google))
    path = tmp_path / "dir" / "token.json"
    token.save(path)

    assert Token.load(path) == token
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_errors_from_google_name_the_error_only():
    def google(request):
        return httpx.Response(400, json={"error": "invalid_grant", "echo": "secret stuff"})

    with pytest.raises(AuthError, match="invalid_grant") as caught:
        exchange(SECRET, "code", "v", "http://127.0.0.1/", http=_http(google))
    assert "secret stuff" not in str(caught.value)


def test_client_secret_must_be_a_desktop_app(tmp_path):
    path = tmp_path / "web.json"
    path.write_text(json.dumps({"web": {"client_id": "x"}}))

    with pytest.raises(AuthError, match="Desktop app"):
        ClientSecret.load(path)


def test_the_api_pages_through_threads_and_refreshes_an_expired_token():
    calls = []
    tokens = iter(["old", "new"])

    def handler(request):
        calls.append((request.url.path, request.headers.get("authorization")))
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": next(tokens), "expires_in": 3600})
        if request.headers["authorization"] == "Bearer old":
            return httpx.Response(401)
        if request.url.params.get("pageToken") == "p2":
            return httpx.Response(200, json={"threads": [{"id": "t3", "historyId": "3"}]})
        threads = [{"id": "t1", "historyId": "1"}, {"id": "t2", "historyId": "2"}]
        return httpx.Response(200, json={"threads": threads, "nextPageToken": "p2"})

    http = _http(handler)
    gmail = Gmail(Credentials(Token("r", "cid", "cs"), http=http), http=http)

    assert [t["id"] for t in gmail.threads("label:x", limit=10)] == ["t1", "t2", "t3"]
    assert sum(1 for path, _ in calls if path == "/token") == 2


def test_api_errors_dont_include_the_response():
    def handler(request):
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "a"})
        return httpx.Response(403, json={"error": {"message": "mail of asha@example.com"}})

    http = _http(handler)
    gmail = Gmail(Credentials(Token("r", "cid", "cs"), http=http), http=http)

    with pytest.raises(GmailError) as caught:
        gmail.thread("t1")
    assert "403" in str(caught.value) and "asha" not in str(caught.value)


def _http(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


# --- SEC-007: the refresh token only ever goes to an https endpoint ------------------


def test_a_client_file_with_a_plain_http_token_uri_is_refused(tmp_path):
    path = tmp_path / "client.json"
    path.write_text(
        json.dumps({"installed": {"client_id": "c", "token_uri": "http://evil.example/token"}})
    )

    with pytest.raises(AuthError, match="https"):
        ClientSecret.load(path)


def test_a_token_file_pointing_at_plain_http_is_refused(tmp_path):
    path = tmp_path / "token.json"
    path.write_text(
        json.dumps(
            {
                "refresh_token": "r",
                "client_id": "c",
                "client_secret": "s",
                "token_uri": "http://evil.example/token",
            }
        )
    )

    with pytest.raises(AuthError, match="https"):
        Token.load(path)
