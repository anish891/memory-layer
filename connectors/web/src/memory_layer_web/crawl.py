"""Finding pages: breadth first from the seeds, on the seeds' own hosts only.

- Same host: a link to another host (a subdomain too) isn't followed, unless that host
  was named with allow_hosts. No wildcards.
- Limits: links at most max_depth clicks from a seed, at most max_pages pages fetched.
- robots.txt is obeyed, and requests to a host are spaced by delay seconds, or the
  site's Crawl-delay if longer.
- rel="nofollow" links and pages with <meta name="robots" content="nofollow"> aren't
  followed; "noindex" pages are read for links but not uploaded.
- URLs are canonical: no fragment, lower-case host, no default port; a page's
  <link rel="canonical"> on the same host is used as its URL.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

from memory_layer_web.fetch import Blocked, Fetcher, FetchError, Page
from memory_layer_web.robots import Robots


def canonical(url: str) -> str:
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().rstrip(".")
    port = parts.port
    if port and not (
        (parts.scheme == "http" and port == 80) or (parts.scheme == "https" and port == 443)
    ):
        host = f"{host}:{port}"
    path = parts.path or "/"
    return urlunsplit((parts.scheme.lower(), host, path, parts.query, ""))


@dataclass
class Links:
    title: str | None = None
    links: list[str] = field(default_factory=list)  # followable, absolute, canonical
    canonical: str | None = None
    noindex: bool = False
    nofollow: bool = False


class _LinkParser(HTMLParser):
    def __init__(self, base: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.found = Links()
        self._in_title = False
        self._title: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {k.lower(): (v or "") for k, v in attrs}
        rel = set(values.get("rel", "").lower().split())
        if tag == "base" and values.get("href"):
            self.base = urljoin(self.base, values["href"])
        elif tag == "a" and values.get("href") and "nofollow" not in rel:
            self.found.links.append(urljoin(self.base, values["href"]))
        elif tag == "link" and "canonical" in rel and values.get("href"):
            self.found.canonical = urljoin(self.base, values["href"])
        elif tag == "meta" and values.get("name", "").lower() in ("robots", "memory-layer-web"):
            content = values.get("content", "").lower()
            self.found.noindex |= "noindex" in content or "none" in content
            self.found.nofollow |= "nofollow" in content or "none" in content
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title.append(data)

    def close(self) -> None:
        super().close()
        title = " ".join("".join(self._title).split())
        self.found.title = title[:500] or None


def read_links(html: bytes, base: str) -> Links:
    parser = _LinkParser(base)
    parser.feed(html.decode("utf-8", errors="replace"))
    parser.close()
    found = parser.found
    found.links = list(
        dict.fromkeys(
            canonical(link) for link in found.links if urlsplit(link).scheme in ("http", "https")
        )
    )
    if found.canonical:
        found.canonical = canonical(found.canonical)
    return found


@dataclass
class Crawled:
    url: str  # canonical
    page: Page | None  # None if it couldn't be read (error holds why)
    title: str | None = None
    index: bool = True  # False for noindex pages: read for links, not uploaded
    error: str | None = None
    links: list[str] = field(default_factory=list)  # what it links to, followed or not


class Crawler:
    def __init__(
        self,
        fetcher: Fetcher,
        robots: Robots,
        *,
        max_depth: int = 2,
        max_pages: int = 100,
        delay: float = 1.0,
        allow_hosts: Iterable[str] = (),
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._fetcher = fetcher
        self._robots = robots
        self._max_depth = max_depth
        self._max_pages = max_pages
        self._delay = delay
        self._allow = {h.lower() for h in allow_hosts}
        self._clock = clock
        self._sleep = sleep
        self._last: dict[str, float] = {}

    def crawl(
        self,
        seeds: Iterable[str],
        conditional: Callable[[str], dict[str, str]] | None = None,
        known_links: Callable[[str], list[str]] | None = None,
    ) -> Iterator[Crawled]:
        """Pages in breadth-first order. conditional(url) gives the headers for a
        conditional GET (If-None-Match, If-Modified-Since); a 304 comes back as is, and
        its links are known_links(url), what it linked to last time, so pages past an
        unchanged one are still visited."""
        seeds = [canonical(s) for s in seeds]
        hosts = {urlsplit(s).hostname for s in seeds} | self._allow
        queue = deque((seed, 0) for seed in seeds)
        seen = set(seeds)
        fetched = 0
        while queue and fetched < self._max_pages:
            url, depth = queue.popleft()
            if not self._robots.allows(url):
                continue
            self._wait(url)
            fetched += 1
            headers = conditional(url) if conditional else {}
            try:
                page = self._fetcher.get(url, headers=headers)
            except (Blocked, FetchError) as exc:
                yield Crawled(url=url, page=None, error=str(exc))
                continue
            if page.status == 304:
                found = Links(links=list(known_links(url)) if known_links else [])
            elif page.content_type == "text/html":
                found = read_links(page.content, page.url)
            else:
                found = Links()
            final = canonical(page.url)
            if found.canonical and urlsplit(found.canonical).hostname == urlsplit(final).hostname:
                final = found.canonical
            yield Crawled(
                url=final, page=page, title=found.title, index=not found.noindex, links=found.links
            )
            if depth >= self._max_depth or found.nofollow:
                continue
            for link in found.links:
                if link not in seen and urlsplit(link).hostname in hosts:
                    seen.add(link)
                    queue.append((link, depth + 1))

    def _wait(self, url: str) -> None:
        host = urlsplit(url).hostname or ""
        gap = max(self._delay, self._robots.delay(url))
        last = self._last.get(host)
        if last is not None:
            remaining = gap - (self._clock() - last)
            if remaining > 0:
                self._sleep(remaining)
        self._last[host] = self._clock()
