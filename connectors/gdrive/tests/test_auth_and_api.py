"""Sign-in, revoking, and the Drive API calls over a mock HTTP transport."""

import ast
import stat
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from memory_layer_gdrive import auth
from memory_layer_gdrive.auth import (
    SCOPE,
    AuthError,
    ClientSecret,
    Token,
    authorization_url,
    exchange,
    pkce_pair,
    revoke,
)
from memory_layer_gdrive.drive import API, Drive, DriveError, NotFound, TooLarge

SECRET = ClientSecret(client_id="cid", client_secret="csecret")
TOKEN = Token(refresh_token="r1", client_id="cid", client_secret="csecret")


def http(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_the_sign_in_link_asks_for_read_only_drive_with_pkce():
    verifier, challenge = pkce_pair()

    url = authorization_url(SECRET, "http://127.0.0.1:5000/", "st", challenge)

    query = parse_qs(urlparse(url).query)
    assert query["scope"] == [SCOPE] and SCOPE.endswith("/drive.readonly")
    assert query["code_challenge_method"] == ["S256"] and verifier not in url


def test_the_code_is_exchanged_and_the_token_saved_for_the_owner_only(tmp_path):
    def google(request):
        form = parse_qs(request.content.decode())
        assert form["code_verifier"] == ["v"]
        return httpx.Response(200, json={"refresh_token": "r1", "scope": SCOPE})

    token = exchange(SECRET, "code", "v", "http://127.0.0.1/", http=http(google))
    path = tmp_path / "dir" / "token.json"
    token.save(path)

    assert Token.load(path) == token
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_grant_without_drive_read_access_is_refused():
    def google(request):
        return httpx.Response(200, json={"refresh_token": "r1", "scope": "openid"})

    with pytest.raises(AuthError, match="Drive read access"):
        exchange(SECRET, "code", "v", "http://127.0.0.1/", http=http(google))


def test_a_token_file_pointing_at_plain_http_is_refused(tmp_path):
    path = tmp_path / "token.json"
    path.write_text(
        '{"refresh_token": "r", "client_id": "c", "client_secret": "s",'
        ' "token_uri": "http://evil.test/token"}'
    )

    with pytest.raises(AuthError, match="https"):
        Token.load(path)


def test_revoke_sends_the_refresh_token_and_accepts_an_already_dead_one():
    sent = []

    def google(request):
        sent.append(parse_qs(request.content.decode())["token"])
        return httpx.Response(200)

    def dead(request):
        return httpx.Response(400, json={"error": "invalid_token"})

    def broken(request):
        return httpx.Response(503, json={"error": "unavailable", "echo": "r1"})

    revoke(TOKEN, http=http(google))
    revoke(TOKEN, http=http(dead))
    with pytest.raises(AuthError, match="unavailable") as caught:
        revoke(TOKEN, http=http(broken))

    assert sent == [["r1"]] and "r1" not in str(caught.value)


def test_the_auth_code_shared_with_gmail_stays_the_same():
    """auth.py is a copy of the Gmail connector's. The security-relevant parts must not
    drift: compare them, with only the names that differ replaced."""
    gmail = Path(__file__).parents[2] / "gmail" / "src" / "memory_layer_gmail" / "auth.py"
    if not gmail.exists():
        pytest.skip("the Gmail connector isn't next to this one")
    names = [
        "_https",
        "ClientSecret",
        "Token",
        "pkce_pair",
        "authorization_url",
        "authorize",
        "exchange",
        "Credentials",
        "_post",
    ]

    def parts(source):
        source = source.replace("memory-layer-gmail", "X").replace("memory-layer-gdrive", "X")
        source = source.replace("read your mail", "read Y").replace("read your Drive", "read Y")
        source = source.replace("Gmail read access", "Y").replace("Drive read access", "Y")
        tree = ast.parse(source)
        return {
            node.name: ast.dump(node)
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names
        }

    assert parts(Path(auth.__file__).read_text()) == parts(gmail.read_text())


# --- The Drive API ---------------------------------------------------------------------------


class FakeCredentials:
    def __init__(self):
        self.tokens = iter(["old", "new", "newer"])
        self.current = next(self.tokens)

    def access_token(self, *, force=False):
        if force:
            self.current = next(self.tokens)
        return self.current


def drive(handler, slept=None):
    sleeps = slept if slept is not None else []
    return Drive(FakeCredentials(), http(handler), sleep=sleeps.append)  # type: ignore[arg-type]


def test_children_page_through_and_name_the_shared_drive():
    seen = []

    def handler(request):
        params = dict(request.url.params)
        seen.append(params)
        if params.get("pageToken") == "p2":
            return httpx.Response(200, json={"files": [{"id": "b"}]})
        return httpx.Response(200, json={"files": [{"id": "a"}], "nextPageToken": "p2"})

    items = list(drive(handler).children("fold'er", "0AShared"))

    assert [i["id"] for i in items] == ["a", "b"]
    assert seen[0]["q"] == "'fold\\'er' in parents and trashed = false"
    assert seen[0]["corpora"] == "drive" and seen[0]["driveId"] == "0AShared"
    assert seen[0]["supportsAllDrives"] == "true"


def test_changes_follow_pages_to_the_new_start_token():
    def handler(request):
        if request.url.params["pageToken"] == "10":
            return httpx.Response(200, json={"changes": [{"fileId": "a"}], "nextPageToken": "11"})
        return httpx.Response(200, json={"changes": [{"fileId": "b"}], "newStartPageToken": "12"})

    changes, token = drive(handler).changes("10")

    assert [c["fileId"] for c in changes] == ["a", "b"] and token == "12"


def test_an_expired_token_is_refreshed_once():
    auths = []

    def handler(request):
        auths.append(request.headers["authorization"])
        if request.headers["authorization"] == "Bearer old":
            return httpx.Response(401)
        return httpx.Response(200, json={"startPageToken": "5"})

    assert drive(handler).start_page_token() == "5"
    assert auths == ["Bearer old", "Bearer new"]


def test_rate_limits_wait_as_asked_then_give_up():
    slept = []
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "7"})
        if len(calls) == 2:
            body = {"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}
            return httpx.Response(403, json=body)
        return httpx.Response(200, json={"startPageToken": "1"})

    assert drive(handler, slept).start_page_token() == "1"
    assert slept == [7.0, 2.0]

    def always(request):
        return httpx.Response(503)

    waits = []
    with pytest.raises(DriveError, match="HTTP 503"):
        drive(always, waits).start_page_token()
    assert waits == [1.0, 2.0, 4.0, 8.0, 16.0]


def test_a_permission_403_is_not_retried_and_404_is_not_found():
    def forbidden(request):
        return httpx.Response(
            403, json={"error": {"errors": [{"reason": "insufficientFilePermissions"}]}}
        )

    def missing(request):
        return httpx.Response(404)

    slept = []
    with pytest.raises(DriveError, match="insufficientFilePermissions"):
        drive(forbidden, slept).file("x")
    with pytest.raises(NotFound):
        drive(missing).file("x")
    assert slept == []


def test_downloads_and_exports_are_capped():
    def handler(request):
        if request.url.path.endswith("/export"):
            assert request.url.params["mimeType"] == "text/plain"
            return httpx.Response(200, content=b"doc text")
        assert request.url.params["alt"] == "media"
        return httpx.Response(200, content=(b"x" * 1000 for _ in range(10)))

    d = drive(handler)

    assert d.export("doc", "text/plain", 100) == b"doc text"
    assert len(d.download("pdf", 20_000)) == 10_000
    with pytest.raises(TooLarge):
        d.download("pdf", 5_000)


def test_every_call_goes_to_the_drive_api():
    hosts = set()

    def handler(request):
        hosts.add(str(request.url).split("?")[0].rsplit("/", 1)[0])
        return httpx.Response(200, json={"startPageToken": "1"})

    drive(handler).start_page_token()

    assert hosts == {f"{API}/changes"}
