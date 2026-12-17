"""The guards: which URLs and addresses are refused, that the check happens at connect
time on the address actually used, redirects, sizes and content types."""

import httpcore
import httpx
import pytest
from fakes import Site

from memory_layer_web.fetch import (
    Blocked,
    FetchError,
    GuardedBackend,
    GuardedTransport,
    check_address,
    check_url,
)

PUBLIC = "93.184.216.34"


@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.5",
        "172.16.3.4",
        "192.168.1.1",
        "127.0.0.1",
        "0.0.0.0",
        "::1",
        "::",
        "169.254.169.254",  # cloud metadata
        "fd00:ec2::254",  # AWS metadata over IPv6
        "100.100.100.200",  # Alibaba metadata
        "fe80::1",
        "224.0.0.1",  # multicast: Python's is_global says yes
        "239.255.255.250",
        "ff02::1",
        "240.0.0.1",  # reserved
        "100.64.0.1",  # carrier-grade NAT
        "::ffff:127.0.0.1",  # loopback written as IPv6
        "::ffff:10.0.0.5",
    ],
)
def test_addresses_that_are_not_public_are_refused(address):
    with pytest.raises(Blocked):
        check_address(address)


@pytest.mark.parametrize("address", [PUBLIC, "2606:4700:4700::1111", "8.8.8.8"])
def test_public_addresses_pass(address):
    check_address(address)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "gopher://example.com/",
        "ftp://example.com/x",
        "data:text/html,hi",
        "/relative/path",
        "http:///no-host",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://METADATA.google.internal./",
    ],
)
def test_urls_that_are_refused_before_any_lookup(url):
    with pytest.raises(Blocked):
        check_url(url)


class Recording(httpcore.MockBackend):
    """Serves one canned HTTP/1.1 answer and records where it was asked to connect."""

    def __init__(self, *responses: bytes) -> None:
        super().__init__(list(responses))
        self.connected: list[str] = []

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connected.append(host)
        return super().connect_tcp(host, port, timeout, local_address, socket_options)


OK = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 5\r\n\r\nhello"


def client_over(backend: GuardedBackend) -> httpx.Client:
    return httpx.Client(transport=GuardedTransport(backend), trust_env=False)


def test_the_connection_goes_to_the_address_that_was_checked():
    inner = Recording(OK)
    calls: list[str] = []

    def resolver(host, port):
        calls.append(host)
        return [PUBLIC]

    response = client_over(GuardedBackend(resolver, inner)).get("http://example.com/")

    assert response.text == "hello"
    assert calls == ["example.com"] and inner.connected == [PUBLIC]


def test_an_answer_that_changes_after_the_check_is_never_looked_up_again():
    """DNS rebinding: the first answer is public, any later one private. There is no
    later lookup: the name is resolved once, checked, and that address is used."""
    inner = Recording(OK)
    answers = iter([[PUBLIC], ["127.0.0.1"]])

    client_over(GuardedBackend(lambda host, port: next(answers), inner)).get("http://evil.test/")

    assert inner.connected == [PUBLIC]
    assert next(answers) == ["127.0.0.1"]  # never consumed


@pytest.mark.parametrize("answer", [["10.0.0.7"], [PUBLIC, "10.0.0.7"], ["::1"]])
def test_a_name_resolving_to_any_private_address_is_refused(answer):
    inner = Recording(OK)

    with pytest.raises(Blocked):
        client_over(GuardedBackend(lambda host, port: answer, inner)).get("http://example.com/")
    assert inner.connected == []


def test_a_metadata_host_name_is_refused_whatever_it_resolves_to():
    inner = Recording(OK)

    with pytest.raises(Blocked):
        client_over(GuardedBackend(lambda host, port: [PUBLIC], inner)).get(
            "http://metadata.google.internal/"
        )
    assert inner.connected == []


def test_a_failed_lookup_is_a_fetch_error_not_a_crash():
    def resolver(host, port):
        raise OSError("no such host")

    with pytest.raises(httpx.ConnectError):
        client_over(GuardedBackend(resolver, Recording(OK))).get("http://nowhere.test/")


# --- Redirects, sizes, types ------------------------------------------------------------


def test_redirects_are_followed_on_the_same_host():
    site = Site()
    site.page("https://help.acme.com/old", status=301, location="/new")
    site.page("https://help.acme.com/new", "<p>moved</p>")

    page = site.fetcher().get("https://help.acme.com/old")

    assert (page.url, page.status, page.content) == (
        "https://help.acme.com/new",
        200,
        b"<p>moved</p>",
    )


@pytest.mark.parametrize(
    "location",
    ["http://169.254.169.254/latest/meta-data/", "https://elsewhere.com/", "file:///etc/passwd"],
)
def test_a_redirect_off_the_host_or_to_a_bad_url_is_refused(location):
    site = Site()
    site.page("https://help.acme.com/go", status=302, location=location)

    with pytest.raises(Blocked):
        site.fetcher().get("https://help.acme.com/go")
    assert len(site.requests) == 1


def test_too_many_redirects():
    site = Site()
    for n in range(10):
        site.page(f"https://help.acme.com/{n}", status=302, location=f"/{n + 1}")

    with pytest.raises(FetchError, match="redirects"):
        site.fetcher().get("https://help.acme.com/0")
    assert len(site.requests) == 6  # the first plus 5 redirects


def test_a_body_over_the_limit_stops_mid_stream():
    site = Site()

    def endless(request):
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=(b"x" * 1024 for _ in range(10_000))
        )

    site.page("https://help.acme.com/big", endless)

    with pytest.raises(FetchError, match="larger than"):
        site.fetcher(max_bytes=4096).get("https://help.acme.com/big")


def test_a_declared_length_over_the_limit_is_refused_before_reading():
    site = Site()
    site.page("https://help.acme.com/big", "x" * 10, **{"content-length": "999999999"})

    with pytest.raises(FetchError, match="larger than"):
        site.fetcher(max_bytes=4096).get("https://help.acme.com/big")


@pytest.mark.parametrize("content_type", ["image/png", "application/zip", "application/javascript"])
def test_types_memory_layer_doesnt_read_are_not_kept(content_type):
    site = Site()
    site.page("https://help.acme.com/x", b"\x00\x01", content_type=content_type)

    with pytest.raises(FetchError, match="content type"):
        site.fetcher().get("https://help.acme.com/x")


def test_other_statuses_come_back_without_a_body():
    site = Site()
    site.page("https://help.acme.com/gone", "secret", status=410)

    page = site.fetcher().get("https://help.acme.com/gone")

    assert (page.status, page.content) == (410, b"")
