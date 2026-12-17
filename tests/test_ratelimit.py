import pytest
from fastapi import HTTPException

from memory_layer.ratelimit import MAX_TRACKED, RateLimiter


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_allows_a_burst_up_to_the_limit_then_refills_at_its_rate():
    clock = Clock()
    limiter = RateLimiter(60, what="requests", clock=clock)  # one a second

    assert [limiter.wait_needed("k") for _ in range(60)] == [0.0] * 60
    assert limiter.wait_needed("k") == pytest.approx(1.0)
    clock.now += 0.5
    assert limiter.wait_needed("k") == pytest.approx(0.5)  # a refused request takes nothing
    clock.now += 0.5
    assert limiter.wait_needed("k") == 0.0
    clock.now += 3600
    assert sum(limiter.wait_needed("k") == 0.0 for _ in range(100)) == 60  # capped at a burst


def test_keys_have_separate_buckets():
    limiter = RateLimiter(1, what="requests", clock=Clock())
    assert limiter.wait_needed("a") == 0.0
    assert limiter.wait_needed("b") == 0.0
    assert limiter.wait_needed("a") > 0


def test_zero_means_no_limit():
    limiter = RateLimiter(0, what="requests", clock=Clock())
    assert all(limiter.wait_needed("k") == 0.0 for _ in range(10_000))


def test_check_raises_429_with_retry_after():
    limiter = RateLimiter(2, what="requests", clock=Clock())
    limiter.check("k")
    limiter.check("k")
    with pytest.raises(HTTPException) as refused:
        limiter.check("k")
    assert refused.value.status_code == 429
    assert refused.value.headers == {"Retry-After": "30"}
    assert "2 requests a minute" in refused.value.detail


def test_memory_stays_bounded_under_many_keys():
    limiter = RateLimiter(1, what="requests", clock=Clock())
    for i in range(MAX_TRACKED + 500):
        limiter.wait_needed(f"addr-{i}")
    assert len(limiter._buckets) == MAX_TRACKED
