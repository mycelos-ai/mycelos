"""Security invariants for briefing web sources (never break).

* Fetches go through the SSRF check: private and loopback addresses are
  refused, also when a redirect points there.
* Feed XML cannot declare entities (no expansion, no external entities).
* Only http(s) links reach the briefing views.
"""
from __future__ import annotations

import pytest

from mycelos.knowledge import feeds
from mycelos.widgets.views import make_view


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/feed", "http://localhost/feed", "http://169.254.169.254/latest/meta-data",
    "http://10.0.0.1/rss", "http://192.168.178.1/",
])
def test_private_addresses_are_refused(url):
    with pytest.raises(feeds.FetchError):
        feeds.fetch_url(url)  # real http_get with the SSRF check, no network reached


def test_redirect_to_private_address_is_refused(monkeypatch):
    from mycelos.connectors import http_tools

    real = http_tools.http_get

    def first_hop(url, headers=None, timeout=30, max_body=50_000):
        if url == "https://feeds.example.org/rss":
            return {"status": 302, "headers": {"location": "http://127.0.0.1:8080/admin"}, "body": ""}
        return real(url, headers=headers, timeout=timeout, max_body=max_body)

    monkeypatch.setattr(http_tools, "http_get", first_hop)
    with pytest.raises(feeds.FetchError, match="blocked"):
        feeds.fetch_url("https://feeds.example.org/rss")


def test_entity_declarations_never_parse():
    bomb = ('<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]>'
            '<rss><channel><title>&lol2;</title></channel></rss>')
    with pytest.raises(feeds.FeedError):
        feeds.parse_feed(bomb)


@pytest.mark.parametrize("url", ["javascript:alert(1)", "data:text/html,<script>", "file:///etc/passwd"])
def test_feed_view_drops_non_http_links(url):
    view = make_view("feed", title="t", reason="r", data={"entries": [{"title": "x", "url": url}]})
    assert view.data["entries"][0]["url"] == ""
    assert feeds.safe_url(url) == ""
