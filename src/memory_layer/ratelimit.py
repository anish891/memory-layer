"""Per-key request limits, so one key (leaked, or an agent stuck in a loop) can't
exhaust the database or run up the LLM bill.

Token buckets: each key may burst up to its per-minute limit, then refills at that rate.
There are two limits. One covers every authenticated request. A tighter one covers
requests that call the LLM: add, profile refresh and reflect.

The counts live in this process. Several API workers each allow the full limit, so set
the limit per worker, or put a shared limiter (e.g. at a reverse proxy) in front.
"""

import math
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import HTTPException

# Keys are API key names, or client addresses when auth is off. Bounded so a stream of
# new addresses can't grow memory without limit: the least recently seen go first.
MAX_TRACKED = 10_000


@dataclass
class _Bucket:
    tokens: float
    updated: float


class RateLimiter:
    def __init__(
        self,
        per_minute: int,
        *,
        what: str,
        per: str = "key",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.per_minute = per_minute
        self.what = what
        self.per = per
        self._rate = per_minute / 60.0
        self._clock = clock
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()
        self._lock = threading.Lock()  # sync routes run in a thread pool

    def wait_needed(self, key: str) -> float:
        """Take one request from key's bucket. 0 if allowed, else the seconds until it
        would be (nothing is taken then)."""
        if self.per_minute <= 0:
            return 0.0
        with self._lock:
            now = self._clock()
            bucket = self._buckets.pop(key, None) or _Bucket(float(self.per_minute), now)
            bucket.tokens = min(
                float(self.per_minute), bucket.tokens + (now - bucket.updated) * self._rate
            )
            bucket.updated = now
            self._buckets[key] = bucket
            while len(self._buckets) > MAX_TRACKED:
                self._buckets.popitem(last=False)
            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return 0.0
            return (1.0 - bucket.tokens) / self._rate

    def check(self, key: str) -> None:
        """Raise 429 with Retry-After if key is over the limit."""
        wait = self.wait_needed(key)
        if wait > 0:
            raise HTTPException(
                429,
                f"rate limit: at most {self.per_minute} {self.what} a minute per {self.per}; "
                f"retry in {math.ceil(wait)} s",
                headers={"Retry-After": str(math.ceil(wait))},
            )


@dataclass
class RateLimits:
    requests: RateLimiter
    llm: RateLimiter
    # Requests with a missing or wrong key, per client address. Only failures are
    # counted, so a flood of bad keys never locks out a valid one.
    auth_failures: RateLimiter

    @classmethod
    def per_minute(cls, requests: int, llm: int, auth_failures: int = 30) -> "RateLimits":
        return cls(
            RateLimiter(requests, what="requests"),
            RateLimiter(llm, what="requests that call the LLM"),
            RateLimiter(
                auth_failures, what="requests with a missing or wrong API key", per="address"
            ),
        )
