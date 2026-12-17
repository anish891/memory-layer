"""Google sign-in for a desktop tool: OAuth 2.0 with PKCE and a loopback redirect, asking
only to read Drive (drive.readonly). The refresh token is saved to a file only its owner
can read; nothing else is stored.

Google has no scope for one folder: drive.readonly can read every file the account can.
The connector only reads the folder you name, but the token itself is that powerful,
so keep it where you run the connector and revoke it (`disconnect --revoke`) when done.
The device flow can't be used: Google doesn't offer Drive read access to it.

You create the OAuth client yourself (a "Desktop app" client in your own Google Cloud
project) and download its JSON, so no one else's app ever holds access to your files.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

SCOPE = "https://www.googleapis.com/auth/drive.readonly"
AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
REVOKE_URI = "https://oauth2.googleapis.com/revoke"
CONFIG_DIR = (
    Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "memory-layer-gdrive"
)


class AuthError(RuntimeError):
    pass


def _https(url: str, what: str) -> str:
    """The client secret and refresh token are sent to these URLs: never in clear text,
    whatever an edited client or token file says."""
    if urlparse(url).scheme != "https":
        raise AuthError(f"{what} must be an https URL, not {url!r}")
    return url


@dataclass(frozen=True)
class ClientSecret:
    client_id: str
    client_secret: str
    auth_uri: str = AUTH_URI
    token_uri: str = TOKEN_URI

    @classmethod
    def load(cls, path: Path) -> ClientSecret:
        """The JSON Google Cloud gives for a Desktop app OAuth client."""
        data = json.loads(path.read_text())
        installed = data.get("installed")
        if not installed:
            raise AuthError(f"{path} isn't a Desktop app OAuth client (no 'installed' key)")
        return cls(
            client_id=installed["client_id"],
            client_secret=installed.get("client_secret", ""),
            auth_uri=_https(installed.get("auth_uri", AUTH_URI), "auth_uri"),
            token_uri=_https(installed.get("token_uri", TOKEN_URI), "token_uri"),
        )


@dataclass(frozen=True)
class Token:
    """What's saved: enough to get a fresh access token, never the access token."""

    refresh_token: str
    client_id: str
    client_secret: str
    token_uri: str = TOKEN_URI

    def save(self, path: Path) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Created with owner-only permissions, so it is never readable by others, even
        # for a moment.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(self.__dict__, file)
        os.chmod(path, 0o600)

    @classmethod
    def load(cls, path: Path) -> Token:
        if not path.exists():
            raise AuthError(f"no token at {path}: run `memory-layer-gdrive auth` first")
        token = cls(**json.loads(path.read_text()))
        _https(token.token_uri, "token_uri")
        return token


def pkce_pair() -> tuple[str, str]:
    """(verifier, S256 challenge)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def authorization_url(secret: ClientSecret, redirect_uri: str, state: str, challenge: str) -> str:
    query = {
        "client_id": secret.client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",  # a refresh token, so sync can run later unattended
        "prompt": "consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{secret.auth_uri}?{urlencode(query)}"


def authorize(
    secret: ClientSecret,
    *,
    open_browser: bool = True,
    timeout: float = 300,
    http: httpx.Client | None = None,
) -> Token:
    """Sign in in the browser and return the token. Listens on 127.0.0.1 only, for one
    redirect carrying the expected state."""
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    received: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            params = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            if params.get("state") == state:
                received.update(params)
            ok = "code" in params and params.get("state") == state
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            message = "Signed in. You can close this tab." if ok else "Sign-in failed."
            self.wfile.write(message.encode())

        def log_message(self, format: str, *args: object) -> None:  # keep the code out of the log
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 1
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/"
    url = authorization_url(secret, redirect_uri, state, challenge)
    print(f"Open this link to let memory-layer-gdrive read your Drive:\n\n  {url}\n")
    if open_browser:
        webbrowser.open(url)
    deadline = time.monotonic() + timeout
    try:
        while not received and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if "error" in received:
        raise AuthError(f"Google refused: {received['error']}")
    if "code" not in received:
        raise AuthError("no sign-in arrived before the timeout")
    return exchange(secret, received["code"], verifier, redirect_uri, http=http)


def exchange(
    secret: ClientSecret,
    code: str,
    verifier: str,
    redirect_uri: str,
    *,
    http: httpx.Client | None = None,
) -> Token:
    data = _post(
        secret.token_uri,
        {
            "code": code,
            "client_id": secret.client_id,
            "client_secret": secret.client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        },
        http,
    )
    if "refresh_token" not in data:
        raise AuthError("Google returned no refresh token; remove the app's access and retry")
    if SCOPE not in data.get("scope", SCOPE).split():
        raise AuthError("Drive read access wasn't granted")
    return Token(
        refresh_token=data["refresh_token"],
        client_id=secret.client_id,
        client_secret=secret.client_secret,
        token_uri=secret.token_uri,
    )


class Credentials:
    """Hands out an access token, refreshing it shortly before it expires."""

    def __init__(self, token: Token, http: httpx.Client | None = None) -> None:
        self._token = token
        self._http = http
        self._access: str | None = None
        self._expires = 0.0

    def access_token(self, *, force: bool = False) -> str:
        if force or self._access is None or time.monotonic() > self._expires - 60:
            data = _post(
                self._token.token_uri,
                {
                    "client_id": self._token.client_id,
                    "client_secret": self._token.client_secret,
                    "refresh_token": self._token.refresh_token,
                    "grant_type": "refresh_token",
                },
                self._http,
            )
            self._access = data["access_token"]
            self._expires = time.monotonic() + float(data.get("expires_in", 3600))
        assert self._access is not None
        return self._access


def revoke(token: Token, *, http: httpx.Client | None = None) -> None:
    """Withdraw this app's access at Google: the refresh token stops working. A token
    Google no longer knows (already revoked or expired) counts as done."""
    client = http or httpx.Client(timeout=30)
    try:
        response = client.post(REVOKE_URI, data={"token": token.refresh_token})
    finally:
        if http is None:
            client.close()
    if response.status_code == 200:
        return
    try:
        error = response.json().get("error", response.status_code)
    except ValueError:
        error = response.status_code
    if error != "invalid_token":
        raise AuthError(f"revoking the token failed: {error}")


def _post(url: str, form: dict[str, str], http: httpx.Client | None) -> dict:
    client = http or httpx.Client(timeout=30)
    try:
        response = client.post(url, data=form)
    finally:
        if http is None:
            client.close()
    if response.status_code != 200:
        # Google's error code only: the body can echo the request.
        try:
            error = response.json().get("error", response.status_code)
        except ValueError:
            error = response.status_code
        raise AuthError(f"token request failed: {error}")
    return response.json()
