"""robots.txt, read through the same guarded fetcher as pages.

As crawlers commonly do: a missing robots.txt (404, 410, other 4xx) allows everything;
401 or 403, a server error, or a fetch that fails disallows the whole site for this
run, since the site may simply be down or not want crawlers.
"""

from __future__ import annotations

from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from memory_layer_web.fetch import Blocked, Fetcher, FetchError

ROBOTS_TYPES = {"text/plain", "text/html", ""}  # some servers send robots.txt as html


class Robots:
    def __init__(self, fetcher: Fetcher, user_agent: str) -> None:
        self._fetcher = fetcher
        self._agent = user_agent.split("/")[0]  # "memory-layer-web"
        self._sites: dict[str, RobotFileParser | bool] = {}

    def allows(self, url: str) -> bool:
        rules = self._rules(url)
        if isinstance(rules, bool):
            return rules
        return rules.can_fetch(self._agent, url)

    def delay(self, url: str) -> float:
        rules = self._rules(url)
        if isinstance(rules, bool):
            return 0.0
        delay = rules.crawl_delay(self._agent)
        return float(delay) if delay else 0.0

    def _rules(self, url: str) -> RobotFileParser | bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._sites:
            self._sites[origin] = self._load(origin)
        return self._sites[origin]

    def _load(self, origin: str) -> RobotFileParser | bool:
        try:
            page = self._fetcher.get(f"{origin}/robots.txt", content_types=ROBOTS_TYPES)
        except (Blocked, FetchError):
            return False
        if page.status in (401, 403) or page.status >= 500:
            return False
        if page.status != 200:
            return True
        parser = RobotFileParser()
        parser.parse(page.content.decode("utf-8", errors="replace").splitlines())
        return parser
