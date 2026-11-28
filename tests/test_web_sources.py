"""Briefing web sources: service, config generations, fetching and the briefing sections."""
from __future__ import annotations

import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from mycelos.knowledge.web_sources import WebSourceError, WebSourceService


def _rss(*items: tuple[str, str, datetime | None]) -> str:
    body = "".join(
        f"<item><title>{title}</title><link>{link}</link><guid>{link}</guid>"
        + (f"<pubDate>{when.strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate>" if when else "")
        + "</item>"
        for title, link, when in items
    )
    return f"<rss version='2.0'><channel><title>Feed</title>{body}</channel></rss>"


class FakeWeb:
    def __init__(self) -> None:
        self.pages: dict[str, dict] = {}
        self.calls: list[str] = []

    def set(self, url: str, body: str, status: int = 200) -> None:
        self.pages[url] = {"status": status, "body": body, "headers": {}}

    def __call__(self, url: str, max_body: int) -> dict:
        self.calls.append(url)
        return self.pages.get(url, {"status": 404, "body": "", "headers": {}})


@pytest.fixture
def app():
    from mycelos.app import App
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["MYCELOS_MASTER_KEY"] = "test-key-web-sources"
        a = App(Path(tmp))
        a.initialize()
        yield a


@pytest.fixture
def web():
    return FakeWeb()


def _service(app, web, news=None):
    return WebSourceService(app, get=web, news_search=news)


def _events(app, prefix: str) -> list[str]:
    rows = app.storage.fetchall(
        "SELECT event_type FROM audit_events WHERE event_type LIKE ? ORDER BY id", (prefix + "%",)
    )
    return [r["event_type"] for r in rows]


def _generations(app) -> int:
    return app.storage.fetchone("SELECT COUNT(*) AS c FROM config_generations")["c"]


NOW = datetime.now(timezone.utc)


# ---- declarative state -------------------------------------------------------

def test_add_update_remove_are_audited_and_create_generations(app, web):
    svc = _service(app, web)
    before = _generations(app)
    source = svc.add(kind="feed", url="golem.de/rss", name="Golem")
    assert source["url"] == "https://golem.de/rss" and source["platform"] == "web"
    svc.update(source["id"], enabled=False, mode="always")
    svc.remove(source["id"])
    changes = [e for e in _events(app, "web_source.") if e != "web_source.applied"]
    assert changes == ["web_source.added", "web_source.updated", "web_source.removed"]
    assert _generations(app) == before + 3


def test_rollback_restores_web_sources(app, web):
    svc = _service(app, web)
    svc.add(kind="feed", url="https://a.example/feed", name="A")
    gen_with_a = app.config.get_active_generation_id()
    svc.add(kind="search", query="EU AI Act")
    assert len(svc.list()) == 2
    app.config.rollback(to_generation=gen_with_a, state_manager=app.state_manager)
    assert [s["name"] for s in svc.list()] == ["A"]


def test_snapshot_without_web_sources_key_leaves_them_alone(app, web):
    svc = _service(app, web)
    svc.add(kind="feed", url="https://a.example/feed", name="A")
    snapshot = app.state_manager.snapshot()
    snapshot.pop("web_sources")
    app.state_manager.restore(snapshot)
    assert [s["name"] for s in svc.list()] == ["A"]


@pytest.mark.parametrize("kwargs", [
    {"kind": "rss", "url": "https://a.example"},
    {"kind": "feed", "url": "javascript:alert(1)"},
    {"kind": "feed", "url": ""},
    {"kind": "search", "query": "  "},
    {"kind": "feed", "url": "https://a.example", "mode": "loud"},
])
def test_invalid_sources_are_refused(app, web, kwargs):
    with pytest.raises(WebSourceError):
        _service(app, web).add(**kwargs)


def test_duplicates_are_refused(app, web):
    svc = _service(app, web)
    svc.add(kind="feed", url="https://a.example/feed")
    with pytest.raises(WebSourceError):
        svc.add(kind="feed", url="https://a.example/feed")


def test_find_by_name_fragment(app, web):
    svc = _service(app, web)
    svc.add(kind="feed", url="https://www.golem.de/rss", name="Golem")
    svc.add(kind="feed", url="https://www.heise.de/rss", name="heise online")
    assert svc.find("golem")["name"] == "Golem"
    assert svc.find("HEISE")["name"] == "heise online"
    assert svc.find("e") is None  # ambiguous


def test_sources_are_user_scoped(app, web):
    WebSourceService(app, "default", get=web).add(kind="feed", url="https://a.example/feed")
    app.storage.execute("INSERT OR IGNORE INTO users (id, name) VALUES ('other', 'Other')")
    other = WebSourceService(app, "other", get=web)
    assert other.list() == []
    with pytest.raises(WebSourceError):
        other.get(WebSourceService(app, get=web).list()[0]["id"])


# ---- fetching -------------------------------------------------------------------

def test_first_fetch_is_a_baseline_except_fresh_entries(app, web):
    web.set("https://a.example/feed", _rss(
        ("Old", "https://a.example/old", NOW - timedelta(days=10)),
        ("Undated", "https://a.example/undated", None),
        ("Fresh", "https://a.example/fresh", NOW - timedelta(hours=2)),
    ))
    svc = _service(app, web)
    source = svc.add(kind="feed", url="https://a.example/feed", name="A")
    result = svc.fetch(source["id"])
    assert result == {"ok": True, "new": 1, "seen": 3}
    titles = [i["title"] for i in svc.items_since((NOW - timedelta(days=1)).isoformat())]
    assert titles == ["Fresh"]


def test_second_fetch_adds_only_new_entries(app, web):
    web.set("https://a.example/feed", _rss(("One", "https://a.example/1", NOW - timedelta(days=5))))
    svc = _service(app, web)
    source = svc.add(kind="feed", url="https://a.example/feed")
    svc.fetch(source["id"])
    web.set("https://a.example/feed", _rss(
        ("Two", "https://a.example/2", None),
        ("One", "https://a.example/1", NOW - timedelta(days=5)),
    ))
    assert svc.fetch(source["id"])["new"] == 1
    assert [i["title"] for i in svc.items_since((NOW - timedelta(hours=1)).isoformat())] == ["Two"]
    assert _events(app, "web_source.fetched") == ["web_source.fetched", "web_source.fetched"]


def test_failed_fetch_is_stored_and_backs_off(app, web):
    svc = _service(app, web)
    source = svc.add(kind="feed", url="https://down.example/feed")
    result = svc.fetch(source["id"])
    assert result["ok"] is False and "404" in result["error"]
    stored = svc.get(source["id"])
    assert stored["failures"] == 1 and "404" in stored["error"]
    now = datetime.now(timezone.utc)
    assert svc.due(now + timedelta(minutes=61)) == []  # doubled interval after one failure
    assert [s["id"] for s in svc.due(now + timedelta(minutes=121))] == [source["id"]]
    assert svc.problems() == [{"name": stored["name"], "error": stored["error"], "kind": "feed"}]


def test_due_skips_paused_sources_and_respects_intervals(app, web):
    web.set("https://a.example/feed", _rss())
    svc = _service(app, web)
    feed = svc.add(kind="feed", url="https://a.example/feed")
    paused = svc.add(kind="feed", url="https://b.example/feed")
    svc.update(paused["id"], enabled=False)
    assert [s["id"] for s in svc.due()] == [feed["id"]]
    svc.fetch(feed["id"])
    now = datetime.now(timezone.utc)
    assert svc.due(now + timedelta(minutes=30)) == []
    assert [s["id"] for s in svc.due(now + timedelta(minutes=61))] == [feed["id"]]


def test_watched_page_reports_a_change_once(app, web):
    web.set("https://shop.example/prices", "<h1>Prices</h1><p>Plan A: 5 EUR</p>")
    svc = _service(app, web)
    source = svc.add(kind="page", url="https://shop.example/prices", name="Shop prices")
    assert svc.fetch(source["id"])["new"] == 0  # first look is the baseline
    assert svc.fetch(source["id"])["new"] == 0  # unchanged
    web.set("https://shop.example/prices", "<h1>Prices</h1><p>Plan A: 7 EUR</p><p>Plan B: 9 EUR</p>")
    assert svc.fetch(source["id"])["new"] == 1
    item = svc.items_since((NOW - timedelta(hours=1)).isoformat())[0]
    assert "Shop prices" in item["title"]
    assert "Plan A: 7 EUR" in item["summary"] and "Plan B: 9 EUR" in item["summary"]


def test_news_search_entries(app, web):
    def news(query, n):
        assert query == "site:golem.de"
        return [{"title": "Headline", "url": "https://golem.de/x", "snippet": "Text",
                 "source": "Golem", "date": NOW.isoformat()},
                {"title": "", "url": "https://golem.de/empty"}]
    svc = _service(app, web, news)
    source = svc.add(kind="search", query="site:golem.de")
    assert source["platform"] == "news" and source["name"] == "site:golem.de"
    assert svc.fetch(source["id"])["new"] == 1  # dated today, so fresh on the first fetch
    item = svc.items_since((NOW - timedelta(hours=1)).isoformat())[0]
    assert item["summary"] == "Golem: Text" and item["kind"] == "search"


def test_news_search_outage_is_a_problem_not_a_crash(app, web):
    svc = _service(app, web, lambda q, n: [{"error": "News search failed: ratelimit"}])
    source = svc.add(kind="search", query="Obsidian plugins")
    result = svc.fetch(source["id"])
    assert result["ok"] is False and "ratelimit" in result["error"]


def test_fetch_due_continues_after_errors(app, web):
    web.set("https://ok.example/feed", _rss(("Fresh", "https://ok.example/1", NOW)))
    svc = _service(app, web)
    svc.add(kind="feed", url="https://down.example/feed")
    svc.add(kind="feed", url="https://ok.example/feed")
    assert svc.fetch_due() == {"fetched": 2, "new": 1, "failed": 1}


def test_prune_removes_old_entries(app, web):
    svc = _service(app, web)
    source = svc.add(kind="feed", url="https://a.example/feed")
    app.storage.execute(
        "INSERT INTO web_items (source_id, guid, title, fetched_at) VALUES (?, 'g', 'Old', ?)",
        (source["id"], "2020-01-01T00:00:00.000Z"),
    )
    assert svc.prune() == 1


def test_removing_a_source_removes_its_entries(app, web):
    web.set("https://a.example/feed", _rss(("Fresh", "https://a.example/1", NOW)))
    svc = _service(app, web)
    source = svc.add(kind="feed", url="https://a.example/feed")
    svc.fetch(source["id"])
    svc.remove(source["id"])
    assert app.storage.fetchone("SELECT COUNT(*) AS c FROM web_items")["c"] == 0


# ---- briefing integration -------------------------------------------------------

def _seed_items(app, web, per_source: dict[str, int], mode: dict[str, str] | None = None):
    svc = _service(app, web)
    for name, count in per_source.items():
        url = f"https://{name}.example/feed"
        web.set(url, _rss(*[(f"{name} {i}", f"https://{name}.example/{i}", NOW - timedelta(minutes=i))
                             for i in range(count)]))
        source = svc.add(kind="feed", url=url, name=name, mode=(mode or {}).get(name, "normal"))
        svc.fetch(source["id"])
    return svc


def test_briefing_has_sources_section_and_view(app, web):
    from mycelos.knowledge.briefing import build_briefing
    _seed_items(app, web, {"golem": 2})
    briefing = build_briefing(app)
    assert briefing["counts"]["web_items"] == 2
    assert "golem 0" in briefing["sections"]
    feed_views = [v for v in briefing["views"] if v["type"] == "feed"]
    assert feed_views and feed_views[0]["data"]["entries"][0]["url"] == "https://golem.example/0"


def test_briefing_limits_per_source_and_total(app, web):
    from mycelos.knowledge.briefing import gather_facts
    _seed_items(app, web, {"a": 5, "b": 5, "c": 5})
    app.memory.set("default", "system", "briefing_max_items", 7)
    items = gather_facts(app)["web_items"]
    assert len(items) == 7
    for name in ("a", "b", "c"):
        assert sum(1 for i in items if i["source"] == name) <= 3


def test_always_sources_come_first_and_are_not_cut_per_source(app, web):
    from mycelos.knowledge.briefing import gather_facts
    _seed_items(app, web, {"a": 5, "rel": 5}, mode={"rel": "always"})
    items = gather_facts(app)["web_items"]
    assert [i["source"] for i in items[:5]] == ["rel"] * 5
    assert len(items) == 8


def test_sections_can_be_switched_off(app, web):
    from mycelos.knowledge.briefing import build_briefing
    _seed_items(app, web, {"golem": 2})
    app.memory.set("default", "system", "briefing_sections", {"sources": False})
    briefing = build_briefing(app)
    assert briefing["counts"]["web_items"] == 0
    assert not [v for v in briefing["views"] if v["type"] == "feed"]


def test_paused_source_drops_out_of_the_briefing(app, web):
    from mycelos.knowledge.briefing import gather_facts
    svc = _seed_items(app, web, {"golem": 2})
    svc.update(svc.list()[0]["id"], enabled=False)
    assert gather_facts(app)["web_items"] == []


def test_broken_source_is_named_in_the_briefing(app, web):
    from mycelos.knowledge.briefing import build_briefing
    svc = _service(app, web)
    source = svc.add(kind="feed", url="https://down.example/feed", name="Down")
    svc.fetch(source["id"])
    briefing = build_briefing(app)
    assert "Down" in briefing["sections"]
    view = [v for v in briefing["views"] if v["type"] == "feed"][0]
    assert "Down" in view["reason"]


def test_entry_titles_cannot_inject_markdown_links(app, web):
    from mycelos.knowledge.briefing import _web_line
    line = _web_line({"title": "[Click](https://evil.example) *bold*", "url": "https://ok.example/a",
                      "source": "S"})
    assert line == "- [Click  https://evil.example   bold](https://ok.example/a) (S)"


def test_synthesis_prompt_frames_entries_as_data(app, web):
    from mycelos.knowledge.briefing import _build_synthesis_prompt, gather_facts
    _seed_items(app, web, {"golem": 1})
    prompt = _build_synthesis_prompt(app, gather_facts(app), "default")
    start, end = prompt.index("<briefing-data>"), prompt.index("</briefing-data>")
    assert start < prompt.index("golem 0") < end
