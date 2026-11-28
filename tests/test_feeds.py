"""Feed parsing and discovery for briefing web sources (no network)."""
from __future__ import annotations

import pytest

from mycelos.knowledge import feeds

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
<channel><title>Example News</title>
<item><title>First &amp; best</title><link>https://example.org/a</link>
  <guid>a-1</guid><pubDate>Tue, 03 Nov 2026 07:00:00 +0100</pubDate>
  <description>&lt;p&gt;Hello &lt;b&gt;world&lt;/b&gt;&lt;/p&gt;</description></item>
<item><title>Evil</title><link>javascript:alert(1)</link><description>x</description></item>
<item><title>Relative</title><link>/b</link></item>
</channel></rss>"""

ATOM_YT = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/">
<title>Some Channel</title>
<entry><id>yt:video:abc</id><title>Video one</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=abc"/>
  <published>2026-11-03T08:00:00+00:00</published>
  <media:group><media:description>About the video</media:description></media:group>
</entry></feed>"""

RDF = """<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/"
  xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel rdf:about="https://example.org/"><title>RDF site</title></channel>
<item rdf:about="https://example.org/x"><title>RDF item</title><link>https://example.org/x</link>
  <dc:date>2026-11-02T10:00:00Z</dc:date></item>
</rdf:RDF>"""

JSON_FEED = """{"version": "https://jsonfeed.org/version/1.1", "title": "JSON site",
 "items": [{"id": "1", "title": "JSON item", "url": "https://example.org/j",
            "content_text": "Body", "date_published": "2026-11-01T09:00:00Z"}]}"""


def test_parse_rss_text_links_and_dates():
    feed = feeds.parse_feed(RSS, "https://example.org/feed")
    assert feed.title == "Example News"
    first, evil, relative = feed.items
    assert first.title == "First & best"
    assert first.summary == "Hello world"
    assert first.guid == "a-1"
    assert first.published == "2026-11-03T06:00:00+00:00"
    assert evil.url == ""  # javascript: dropped
    assert relative.url == "https://example.org/b"


def test_parse_atom_youtube_description():
    feed = feeds.parse_feed(ATOM_YT)
    item = feed.items[0]
    assert (feed.title, item.title, item.url) == ("Some Channel", "Video one", "https://www.youtube.com/watch?v=abc")
    assert item.summary == "About the video"
    assert item.published == "2026-11-03T08:00:00+00:00"


def test_parse_rdf_and_json_feed():
    rdf = feeds.parse_feed(RDF)
    assert rdf.title == "RDF site" and rdf.items[0].title == "RDF item"
    js = feeds.parse_feed(JSON_FEED)
    assert js.items[0].url == "https://example.org/j" and js.items[0].summary == "Body"


@pytest.mark.parametrize("text", [
    '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY a "aaaa">]><rss><channel><title>&a;</title></channel></rss>',
    '<rss><channel><title>x</title></channel></rss><!ENTITY x SYSTEM "file:///etc/passwd">',
])
def test_entity_declarations_are_refused(text):
    with pytest.raises(feeds.FeedError):
        feeds.parse_feed(text)


@pytest.mark.parametrize("text", ["", "<html><body>hi</body></html>", "plain", '{"a": 1}'])
def test_non_feeds_are_rejected(text):
    assert not feeds.looks_like_feed(text)


def test_long_titles_are_capped():
    rss = f"<rss><channel><title>t</title><item><title>{'x' * 1000}</title></item></channel></rss>"
    assert len(feeds.parse_feed(rss).items[0].title) == feeds.MAX_TITLE


def test_find_feed_links():
    html = """<html><head><title>Blog</title>
      <link rel="alternate" type="application/rss+xml" title="All posts" href="/feed.xml">
      <link rel="alternate" type="text/html" href="/other">
      <link rel="stylesheet" href="/a.css"></head></html>"""
    title, links = feeds.find_feed_links(html, "https://blog.example.org/post/1")
    assert title == "Blog"
    assert links == [{"url": "https://blog.example.org/feed.xml", "title": "All posts"}]


def test_page_text_skips_scripts_and_navigation():
    html = "<nav>Menu</nav><script>var a=1</script><main><h1>Prices</h1><p>Plan A: 5 €</p></main>"
    assert feeds.page_text(html) == "Prices\nPlan A: 5 €"


@pytest.mark.parametrize("url,expected", [
    ("https://bsky.app/profile/alice.bsky.social", ("https://bsky.app/profile/alice.bsky.social/rss", "bluesky")),
    ("https://mastodon.social/@bob", ("https://mastodon.social/@bob.rss", "mastodon")),
    ("https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv",
     ("https://www.youtube.com/feeds/videos.xml?channel_id=UCabcdefghijklmnopqrstuv", "youtube")),
    ("https://x.com/someone", ("", "x")),
])
def test_social_feed_shortcuts(url, expected):
    found = feeds.social_feed(url)
    assert (found["url"], found["platform"]) == expected


def test_x_uses_configured_bridge():
    found = feeds.social_feed("https://twitter.com/someone", x_bridge="https://rsshub.local/")
    assert found == {"url": "https://rsshub.local/twitter/user/someone", "platform": "x"}


def test_plain_site_is_no_social_profile():
    assert feeds.social_feed("https://www.heise.de/") is None
    assert feeds.social_feed("https://www.youtube.com/@handle") is None


class FakeWeb:
    """Maps URLs to responses; records every request."""

    def __init__(self, pages: dict[str, dict]):
        self.pages = pages
        self.calls: list[str] = []

    def __call__(self, url: str, max_body: int) -> dict:
        self.calls.append(url)
        page = self.pages.get(url)
        if page is None:
            return {"status": 404, "headers": {}, "body": ""}
        return {"status": page.get("status", 200), "headers": page.get("headers", {}),
                "body": page.get("body", "")[:max_body]}


def test_fetch_url_follows_redirects_and_rejects_errors():
    web = FakeWeb({
        "http://example.org/feed": {"status": 301, "headers": {"Location": "https://example.org/feed"}},
        "https://example.org/feed": {"body": RSS},
    })
    result = feeds.fetch_url("http://example.org/feed", get=web)
    assert result["url"] == "https://example.org/feed"
    with pytest.raises(feeds.FetchError, match="HTTP 404"):
        feeds.fetch_url("https://example.org/missing", get=web)
    with pytest.raises(feeds.FetchError):
        feeds.fetch_url("file:///etc/passwd", get=web)


def test_fetch_url_stops_redirect_loops():
    web = FakeWeb({"https://a.example/": {"status": 302, "headers": {"location": "https://a.example/"}}})
    with pytest.raises(feeds.FetchError, match="redirects"):
        feeds.fetch_url("https://a.example/", get=web)


def test_fetch_url_reports_blocked_requests():
    def blocked(url, max_body):
        return {"status": 0, "error": "URL blocked: private address"}
    with pytest.raises(feeds.FetchError, match="blocked"):
        feeds.fetch_url("https://192.168.1.1/", get=blocked)


def test_discover_via_link_alternate():
    web = FakeWeb({
        "https://blog.example.org": {"body": '<title>Blog</title><link rel="alternate" type="application/atom+xml" href="/atom">'},
        "https://blog.example.org/atom": {"body": ATOM_YT},
    })
    found = feeds.discover("blog.example.org", get=web)
    assert found["title"] == "Blog"
    assert [f["url"] for f in found["feeds"]] == ["https://blog.example.org/atom"]
    assert found["feeds"][0]["preview"][0]["title"] == "Video one"


def test_discover_url_that_is_a_feed():
    web = FakeWeb({"https://example.org/rss.xml": {"body": RSS}})
    found = feeds.discover("https://example.org/rss.xml", get=web)
    assert found["feeds"][0]["url"] == "https://example.org/rss.xml"


def test_discover_common_paths_then_page_watch():
    web = FakeWeb({
        "https://shop.example.org/prices": {"body": "<h1>Prices</h1><p>Plan A</p>"},
        "https://news.example.org/": {"body": "<p>No feed link</p>"},
        "https://news.example.org/rss.xml": {"body": RSS},
    })
    found = feeds.discover("https://news.example.org/", get=web)
    assert [f["url"] for f in found["feeds"]] == ["https://news.example.org/rss.xml"]

    found = feeds.discover("https://shop.example.org/prices", get=web)
    assert found["feeds"] == [] and found["page_watch"] is True


def test_discover_bluesky_without_fetching_the_profile_page():
    web = FakeWeb({"https://bsky.app/profile/alice.bsky.social/rss": {"body": RSS}})
    found = feeds.discover("https://bsky.app/profile/alice.bsky.social", get=web)
    assert found["platform"] == "bluesky"
    assert found["feeds"][0]["platform"] == "bluesky"
    assert web.calls == ["https://bsky.app/profile/alice.bsky.social/rss"]


def test_discover_x_without_bridge_explains_instead_of_fetching():
    web = FakeWeb({})
    found = feeds.discover("https://x.com/someone", get=web)
    assert found["hint"] == "x_needs_bridge" and found["feeds"] == []
    assert web.calls == []
