"""Briefing repairs and the web-source API.

* "Today" and ``briefing_time`` follow the user's time zone, not the
  server clock (Docker runs on UTC).
* Telegram delivery survives long briefings and Markdown it cannot parse.
* Settings, web sources, rebuild and test send over the gateway API.
* ``/briefing`` and the ``briefing_sources`` chat tool.
"""
from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest


@pytest.fixture
def app():
    from mycelos.app import App
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["MYCELOS_MASTER_KEY"] = "test-key-briefing-delivery"
        a = App(Path(tmp))
        a.initialize()
        yield a


# ---- time zone -------------------------------------------------------------------

def test_local_now_uses_user_timezone(app):
    from mycelos.knowledge.briefing import local_now
    app.memory.set("default", "system", "user.timezone", "Europe/Vienna")
    noon_utc = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    assert local_now(app, "default", noon_utc) == datetime(2026, 7, 1, 14, 0)


def test_local_day_rolls_over_at_local_midnight(app):
    from mycelos.knowledge.briefing import local_now
    app.memory.set("default", "system", "user.timezone", "Europe/Berlin")
    late_utc = datetime(2026, 11, 28, 23, 30, tzinfo=timezone.utc)  # 00:30 in Berlin
    assert local_now(app, "default", late_utc).date().isoformat() == "2026-11-29"


def test_unknown_timezone_falls_back_to_server_clock(app):
    from mycelos.knowledge.briefing import local_now
    app.memory.set("default", "system", "user.timezone", "Mars/Olympus")
    noon_utc = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    assert local_now(app, "default", noon_utc) == noon_utc.astimezone().replace(tzinfo=None)


def test_briefing_tick_uses_local_time(app):
    """07:30 in Vienna is 05:30 UTC in summer; a UTC server must send then."""
    from mycelos.scheduler.jobs import briefing_tick

    class Delivery:
        def __init__(self):
            self.sent = []

        def _default_channels(self):
            return ["chat", "telegram"]

        def dispatch(self, channel, text):
            self.sent.append(text)
            return True

    app.memory.set("default", "system", "briefing_enabled", True)
    app.memory.set("default", "system", "user.timezone", "Europe/Vienna")
    delivery = Delivery()
    early = datetime(2026, 7, 1, 5, 0, tzinfo=timezone.utc)   # 07:00 local
    assert briefing_tick(app, now=early, reminder_service=delivery)["sent"] is False
    due = datetime(2026, 7, 1, 5, 35, tzinfo=timezone.utc)    # 07:35 local
    assert briefing_tick(app, now=due, reminder_service=delivery)["sent"] is True
    assert app.memory.get("default", "system", "briefing_last_sent") == "2026-07-01"


# ---- Telegram delivery ------------------------------------------------------------

def _telegram_channel(app):
    app.storage.execute(
        "INSERT OR REPLACE INTO channels (id, channel_type, mode, status, config) "
        "VALUES ('telegram', 'telegram', 'polling', 'active', '{\"chat_id\": \"42\"}')"
    )


def test_telegram_falls_back_to_plain_text_and_splits(app, monkeypatch):
    from mycelos.channels import telegram as tg
    from mycelos.knowledge.reminder import ReminderService

    _telegram_channel(app)
    calls = []

    def fake_api(_app, method, payload, **kw):
        calls.append(payload)
        if payload.get("parse_mode") == "Markdown":
            return {"ok": False, "description": "Bad Request: can't parse entities"}
        return {"ok": True}

    monkeypatch.setattr(tg, "call_telegram_api", fake_api)
    text = ("- my_file_name *unbalanced\n" * 400).strip()  # > 4096 chars
    assert ReminderService(app)._send_telegram(text) is True
    plain = [c for c in calls if "parse_mode" not in c]
    assert len(plain) >= 2
    assert all(len(c["text"]) <= 4096 for c in calls)
    assert "*" not in plain[0]["text"]


def test_telegram_reports_failure_when_nothing_went_out(app, monkeypatch):
    from mycelos.channels import telegram as tg
    from mycelos.knowledge.reminder import ReminderService

    _telegram_channel(app)
    monkeypatch.setattr(tg, "call_telegram_api", lambda *a, **k: {"ok": False, "description": "nope"})
    assert ReminderService(app)._send_telegram("hello") is False


# ---- slash command and chat tool ----------------------------------------------

def test_briefing_slash_command_returns_text_and_views(app):
    from mycelos.chat.slash_commands import handle_slash_command
    events = handle_slash_command(app, "/briefing")
    assert isinstance(events, list) and events[0].type == "text"
    assert "/briefing refresh" in handle_slash_command(app, "/briefing nope")


def test_briefing_slash_refresh_rebuilds(app):
    from mycelos.chat.slash_commands import handle_slash_command
    handle_slash_command(app, "/briefing")
    handle_slash_command(app, "/briefing refresh")
    rows = app.storage.fetchall(
        "SELECT details FROM audit_events WHERE event_type = 'briefing.built' ORDER BY id"
    )
    assert len(rows) == 2 and '"rebuild": true' in rows[1]["details"]


def test_completer_knows_briefing():
    from mycelos.cli.completer import SLASH_COMMANDS
    assert "refresh" in SLASH_COMMANDS["/briefing"]["subs"]


def test_chat_tool_pause_by_name_and_remove(app):
    from mycelos.knowledge.web_sources import WebSourceService
    from mycelos.tools.briefing_sources import execute

    WebSourceService(app).add(kind="feed", url="https://www.golem.de/rss", name="Golem")
    context = {"app": app, "user_id": "default"}
    paused = execute({"action": "pause", "source": "golem"}, context)
    assert paused["updated"]["enabled"] is False
    assert execute({"action": "remove", "source": "nothing-like-it"}, context)["error"]
    assert execute({"action": "remove", "source": "Golem"}, context)["removed"]["name"] == "Golem"
    assert execute({"action": "list"}, context) == {"sources": []}


def test_chat_tool_is_registered():
    from mycelos.tools.registry import ToolRegistry
    ToolRegistry._ensure_initialized()
    assert "briefing_sources" in ToolRegistry._tools


# ---- gateway API ----------------------------------------------------------------

@pytest.fixture
def client():
    from starlette.testclient import TestClient
    from mycelos.gateway.server import create_app
    with tempfile.TemporaryDirectory() as tmp:
        data_dir = Path(tmp)
        os.environ["MYCELOS_MASTER_KEY"] = "test-key-briefing-web-api"
        from mycelos.app import App
        from mycelos.setup import web_init
        a = App(data_dir)
        a.initialize()
        web_init(a, api_key="sk-ant-api03-FAKETESTKEYBRIEFINGWEBAPI")
        fastapi_app = create_app(data_dir, no_scheduler=True, host="0.0.0.0", allow_insecure_bind=True)
        yield TestClient(fastapi_app)


def test_settings_roundtrip(client):
    resp = client.post("/api/briefing/settings", json={
        "sections": {"news": False}, "max_items": 5, "timezone": "Europe/Vienna",
        "x_bridge": "https://rsshub.local",
    })
    assert resp.status_code == 200
    data = client.get("/api/briefing/settings").json()
    assert data["sections"]["news"] is False and data["sections"]["tasks"] is True
    assert data["max_items"] == 5 and data["timezone"] == "Europe/Vienna"
    assert data["x_bridge"] == "https://rsshub.local"
    assert set(data["section_keys"]) == {"tasks", "reminders", "knowledge", "sources", "news", "insights"}


@pytest.mark.parametrize("body", [
    {"sections": {"weather": True}},
    {"sections": ["news"]},
    {"max_items": 0},
    {"max_items": 999},
    {"timezone": "Mars/Olympus"},
    {"x_bridge": "javascript:alert(1)"},
])
def test_settings_validation(client, body):
    assert client.post("/api/briefing/settings", json=body).status_code == 422


def test_web_source_crud_over_api(client):
    created = client.post("/api/web-sources", json={"kind": "search", "query": "EU AI Act", "fetch": False})
    assert created.status_code == 200
    source = created.json()
    assert source["kind"] == "search"
    listed = client.get("/api/web-sources").json()["sources"]
    assert [s["id"] for s in listed] == [source["id"]]
    patched = client.patch(f"/api/web-sources/{source['id']}", json={"mode": "always", "enabled": False})
    assert patched.json()["mode"] == "always" and patched.json()["enabled"] is False
    assert client.get(f"/api/web-sources/{source['id']}/items").json() == {"items": []}
    assert client.delete(f"/api/web-sources/{source['id']}").status_code == 200
    assert client.get("/api/web-sources").json()["sources"] == []


def test_web_source_errors_are_422(client):
    assert client.post("/api/web-sources", json={"kind": "feed", "url": "ftp://x"}).status_code == 422
    assert client.patch("/api/web-sources/nope", json={"enabled": True}).status_code == 422
    assert client.post("/api/web-sources", json={"kind": "rss", "url": "https://x"}).status_code == 422


def test_send_now_without_telegram_is_409(client):
    resp = client.post("/api/briefing/send-now")
    assert resp.status_code == 409 and resp.json()["reason"] == "telegram_not_configured"


def test_rebuild_returns_briefing(client):
    first = client.get("/api/briefing/today").json()
    again = client.post("/api/briefing/rebuild").json()
    assert again["date"] == first["date"] and "web_items" in again["counts"]
