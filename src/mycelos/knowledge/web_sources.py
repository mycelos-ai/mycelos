"""Briefing web sources: feeds, watched pages and news searches.

Three kinds, one table (``web_sources``):

* ``feed``   — RSS, Atom or JSON Feed. Bluesky, Mastodon and YouTube
  profiles are feeds too (``platform`` says which). X works only through a
  self-hosted bridge (memory key ``briefing_x_bridge``) and is experimental.
* ``page``   — a page without a feed. Its main text is compared on every
  fetch; a change becomes one entry. No LLM.
* ``search`` — a daily news search (DuckDuckGo via ``search_news``), for a
  topic or ``site:domain``.

Sources are declarative state: every add, change and removal is audited and
creates a config generation (Constitution Rules 1 and 2). Fetches write
content (``web_items``, kept ``RETENTION_DAYS``) and fetch bookkeeping
(``web_source_state``); each fetch is audited too.
"""

from __future__ import annotations

import difflib
import hashlib
import logging
import time as _time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlsplit

from mycelos.i18n import t
from mycelos.knowledge import feeds

logger = logging.getLogger("mycelos.web_sources")

KINDS = ("feed", "page", "search")
MODES = ("normal", "always")
PLATFORMS = ("web", "bluesky", "mastodon", "youtube", "x", "news")
RETENTION_DAYS = 14
MAX_NAME = 120
MAX_QUERY = 200
MAX_SOURCES = 100
SEARCH_RESULTS = 8
# Minutes between fetches, per kind. Searches run once a day.
INTERVAL_MINUTES = {"feed": 60, "page": 360, "search": 1440}
# A first fetch keeps only what is this fresh as "new"; the rest is the
# baseline and never shows in a briefing.
FIRST_FETCH_FRESH_HOURS = 48


class WebSourceError(ValueError):
    """A request about a web source that cannot be done (shown to the user)."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


class WebSourceService:
    """CRUD and fetching for one user's web sources."""

    def __init__(
        self,
        app: Any,
        user_id: str = "default",
        *,
        get: feeds.Fetcher | None = None,
        news_search: Callable[[str, int], list[dict]] | None = None,
    ) -> None:
        self.app = app
        self.db = app.storage
        self.user_id = user_id
        self._get = get
        self._news_search = news_search

    # ---- reading -------------------------------------------------------

    def list(self) -> list[dict]:
        rows = self.db.fetchall(
            """SELECT s.*, st.last_fetch, st.last_ok, st.error, st.failures
                 FROM web_sources s LEFT JOIN web_source_state st ON st.source_id = s.id
                WHERE s.user_id = ? ORDER BY s.created_at, s.id""",
            (self.user_id,),
        )
        return [self._decode(r) for r in rows]

    def get(self, source_id: str) -> dict:
        row = self.db.fetchone(
            """SELECT s.*, st.last_fetch, st.last_ok, st.error, st.failures
                 FROM web_sources s LEFT JOIN web_source_state st ON st.source_id = s.id
                WHERE s.id = ? AND s.user_id = ?""",
            (source_id, self.user_id),
        )
        if not row:
            raise WebSourceError(t("web_sources.error.not_found"))
        return self._decode(row)

    def find(self, name_or_id: str) -> dict | None:
        """A source by id, exact name or unique name fragment (case-insensitive)."""
        needle = (name_or_id or "").strip().lower()
        if not needle:
            return None
        sources = self.list()
        for s in sources:
            if s["id"] == name_or_id or s["name"].lower() == needle:
                return s
        hits = [s for s in sources if needle in s["name"].lower() or needle in s["url"].lower()]
        return hits[0] if len(hits) == 1 else None

    @staticmethod
    def _decode(row: dict) -> dict:
        out = dict(row)
        out["enabled"] = bool(out.get("enabled"))
        out["failures"] = int(out.get("failures") or 0)
        out["experimental"] = out.get("platform") == "x"
        return out

    # ---- changing (declarative) ------------------------------------------

    def add(
        self,
        *,
        kind: str,
        name: str = "",
        url: str = "",
        query: str = "",
        platform: str = "",
        mode: str = "normal",
    ) -> dict:
        kind = (kind or "").strip()
        if kind not in KINDS:
            raise WebSourceError(t("web_sources.error.unknown_kind"))
        if mode not in MODES:
            raise WebSourceError(t("web_sources.error.unknown_mode"))
        count = self.db.fetchone(
            "SELECT COUNT(*) AS c FROM web_sources WHERE user_id = ?", (self.user_id,)
        )
        if count and count["c"] >= MAX_SOURCES:
            raise WebSourceError(t("web_sources.error.too_many", max=MAX_SOURCES))
        name = feeds.plain_text(name, MAX_NAME)
        query = feeds.plain_text(query, MAX_QUERY)
        if kind == "search":
            if not query:
                raise WebSourceError(t("web_sources.error.query_required"))
            url = ""
            platform = "news"
            name = name or query
        else:
            url = feeds.safe_url(feeds.normalize_url(url))
            if not url:
                raise WebSourceError(t("web_sources.error.url_required"))
            platform = platform if platform in PLATFORMS else feeds.platform_for(url)
            name = name or (urlsplit(url).hostname or url)
            dup = self.db.fetchone(
                "SELECT id FROM web_sources WHERE user_id = ? AND url = ? AND kind = ?",
                (self.user_id, url, kind),
            )
            if dup:
                raise WebSourceError(t("web_sources.error.duplicate"))
        source_id = uuid.uuid4().hex[:12]
        self.db.execute(
            """INSERT INTO web_sources (id, user_id, name, kind, platform, url, query, mode)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (source_id, self.user_id, name, kind, platform, url, query, mode),
        )
        self._changed("web_source.added", source_id,
                      {"kind": kind, "platform": platform, "name": name},
                      f"Briefing source added: {name}")
        return self.get(source_id)

    def update(
        self,
        source_id: str,
        *,
        name: str | None = None,
        mode: str | None = None,
        enabled: bool | None = None,
        query: str | None = None,
    ) -> dict:
        source = self.get(source_id)
        changes: dict[str, Any] = {}
        if name is not None:
            clean = feeds.plain_text(name, MAX_NAME)
            if not clean:
                raise WebSourceError(t("web_sources.error.name_required"))
            changes["name"] = clean
        if mode is not None:
            if mode not in MODES:
                raise WebSourceError(t("web_sources.error.unknown_mode"))
            changes["mode"] = mode
        if enabled is not None:
            changes["enabled"] = 1 if enabled else 0
        if query is not None:
            if source["kind"] != "search":
                raise WebSourceError(t("web_sources.error.query_only_search"))
            clean = feeds.plain_text(query, MAX_QUERY)
            if not clean:
                raise WebSourceError(t("web_sources.error.query_required"))
            changes["query"] = clean
        if not changes:
            return source
        sets = ", ".join(f"{k} = ?" for k in changes)
        self.db.execute(
            f"UPDATE web_sources SET {sets} WHERE id = ? AND user_id = ?",
            (*changes.values(), source_id, self.user_id),
        )
        self._changed("web_source.updated", source_id, changes,
                      f"Briefing source changed: {changes.get('name', source['name'])}")
        return self.get(source_id)

    def remove(self, source_id: str) -> dict:
        source = self.get(source_id)
        self.db.execute("DELETE FROM web_sources WHERE id = ? AND user_id = ?",
                        (source_id, self.user_id))
        self.db.execute("DELETE FROM web_source_state WHERE source_id = ?", (source_id,))
        self.db.execute("DELETE FROM web_items WHERE source_id = ? AND user_id = ?",
                        (source_id, self.user_id))
        self._changed("web_source.removed", source_id, {"name": source["name"]},
                      f"Briefing source removed: {source['name']}")
        return source

    def _changed(self, event: str, source_id: str, details: dict, description: str) -> None:
        """Audit every mutation and record a config generation (Rules 1 and 2)."""
        audit = getattr(self.app, "audit", None)
        if audit is not None:
            audit.log(event, user_id=self.user_id, details={"source": source_id, **details})
        notifier = getattr(self.app, "config_notifier", None)
        if notifier is not None:
            notifier.notify_change(description, "web_source")

    # ---- discovery -------------------------------------------------------

    def x_bridge(self) -> str | None:
        try:
            value = self.app.memory.get(self.user_id, "system", "briefing_x_bridge")
        except Exception:
            return None
        return feeds.safe_url(value) or None

    def discover(self, url: str) -> dict:
        try:
            return feeds.discover(url, self._get, x_bridge=self.x_bridge())
        except feeds.FetchError as exc:
            raise WebSourceError(str(exc)) from exc

    # ---- fetching --------------------------------------------------------

    def due(self, now: datetime | None = None) -> list[dict]:
        """Enabled sources whose interval has passed (failing ones back off)."""
        now = now or _now()
        out: list[dict] = []
        for source in self.list():
            if not source["enabled"]:
                continue
            last = source.get("last_fetch")
            if not last:
                out.append(source)
                continue
            try:
                last_dt = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
            except ValueError:
                out.append(source)
                continue
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            minutes = INTERVAL_MINUTES[source["kind"]]
            # Back off after repeated failures, at most one day.
            minutes = min(1440, minutes * (2 ** min(source["failures"], 5)))
            if now - last_dt >= timedelta(minutes=minutes):
                out.append(source)
        return out

    def fetch_due(self, budget_seconds: float = 60.0, now: datetime | None = None) -> dict:
        """Fetch every due source within a time budget. Never raises."""
        started = _time.monotonic()
        done, new, failed = 0, 0, 0
        for source in self.due(now):
            if _time.monotonic() - started > budget_seconds:
                break
            result = self.fetch(source["id"])
            done += 1
            new += result.get("new", 0)
            failed += 0 if result.get("ok") else 1
        self.prune()
        return {"fetched": done, "new": new, "failed": failed}

    def fetch(self, source_id: str) -> dict:
        """Fetch one source now. Errors are stored on the source, not raised."""
        source = self.get(source_id)
        state = self.db.fetchone(
            "SELECT * FROM web_source_state WHERE source_id = ?", (source_id,)
        ) or {}
        first = not state.get("last_ok")
        now = _iso(_now())
        try:
            if source["kind"] == "feed":
                feed = feeds.fetch_feed(source["url"], self._get)
                items = [i.as_dict() for i in feed.items]
                fingerprint, text = state.get("fingerprint"), state.get("page_text")
            elif source["kind"] == "page":
                items, fingerprint, text = self._fetch_page(source, state)
            else:
                items = self._fetch_search(source)
                fingerprint, text = state.get("fingerprint"), state.get("page_text")
        except (feeds.FetchError, feeds.FeedError, WebSourceError) as exc:
            return self._failed(source, state, now, str(exc))
        except Exception as exc:  # never let one source stop the others
            logger.warning("web source %s fetch failed", source_id, exc_info=True)
            return self._failed(source, state, now, type(exc).__name__)

        new = self._store_items(source, items, first)
        self.db.execute(
            """INSERT INTO web_source_state (source_id, last_fetch, last_ok, error, failures,
                                             fingerprint, page_text)
               VALUES (?, ?, ?, NULL, 0, ?, ?)
               ON CONFLICT(source_id) DO UPDATE SET last_fetch = excluded.last_fetch,
                   last_ok = excluded.last_ok, error = NULL, failures = 0,
                   fingerprint = excluded.fingerprint, page_text = excluded.page_text""",
            (source_id, now, now, fingerprint, text),
        )
        self._audit_fetch(source_id, {"ok": True, "new": new, "seen": len(items)})
        return {"ok": True, "new": new, "seen": len(items)}

    def _failed(self, source: dict, state: dict, now: str, error: str) -> dict:
        error = feeds.plain_text(error, 300) or "fetch failed"
        failures = int(state.get("failures") or 0) + 1
        self.db.execute(
            """INSERT INTO web_source_state (source_id, last_fetch, error, failures)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(source_id) DO UPDATE SET last_fetch = excluded.last_fetch,
                   error = excluded.error, failures = excluded.failures""",
            (source["id"], now, error, failures),
        )
        self._audit_fetch(source["id"], {"ok": False, "error": error, "failures": failures})
        return {"ok": False, "new": 0, "error": error}

    def _audit_fetch(self, source_id: str, details: dict) -> None:
        audit = getattr(self.app, "audit", None)
        if audit is None:
            return
        try:
            audit.log("web_source.fetched", user_id=self.user_id,
                      details={"source": source_id, **details})
        except Exception:
            logger.debug("audit log failed for web_source.fetched", exc_info=True)

    def _fetch_page(self, source: dict, state: dict) -> tuple[list[dict], str, str]:
        response = feeds.fetch_url(source["url"], feeds.MAX_PAGE_BODY, self._get)
        text = feeds.page_text(response["body"])
        if not text:
            raise WebSourceError(t("web_sources.error.no_text"))
        fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
        old_fp, old_text = state.get("fingerprint"), state.get("page_text") or ""
        if not old_fp or old_fp == fingerprint:
            return [], fingerprint, text
        added = [
            line[1:].strip() for line in difflib.unified_diff(
                old_text.splitlines(), text.splitlines(), lineterm="", n=0)
            if line.startswith("+") and not line.startswith("+++") and line[1:].strip()
        ]
        summary = " · ".join(added)[: feeds.MAX_SUMMARY] if added else ""
        item = {
            "guid": fingerprint,
            "title": t("web_sources.page_changed", name=source["name"]),
            "url": source["url"],
            "summary": feeds.plain_text(summary) if summary else t("web_sources.page_changed_removed"),
            "published": _iso(_now()),
        }
        return [item], fingerprint, text

    def _fetch_search(self, source: dict) -> list[dict]:
        search = self._news_search
        if search is None:
            from mycelos.connectors.search_tools import search_news as search
        results = search(source["query"], SEARCH_RESULTS) or []
        errors = [r.get("error") for r in results if isinstance(r, dict) and r.get("error")]
        if errors and len(errors) == len(results):
            raise WebSourceError(t("web_sources.error.search_unavailable", error=errors[0]))
        items: list[dict] = []
        for r in results:
            if not isinstance(r, dict) or r.get("error"):
                continue
            url = feeds.safe_url(r.get("url"))
            title = feeds.plain_text(r.get("title"), feeds.MAX_TITLE)
            if not title:
                continue
            outlet = feeds.plain_text(r.get("source"), 80)
            summary = feeds.plain_text(r.get("snippet"))
            items.append({
                "guid": url or title, "title": title, "url": url,
                "summary": f"{outlet}: {summary}" if outlet and summary else (summary or outlet),
                "published": feeds.parse_date(r.get("date")),
            })
        return items

    def _store_items(self, source: dict, items: list[dict], first: bool) -> int:
        fresh_after = _iso(_now() - timedelta(hours=FIRST_FETCH_FRESH_HOURS))
        new = 0
        for item in items:
            baseline = 0
            if first:
                published = item.get("published")
                baseline = 0 if (published and published >= fresh_after) else 1
            cursor = self.db.execute(
                """INSERT OR IGNORE INTO web_items
                       (source_id, user_id, guid, title, url, summary, published_at, baseline)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (source["id"], self.user_id, str(item["guid"])[:500], item["title"],
                 item.get("url") or "", item.get("summary") or "", item.get("published"),
                 baseline),
            )
            if cursor.rowcount and not baseline:
                new += 1
        return new

    def prune(self) -> int:
        cutoff = _iso(_now() - timedelta(days=RETENTION_DAYS))
        cursor = self.db.execute(
            "DELETE FROM web_items WHERE user_id = ? AND fetched_at < ?",
            (self.user_id, cutoff),
        )
        return cursor.rowcount or 0

    # ---- briefing ---------------------------------------------------------

    def items_since(self, since: str, *, kinds: tuple[str, ...] = KINDS, limit: int = 200) -> list[dict]:
        """Non-baseline entries of enabled sources fetched since ``since``."""
        marks = ",".join("?" for _ in kinds)
        rows = self.db.fetchall(
            f"""SELECT i.title, i.url, i.summary, i.published_at, i.fetched_at,
                       s.id AS source_id, s.name AS source, s.kind, s.platform, s.mode
                  FROM web_items i JOIN web_sources s ON s.id = i.source_id
                 WHERE i.user_id = ? AND s.enabled = 1 AND i.baseline = 0
                   AND i.fetched_at >= ? AND s.kind IN ({marks})
              ORDER BY COALESCE(i.published_at, i.fetched_at) DESC, i.id DESC
                 LIMIT ?""",
            (self.user_id, _sql_ts(since), *kinds, limit),
        )
        return [dict(r) for r in rows]

    def problems(self) -> list[dict]:
        """Enabled sources whose last fetch failed."""
        return [
            {"name": s["name"], "error": s.get("error") or "", "kind": s["kind"]}
            for s in self.list() if s["enabled"] and s.get("error")
        ]


def _sql_ts(value: str) -> str:
    """``fetched_at`` is stored as ``...T..:..:..sssZ``; compare like with like."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def snapshot(storage: Any) -> list[dict]:
    """The declarative part of web sources, for config generations."""
    return [
        {k: row[k] for k in ("id", "user_id", "name", "kind", "platform", "url",
                             "query", "mode", "enabled", "created_at")}
        for row in storage.fetchall("SELECT * FROM web_sources ORDER BY id")
    ]


def restore(storage: Any, sources: list[dict]) -> None:
    """Restore web sources from a snapshot. Entries of removed sources go too."""
    storage.execute("DELETE FROM web_sources")
    for s in sources or []:
        storage.execute(
            """INSERT INTO web_sources (id, user_id, name, kind, platform, url, query,
                                        mode, enabled, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (s["id"], s.get("user_id", "default"), s["name"], s["kind"],
             s.get("platform", "web"), s.get("url", ""), s.get("query", ""),
             s.get("mode", "normal"), int(s.get("enabled", 1)),
             s.get("created_at") or _iso(_now())),
        )
    storage.execute("DELETE FROM web_items WHERE source_id NOT IN (SELECT id FROM web_sources)")
    storage.execute(
        "DELETE FROM web_source_state WHERE source_id NOT IN (SELECT id FROM web_sources)"
    )
