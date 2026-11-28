"""Briefing settings in a real browser: find a feed, add it, switch it off, add a topic.

Local API only; the web is a fake fetcher, no provider requests.
"""
from __future__ import annotations

from pathlib import Path
import socket
import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

from mycelos.app import App
from tests.browser_i18n import add_i18n_route

SHARED = Path(__file__).resolve().parents[1] / "src/mycelos/frontend/shared"

RSS = ("<rss version='2.0'><channel><title>Example Blog</title>"
       "<item><title>Post one</title><link>https://blog.example.org/1</link></item>"
       "<item><title>Post two</title><link>https://blog.example.org/2</link></item>"
       "</channel></rss>")
PAGES = {
    "https://blog.example.org": "<title>Example Blog</title><link rel='alternate' type='application/rss+xml' href='/feed'>",
    "https://blog.example.org/feed": RSS,
}


@pytest.fixture
def settings_server(tmp_path, monkeypatch):
    from mycelos.knowledge import feeds
    from mycelos.gateway.routers.briefing import router as briefing_router
    from mycelos.gateway.routers.web_sources import router as web_router

    def fake_get(url, max_body):
        body = PAGES.get(url.rstrip("/")) if url.rstrip("/") in PAGES else PAGES.get(url)
        if body is None:
            return {"status": 404, "headers": {}, "body": ""}
        return {"status": 200, "headers": {}, "body": body}

    monkeypatch.setattr(feeds, "_default_get", fake_get)
    monkeypatch.setattr("mycelos.connectors.search_tools.search_news",
                        lambda q, max_results=5: [{"title": f"News about {q}", "url": "https://news.example/1"}])
    app = App(tmp_path / "data")
    app.initialize()
    api = FastAPI()
    api.state.mycelos = app
    api.include_router(briefing_router)
    api.include_router(web_router)
    add_i18n_route(api, "de")
    from mycelos.i18n import set_language
    set_language("de")

    @api.get("/")
    def host():
        return HTMLResponse('''<!doctype html><html lang="de"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
        <script src="/shared/i18n.js"></script><script defer src="/shared/briefing-settings.js"></script>
        <body style="margin:16px;font-family:system-ui"><main style="max-width:760px;margin:auto">
        <mycelos-briefing embedded></mycelos-briefing></main></body></html>''')

    api.mount("/shared", StaticFiles(directory=str(SHARED)))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(api, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(.02)
    assert server.started
    yield f"http://127.0.0.1:{port}", app
    server.should_exit = True
    thread.join(timeout=5)
    sock.close()
    set_language("en")


def test_find_add_pause_and_topic(page, settings_server):
    from playwright.sync_api import expect
    url, app = settings_server
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.set_default_timeout(8000)
    page.goto(url)
    panel = page.locator("mycelos-briefing")
    expect(panel.get_by_role("heading", name="Daily Briefing")).to_be_visible()
    expect(panel.get_by_text("Noch keine Webquellen.")).to_be_visible()

    panel.get_by_label("Seite, Feed oder Profil").fill("blog.example.org")
    panel.get_by_role("button", name="Feed suchen").click()
    expect(panel.get_by_text("Post one")).to_be_visible()
    panel.get_by_role("button", name="Diesen Feed hinzufügen").click()
    expect(panel.get_by_text("Example Blog hinzugefügt.")).to_be_visible()
    row = panel.locator("ul.sources li").first
    expect(row).to_contain_text("Zuletzt abgerufen")

    row.get_by_label("An").uncheck()
    expect(panel.locator("ul.sources li.off")).to_have_count(1)
    assert app.storage.fetchone("SELECT enabled FROM web_sources")["enabled"] == 0

    panel.get_by_label("Thema", exact=True).fill("EU AI Act")
    panel.get_by_role("button", name="Thema hinzufügen").click()
    expect(panel.get_by_text("EU AI Act hinzugefügt.")).to_be_visible()

    panel.get_by_label("Neu aus deinen Quellen (Feeds, Seiten, Social)").uncheck()
    panel.get_by_role("button", name="Speichern").click()
    expect(panel.get_by_text("Gespeichert.")).to_be_visible()
    sections = app.memory.get("default", "system", "briefing_sections")
    assert sections["sources"] is False
    assert app.memory.get("default", "system", "user.timezone")  # browser zone saved
    assert errors == []


def test_fits_a_phone(page, settings_server):
    url, _ = settings_server
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(url)
    page.locator("mycelos-briefing").get_by_role("button", name="Speichern").wait_for()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
