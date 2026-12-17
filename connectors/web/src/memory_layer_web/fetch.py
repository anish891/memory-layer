"""Fetching pages without letting anyone aim the fetcher at your own network (SSRF).

A page, a redirect or a link can name any address. The guards:

- Only http and https. Anything else (file:, ftp:, gopher:, data:, ...) is refused.
- Every address a host name resolves to must be public: private, loopback,
  link-local, multicast, reserved and unspecified addresses are refused, as are the
  cloud metadata endpoints. IPv4 addresses written as IPv6 (::ffff:127.0.0.1) are
  unwrapped first.
- The check happens where the connection is made (httpcore's network backend), and the
  connection goes to the address that was checked. Checking a name and then letting
  the HTTP library look it up again would leave a gap: the DNS answer can change in
  between (DNS rebinding). TLS still verifies the real host name.
- Redirects are followed one at a time, at most MAX_REDIRECTS, each hop checked again.
- Bodies are read as a stream and cut off at max_bytes; only the content types this
  connector uploads are kept; connect and read time out.
- Proxy settings in the environment are ignored, so they can't route around the guard.
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from memory_layer_web import USER_AGENT

MAX_REDIRECTS = 5
DEFAULT_MAX_BYTES = 10 * 1024 * 1024
TIMEOUT = httpx.Timeout(10.0)
SCHEMES = ("http", "https")

# What the server can read (memory_layer's extractors); anything else isn't uploaded.
CONTENT_TYPES = {
    "text/html",
    "text/plain",
    "text/markdown",
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
# Names cloud providers answer metadata on, whatever they resolve to.
METADATA_HOSTS = {
    "metadata",
    "metadata.google.internal",
    "instance-data",
    "metadata.azure.internal",
}
METADATA_ADDRESSES = {
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("fd00:ec2::254"),
    ipaddress.ip_address("100.100.100.200"),  # Alibaba Cloud
}

Resolver = Callable[[str, int], list[str]]


class Blocked(Exception):
    """A guard refused the request: the scheme, the address, or a redirect."""


class FetchError(Exception):
    """The page couldn't be read: too large, a type this connector doesn't upload, too
    many redirects, or the network failed."""


def system_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def check_address(address: str) -> None:
    """Refuse an address that isn't on the public internet."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop an IPv6 zone
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # is_global alone isn't enough: Python counts multicast (224.0.0.0/4) as global.
    if (
        ip in METADATA_ADDRESSES
        or not ip.is_global
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_private
    ):
        raise Blocked(f"refusing to connect to {ip}: not a public address")


def check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in SCHEMES:
        raise Blocked(f"refusing {parts.scheme or 'a relative'} URL: only http and https")
    if not parts.hostname:
        raise Blocked("refusing a URL without a host")
    if parts.hostname.rstrip(".").lower() in METADATA_HOSTS:
        raise Blocked(f"refusing {parts.hostname}: a cloud metadata host")


class GuardedBackend(httpcore.NetworkBackend):
    """Resolves each host itself, refuses unless every address is public, and connects
    to an address it checked."""

    def __init__(
        self, resolver: Resolver = system_resolver, inner: httpcore.NetworkBackend | None = None
    ) -> None:
        self._resolver = resolver
        self._inner = inner or httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        if host.rstrip(".").lower() in METADATA_HOSTS:
            raise Blocked(f"refusing {host}: a cloud metadata host")
        try:
            addresses = self._resolver(host, port)
        except OSError as exc:
            raise httpcore.ConnectError(f"can't resolve {host}: {exc}") from exc
        if not addresses:
            raise httpcore.ConnectError(f"{host} has no address")
        # All of them: a name with one public and one private address could be
        # answered with the private one on the next lookup.
        for address in addresses:
            check_address(address)
        return self._inner.connect_tcp(
            addresses[0],
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[Any] | None = None
    ) -> httpcore.NetworkStream:
        raise Blocked("refusing a unix socket")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


class _ResponseStream(httpx.SyncByteStream):
    def __init__(self, stream: Iterable[bytes]) -> None:
        self._stream = stream

    def __iter__(self) -> Iterator[bytes]:
        with _httpx_errors():
            yield from self._stream

    def close(self) -> None:
        close = getattr(self._stream, "close", None)
        if close is not None:
            close()


@contextmanager
def _httpx_errors() -> Iterator[None]:
    """httpcore's errors as httpx's, as httpx's own transport reports them."""
    try:
        yield
    except httpcore.TimeoutException as exc:
        raise httpx.TimeoutException(str(exc)) from exc
    except httpcore.ConnectError as exc:
        raise httpx.ConnectError(str(exc)) from exc
    except (httpcore.NetworkError, httpcore.ProtocolError) as exc:
        raise httpx.TransportError(str(exc)) from exc


class GuardedTransport(httpx.BaseTransport):
    """An httpx transport over an httpcore pool using GuardedBackend."""

    def __init__(self, backend: httpcore.NetworkBackend, ssl_context: ssl.SSLContext | None = None):
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl_context or ssl.create_default_context(),
            network_backend=backend,
            max_connections=4,
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, Iterable)
        with _httpx_errors():
            response = self._pool.handle_request(
                httpcore.Request(
                    method=request.method,
                    url=httpcore.URL(
                        scheme=request.url.raw_scheme,
                        host=request.url.raw_host,
                        port=request.url.port,
                        target=request.url.raw_path,
                    ),
                    headers=request.headers.raw,
                    content=request.stream,
                    extensions=request.extensions,
                )
            )
        assert isinstance(response.stream, Iterable)
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_ResponseStream(response.stream),
            extensions=response.extensions,
        )

    def close(self) -> None:
        self._pool.close()


def guarded_client(resolver: Resolver = system_resolver, proxy: str | None = None) -> httpx.Client:
    """An httpx client whose every connection passes the guards. With an explicit proxy
    the proxy chooses where requests go, so the address check applies to it alone."""
    if proxy:
        return httpx.Client(proxy=proxy, timeout=TIMEOUT, trust_env=False)
    return httpx.Client(
        transport=GuardedTransport(GuardedBackend(resolver)), timeout=TIMEOUT, trust_env=False
    )


@dataclass
class Page:
    url: str  # where it was finally read from, after redirects
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    content: bytes = b""

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "").split(";")[0].strip().lower()


class Fetcher:
    def __init__(
        self,
        client: httpx.Client,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        user_agent: str = USER_AGENT,
    ) -> None:
        self._client = client
        self._max_bytes = max_bytes
        self._user_agent = user_agent

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        same_host: bool = True,
        content_types: set[str] | None = None,
    ) -> Page:
        """GET url, following redirects (each checked; with same_host, only within the
        first URL's host). A 200 must be one of content_types (default: what memory_layer
        reads); other statuses come back as they are, with no body kept."""
        allowed = CONTENT_TYPES if content_types is None else content_types
        start_host = urlsplit(url).hostname
        for _ in range(MAX_REDIRECTS + 1):
            check_url(url)
            request_headers = {"User-Agent": self._user_agent, **(headers or {})}
            try:
                with self._client.stream("GET", url, headers=request_headers) as response:
                    status = response.status_code
                    location = response.headers.get("location")
                    if status in (301, 302, 303, 307, 308) and location:
                        next_url = urljoin(url, location)
                        if same_host and urlsplit(next_url).hostname != start_host:
                            raise Blocked(f"refusing a redirect off {start_host}")
                        url = next_url
                        continue
                    page = Page(url=url, status=status, headers=dict(response.headers))
                    if status != 200:
                        return page
                    if page.content_type not in allowed:
                        raise FetchError(f"{url}: {page.content_type or 'no'} content type")
                    page.content = self._read(response, url)
                    return page
            except httpx.HTTPError as exc:
                raise FetchError(f"{url}: {exc}") from exc
        raise FetchError(f"{url}: more than {MAX_REDIRECTS} redirects")

    def _read(self, response: httpx.Response, url: str) -> bytes:
        declared = response.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > self._max_bytes:
            raise FetchError(f"{url}: larger than {self._max_bytes} bytes")
        chunks: list[bytes] = []
        size = 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > self._max_bytes:
                raise FetchError(f"{url}: larger than {self._max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
