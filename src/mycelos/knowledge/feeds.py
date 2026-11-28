"""Feed parsing and feed discovery for briefing web sources.

Deterministic, no LLM. Everything fetched from the web is untrusted data:

* XML with a DOCTYPE or entity declarations is refused before parsing
  (no entity expansion, no external entities).
* Titles and summaries are reduced to plain text and capped in length.
* Links are kept only when they are ``http(s)`` URLs.

Network access goes through ``fetch_url``, which uses the gateway's
``http_get`` (SecurityProxy with SSRF checks in gateway mode). Redirects
are followed here, hop by hop, so every hop is validated again.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

MAX_TITLE = 300
MAX_SUMMARY = 600
MAX_ITEMS_PER_FEED = 50
MAX_FEED_BODY = 2_000_000
MAX_PAGE_BODY = 500_000
MAX_REDIRECTS = 4
FETCH_TIMEOUT = 20
USER_AGENT = "Mycelos/1.0 (+https://mycelos.com; feed reader)"

FEED_TYPES = (
    "application/rss+xml",
    "application/atom+xml",
    "application/feed+json",
    "application/json",
    "application/rdf+xml",
    "application/xml",
    "text/xml",
)
COMMON_FEED_PATHS = (
    "/feed", "/rss", "/rss.xml", "/atom.xml", "/index.xml", "/feed.xml", "/feed/",
)

_ATOM = "{http://www.w3.org/2005/Atom}"
_RSS1 = "{http://purl.org/rss/1.0/}"
_DC = "{http://purl.org/dc/elements/1.1/}"
_CONTENT = "{http://purl.org/rss/1.0/modules/content/}"
_MEDIA = "{http://search.yahoo.com/mrss/}"


class FeedError(ValueError):
    """The text is not a feed we can read."""


class FetchError(RuntimeError):
    """The URL could not be fetched (blocked, timeout, HTTP error)."""


@dataclass
class FeedItem:
    guid: str
    title: str
    url: str = ""
    summary: str = ""
    published: str | None = None  # ISO 8601, UTC

    def as_dict(self) -> dict[str, Any]:
        return {
            "guid": self.guid, "title": self.title, "url": self.url,
            "summary": self.summary, "published": self.published,
        }


@dataclass
class Feed:
    title: str
    items: list[FeedItem] = field(default_factory=list)
    format: str = "rss"


# ---- text helpers ---------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def plain_text(value: Any, limit: int = MAX_SUMMARY) -> str:
    """HTML or text to one line of plain text, capped at ``limit``."""
    text = str(value or "")
    text = _TAG_RE.sub(" ", text)
    text = unescape(text)
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def safe_url(value: Any, base: str = "") -> str:
    """An absolute http(s) URL, or ``""``. Anything else (javascript:, data:) is dropped."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if base:
        raw = urljoin(base, raw)
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    return raw[:2000]


def parse_date(value: Any) -> str | None:
    """RFC 822 or ISO 8601 date to an ISO UTC string. Unknown formats give None."""
    text = str(value or "").strip()
    if not text:
        return None
    parsed: datetime | None = None
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        parsed = None
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


# ---- parsing --------------------------------------------------------------

def _refuse_dangerous_xml(text: str) -> None:
    head = text[:5000].upper()
    if "<!DOCTYPE" in head or "<!ENTITY" in text.upper():
        raise FeedError("XML with DOCTYPE or entity declarations is not accepted")


def _child_text(el: ET.Element, *names: str) -> str:
    for name in names:
        child = el.find(name)
        if child is not None:
            text = "".join(child.itertext()) if len(child) else (child.text or "")
            if text.strip():
                return text
    return ""


def _make_item(guid: str, title: str, url: str, summary: str, published: Any) -> FeedItem | None:
    title = plain_text(title, MAX_TITLE)
    summary = plain_text(summary, MAX_SUMMARY)
    if not title:
        title = plain_text(summary, 120)
    if not title:
        return None
    guid = (guid or url or title).strip()[:500]
    return FeedItem(guid=guid, title=title, url=url, summary=summary,
                    published=parse_date(published))


def _parse_rss(root: ET.Element, base: str) -> Feed:
    channel = root.find("channel")
    if channel is None:
        raise FeedError("RSS without channel")
    feed = Feed(title=plain_text(_child_text(channel, "title"), MAX_TITLE), format="rss")
    for el in channel.findall("item")[:MAX_ITEMS_PER_FEED]:
        link = safe_url(_child_text(el, "link"), base)
        if not link:
            enclosure = el.find("enclosure")
            if enclosure is not None:
                link = safe_url(enclosure.get("url"), base)
        guid = _child_text(el, "guid")
        item = _make_item(
            guid, _child_text(el, "title"), link,
            _child_text(el, "description", f"{_CONTENT}encoded"),
            _child_text(el, "pubDate", f"{_DC}date"),
        )
        if item:
            feed.items.append(item)
    return feed


def _parse_rdf(root: ET.Element, base: str) -> Feed:
    channel = root.find(f"{_RSS1}channel")
    title = _child_text(channel, f"{_RSS1}title") if channel is not None else ""
    feed = Feed(title=plain_text(title, MAX_TITLE), format="rdf")
    for el in root.findall(f"{_RSS1}item")[:MAX_ITEMS_PER_FEED]:
        link = safe_url(_child_text(el, f"{_RSS1}link"), base)
        item = _make_item(
            el.get("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about") or link,
            _child_text(el, f"{_RSS1}title"), link,
            _child_text(el, f"{_RSS1}description"), _child_text(el, f"{_DC}date"),
        )
        if item:
            feed.items.append(item)
    return feed


def _atom_link(el: ET.Element, base: str) -> str:
    fallback = ""
    for link in el.findall(f"{_ATOM}link"):
        rel = link.get("rel") or "alternate"
        href = safe_url(link.get("href"), base)
        if rel == "alternate" and href:
            return href
        fallback = fallback or href
    return fallback


def _parse_atom(root: ET.Element, base: str) -> Feed:
    feed = Feed(title=plain_text(_child_text(root, f"{_ATOM}title"), MAX_TITLE), format="atom")
    for el in root.findall(f"{_ATOM}entry")[:MAX_ITEMS_PER_FEED]:
        summary = _child_text(el, f"{_ATOM}summary", f"{_ATOM}content")
        if not summary:
            group = el.find(f"{_MEDIA}group")  # YouTube puts the description here
            if group is not None:
                summary = _child_text(group, f"{_MEDIA}description")
        item = _make_item(
            _child_text(el, f"{_ATOM}id"), _child_text(el, f"{_ATOM}title"),
            _atom_link(el, base), summary,
            _child_text(el, f"{_ATOM}published", f"{_ATOM}updated"),
        )
        if item:
            feed.items.append(item)
    return feed


def _parse_json_feed(data: dict, base: str) -> Feed:
    feed = Feed(title=plain_text(data.get("title"), MAX_TITLE), format="json")
    items = data.get("items")
    if not isinstance(items, list):
        raise FeedError("JSON Feed without items")
    for raw in items[:MAX_ITEMS_PER_FEED]:
        if not isinstance(raw, dict):
            continue
        url = safe_url(raw.get("url") or raw.get("external_url"), base)
        item = _make_item(
            str(raw.get("id") or ""), raw.get("title") or "", url,
            raw.get("summary") or raw.get("content_text") or raw.get("content_html") or "",
            raw.get("date_published") or raw.get("date_modified"),
        )
        if item:
            feed.items.append(item)
    return feed


def parse_feed(text: str, base_url: str = "") -> Feed:
    """Parse RSS 2.0, RSS 1.0 (RDF), Atom or JSON Feed. Raises ``FeedError``."""
    stripped = (text or "").lstrip("﻿ \t\r\n")
    if not stripped:
        raise FeedError("empty document")
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError as exc:
            raise FeedError("invalid JSON") from exc
        if not isinstance(data, dict) or "jsonfeed.org" not in str(data.get("version", "")):
            raise FeedError("JSON but not a JSON Feed")
        return _parse_json_feed(data, base_url)
    if not stripped.startswith("<"):
        raise FeedError("not XML")
    _refuse_dangerous_xml(stripped)
    try:
        root = ET.fromstring(stripped.encode("utf-8"))
    except ET.ParseError as exc:
        raise FeedError(f"invalid XML: {exc}") from exc
    tag = root.tag
    if tag == "rss":
        return _parse_rss(root, base_url)
    if tag == f"{_ATOM}feed":
        return _parse_atom(root, base_url)
    if tag.endswith("RDF"):
        return _parse_rdf(root, base_url)
    raise FeedError(f"unknown root element {tag!r}")


def looks_like_feed(text: str) -> bool:
    try:
        parse_feed(text)
    except FeedError:
        return False
    return True


# ---- HTML helpers -----------------------------------------------------------

class _LinkFinder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[dict[str, str]] = []
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "link":
            rels = a.get("rel", "").lower().split()
            if "alternate" in rels and a.get("type", "").lower().split(";")[0].strip() in FEED_TYPES:
                self.links.append({"href": a.get("href", ""), "title": a.get("title", ""),
                                   "type": a.get("type", "")})
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title and len(self.title) < MAX_TITLE:
            self.title += data


def find_feed_links(html: str, base_url: str) -> tuple[str, list[dict[str, str]]]:
    """``(page title, [{url, title}])`` for ``<link rel="alternate">`` feeds."""
    finder = _LinkFinder()
    try:
        finder.feed(html or "")
    except Exception:
        pass
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for link in finder.links:
        url = safe_url(link["href"], base_url)
        if url and url not in seen:
            seen.add(url)
            out.append({"url": url, "title": plain_text(link["title"], MAX_TITLE)})
    return plain_text(finder.title, MAX_TITLE), out


class _TextExtractor(HTMLParser):
    _SKIP = {"script", "style", "noscript", "nav", "header", "footer", "svg", "form", "aside"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self._SKIP:
            self._skip += 1
        elif tag in ("p", "br", "li", "h1", "h2", "h3", "h4", "tr", "div", "section", "article"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def page_text(html: str, limit: int = 20_000) -> str:
    """The visible main text of a page, one paragraph per line."""
    extractor = _TextExtractor()
    try:
        extractor.feed(html or "")
    except Exception:
        pass
    lines = [_WS_RE.sub(" ", line).strip() for line in "".join(extractor.parts).split("\n")]
    text = "\n".join(line for line in lines if line)
    return text[:limit]


# ---- social profiles --------------------------------------------------------

_BSKY_RE = re.compile(r"^/profile/([^/]+)/?$")
_MASTODON_RE = re.compile(r"^/@([A-Za-z0-9_]+)/?$")
_YT_CHANNEL_RE = re.compile(r"^/channel/(UC[0-9A-Za-z_-]{20,})/?")
_X_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
_X_HANDLE_RE = re.compile(r"^/([A-Za-z0-9_]{1,15})/?$")


def normalize_url(url: str) -> str:
    """Add ``https://`` to bare domains; strip whitespace."""
    url = (url or "").strip()
    # "javascript:x" or "mailto:x" keep their scheme (and are refused later);
    # only scheme-less input like "heise.de/rss" or "host:8080/x" gets https.
    if url and "://" not in url and not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:(?!\d)", url):
        url = "https://" + url
    return url


def x_handle(url: str) -> str | None:
    parts = urlsplit(url)
    if (parts.hostname or "").lower() in _X_HOSTS:
        match = _X_HANDLE_RE.match(parts.path or "")
        if match:
            return match.group(1)
    return None


def social_feed(url: str, x_bridge: str | None = None) -> dict[str, str] | None:
    """A known feed URL for a social profile, without fetching anything.

    Returns ``{"url", "platform"}`` or None if the URL is no known profile.
    X needs a self-hosted bridge (RSSHub style ``<base>/twitter/user/<handle>``);
    without one, ``{"platform": "x", "url": ""}`` tells the caller to explain.
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or ""
    if host in ("bsky.app", "www.bsky.app"):
        match = _BSKY_RE.match(path)
        if match:
            return {"url": f"https://bsky.app/profile/{match.group(1)}/rss", "platform": "bluesky"}
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        match = _YT_CHANNEL_RE.match(path)
        if match:
            return {"url": f"https://www.youtube.com/feeds/videos.xml?channel_id={match.group(1)}",
                    "platform": "youtube"}
        return None  # @handle pages carry the feed as <link rel="alternate">
    handle = x_handle(url)
    if handle:
        if x_bridge:
            base = x_bridge.rstrip("/")
            return {"url": f"{base}/twitter/user/{handle}", "platform": "x"}
        return {"url": "", "platform": "x"}
    match = _MASTODON_RE.match(path)
    if match and host:
        return {"url": urlunsplit((parts.scheme or "https", parts.netloc, f"/@{match.group(1)}.rss", "", "")),
                "platform": "mastodon"}
    return None


def platform_for(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    if host.endswith("bsky.app"):
        return "bluesky"
    if host.endswith("youtube.com"):
        return "youtube"
    if host in _X_HOSTS:
        return "x"
    if re.search(r"/@[A-Za-z0-9_]+\.rss$", urlsplit(url).path or ""):
        return "mastodon"
    return "web"


# ---- fetching ---------------------------------------------------------------

Fetcher = Callable[[str, int], dict]


def _default_get(url: str, max_body: int) -> dict:
    from mycelos.connectors.http_tools import http_get

    return http_get(
        url,
        headers={"User-Agent": USER_AGENT,
                 "Accept": "application/rss+xml, application/atom+xml, application/feed+json, "
                           "application/xml;q=0.9, text/html;q=0.8, */*;q=0.5"},
        timeout=FETCH_TIMEOUT,
        max_body=max_body,
    )


def fetch_url(url: str, max_body: int = MAX_FEED_BODY, get: Fetcher | None = None) -> dict:
    """GET ``url`` following redirects. Returns ``{status, body, url, content_type}``.

    Raises ``FetchError`` with a short, credential-free message.
    """
    get = get or _default_get
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        if not safe_url(current):
            raise FetchError("only http and https URLs are supported")
        response = get(current, max_body) or {}
        status = int(response.get("status") or 0)
        if status == 0:
            raise FetchError(str(response.get("error") or "request failed")[:200])
        headers = {str(k).lower(): str(v) for k, v in (response.get("headers") or {}).items()}
        if status in (301, 302, 303, 307, 308) and headers.get("location"):
            current = urljoin(current, headers["location"])
            continue
        if status >= 400:
            raise FetchError(f"HTTP {status}")
        return {"status": status, "body": response.get("body") or "", "url": current,
                "content_type": headers.get("content-type", "")}
    raise FetchError("too many redirects")


def fetch_feed(url: str, get: Fetcher | None = None) -> Feed:
    response = fetch_url(url, MAX_FEED_BODY, get)
    return parse_feed(response["body"], response["url"])


def _preview(feed: Feed) -> list[dict[str, Any]]:
    return [{"title": i.title, "url": i.url, "published": i.published} for i in feed.items[:3]]


def discover(url: str, get: Fetcher | None = None, x_bridge: str | None = None) -> dict[str, Any]:
    """Find feeds for a page or profile URL.

    Order: social profile shortcuts, the URL itself as a feed,
    ``<link rel="alternate">`` in the page, then common feed paths.
    Returns ``{"url", "title", "platform", "feeds": [{url, title, platform,
    preview}], "page_watch": bool, "hint": str | None}``. ``page_watch``
    is true when no feed was found but the page itself could be read.
    """
    url = normalize_url(url)
    if not safe_url(url):
        raise FetchError("only http and https URLs are supported")
    result: dict[str, Any] = {"url": url, "title": "", "platform": platform_for(url),
                              "feeds": [], "page_watch": False, "hint": None}

    def _try(feed_url: str, platform: str, title: str = "") -> bool:
        try:
            feed = fetch_feed(feed_url, get)
        except (FetchError, FeedError):
            return False
        if any(f["url"] == feed_url for f in result["feeds"]):
            return True
        result["feeds"].append({
            "url": feed_url, "title": feed.title or title or feed_url,
            "platform": platform, "preview": _preview(feed),
        })
        return True

    social = social_feed(url, x_bridge)
    if social is not None:
        result["platform"] = social["platform"]
        if social["platform"] == "x" and not social["url"]:
            result["hint"] = "x_needs_bridge"
            return result
        if _try(social["url"], social["platform"]):
            return result
        if social["platform"] == "x":
            result["hint"] = "x_bridge_failed"
            return result

    page = fetch_url(url, MAX_PAGE_BODY, get)
    body = page["body"]
    try:
        feed = parse_feed(body, page["url"])
        result["feeds"].append({"url": page["url"], "title": feed.title or url,
                                "platform": result["platform"], "preview": _preview(feed)})
        result["title"] = feed.title
        return result
    except FeedError:
        pass

    title, links = find_feed_links(body, page["url"])
    result["title"] = title
    for link in links[:6]:
        _try(link["url"], result["platform"], link["title"])
    if result["feeds"]:
        return result

    parts = urlsplit(page["url"])
    root = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    for path in COMMON_FEED_PATHS:
        if _try(root + path, result["platform"]):
            return result

    result["page_watch"] = bool(page_text(body).strip())
    return result
