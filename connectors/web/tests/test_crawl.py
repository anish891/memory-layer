"""Crawling: same host only, limits, robots.txt, nofollow/noindex, canonical URLs and
the delay between requests."""

from fakes import Clock, Site

from memory_layer_web import USER_AGENT
from memory_layer_web.crawl import Crawler, canonical, read_links
from memory_layer_web.robots import Robots

HOME = "https://help.acme.com/"


def crawler(site, clock=None, **options):
    fetcher = site.fetcher()
    clock = clock or Clock()
    options.setdefault("delay", 0.0)
    return Crawler(fetcher, Robots(fetcher, USER_AGENT), clock=clock, sleep=clock.sleep, **options)


def urls(crawled):
    return [c.url for c in crawled]


def test_canonical_urls():
    assert canonical("HTTPS://Help.Acme.COM:443/a?x=1#top") == "https://help.acme.com/a?x=1"
    assert canonical("http://help.acme.com:80") == "http://help.acme.com/"
    assert canonical("https://help.acme.com:8443/a") == "https://help.acme.com:8443/a"


def test_reading_links_titles_and_robots_meta():
    html = b"""<html><head><title> Refund
      policy </title><link rel="canonical" href="/refunds">
      <meta name="robots" content="noindex"></head>
      <body><a href="/a#x">A</a><a href="b">B</a><a rel="nofollow" href="/c">C</a>
      <a href="mailto:x@y.z">mail</a><a href="https://other.com/">other</a></body></html>"""

    found = read_links(html, "https://help.acme.com/docs/")

    assert found.title == "Refund policy"
    assert found.canonical == "https://help.acme.com/refunds"
    assert found.links == [
        "https://help.acme.com/a",
        "https://help.acme.com/docs/b",
        "https://other.com/",
    ]
    assert found.noindex and not found.nofollow


def test_it_stays_on_the_seeds_host_and_within_limits():
    site = Site()
    site.page(
        HOME,
        '<a href="/one">1</a><a href="https://blog.acme.com/x">blog</a>'
        '<a href="https://evil.com/">x</a>',
    )
    site.page(HOME + "one", '<a href="/two">2</a>')
    site.page(HOME + "two", '<a href="/three">3</a>')
    site.page(HOME + "three", "end")

    shallow = urls(crawler(site, max_depth=1).crawl([HOME]))
    capped = urls(crawler(Site(pages=dict(site.pages)), max_pages=2, max_depth=5).crawl([HOME]))
    wider = urls(crawler(site, max_depth=1, allow_hosts=["blog.acme.com"]).crawl([HOME]))

    assert shallow == [HOME, HOME + "one"]
    assert capped == [HOME, HOME + "one"]
    assert "https://blog.acme.com/x" in wider and "https://evil.com/" not in wider


def test_robots_txt_is_obeyed():
    site = Site()
    site.page(HOME + "robots.txt", "User-agent: *\nDisallow: /private\n", content_type="text/plain")
    site.page(HOME, '<a href="/private/x">p</a><a href="/public">q</a>')
    site.page(HOME + "public", "ok")
    site.page(HOME + "private/x", "secret")

    crawled = urls(crawler(site).crawl([HOME]))

    assert crawled == [HOME, HOME + "public"]
    assert HOME + "private/x" not in site.fetched()


def test_robots_txt_that_cant_be_read_stops_the_site_and_a_missing_one_allows_it():
    down = Site()
    down.page(HOME + "robots.txt", "", status=503, content_type="text/plain")
    down.page(HOME, "hi")
    missing = Site()
    missing.page(HOME, "hi")  # robots.txt answers 404

    assert urls(crawler(down).crawl([HOME])) == []
    assert urls(crawler(missing).crawl([HOME])) == [HOME]


def test_requests_to_a_host_are_spaced_by_the_delay_or_crawl_delay():
    site = Site()
    site.page(HOME + "robots.txt", "User-agent: *\nCrawl-delay: 3\n", content_type="text/plain")
    site.page(HOME, '<a href="/a">a</a><a href="/b">b</a>')
    site.page(HOME + "a", "a")
    site.page(HOME + "b", "b")
    clock = Clock()

    list(crawler(site, clock, delay=1.0).crawl([HOME]))

    assert clock.slept == [3.0, 3.0]  # Crawl-delay is longer than our 1 second


def test_nofollow_pages_and_links_arent_followed_and_noindex_pages_arent_uploaded():
    site = Site()
    site.page(HOME, '<meta name="robots" content="noindex"><a href="/a">a</a>')
    site.page(HOME + "a", '<meta name="robots" content="nofollow"><a href="/b">b</a>')
    site.page(HOME + "b", "b")

    crawled = list(crawler(site, max_depth=5).crawl([HOME]))

    assert urls(crawled) == [HOME, HOME + "a"]
    assert [c.index for c in crawled] == [False, True]


def test_a_rel_canonical_on_the_same_host_names_the_page():
    site = Site()
    site.page(
        HOME + "refunds?utm=mail", '<link rel="canonical" href="https://help.acme.com/refunds">'
    )
    site.page(HOME + "x", '<link rel="canonical" href="https://other.com/refunds">')

    assert urls(crawler(site).crawl([HOME + "refunds?utm=mail", HOME + "x"])) == [
        HOME + "refunds",
        HOME + "x",
    ]


def test_a_page_that_cant_be_read_is_reported_not_fatal():
    site = Site()
    site.page(HOME, '<a href="/img">i</a><a href="/ok">o</a>')
    site.page(HOME + "img", b"\x89PNG", content_type="image/png")
    site.page(HOME + "ok", "fine")

    crawled = list(crawler(site).crawl([HOME]))

    assert [(c.url, c.page is None) for c in crawled] == [
        (HOME, False),
        (HOME + "img", True),
        (HOME + "ok", False),
    ]
    assert "content type" in (crawled[1].error or "")
