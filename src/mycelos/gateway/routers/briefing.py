"""Morning briefing endpoints — today's briefing and its settings.

Settings live in memory scope (content state, not declarative config):
``briefing_enabled``, ``briefing_time``, ``auto_ingest_enabled``,
``briefing_sections``, ``briefing_max_items``, ``briefing_x_bridge`` and
the user's ``user.timezone``. Every settings change is audited
(Constitution Rule 1); no config generation is required (Rule 2 covers
declarative tables only). The web sources themselves are declarative and
live in ``routers/web_sources.py``.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from mycelos.gateway.routers._helpers import resolve_user_id

router = APIRouter()

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


# Plain ``def``: building the briefing makes one LLM call, which must not
# block the event loop (and with it every other request).
@router.get("/api/briefing/today")
def briefing_today(request: Request) -> dict[str, Any]:
    """Return today's briefing — cached for the day, else freshly built."""
    from mycelos.knowledge.briefing import get_or_build_briefing

    mycelos = request.app.state.mycelos
    return get_or_build_briefing(mycelos, resolve_user_id(request))


@router.get("/api/briefing/first-message")
def briefing_first_message(request: Request) -> dict[str, Any]:
    """The briefing as the first web-chat message of the day.

    ``show`` is true until the client confirms it showed the briefing
    (``POST /api/briefing/first-message/shown``). Read-only, so a badge
    poll or a reload never consumes the day's briefing.
    """
    from mycelos.knowledge.briefing import first_message

    mycelos = request.app.state.mycelos
    return first_message(mycelos, resolve_user_id(request))


@router.post("/api/briefing/first-message/shown")
async def briefing_first_message_shown(request: Request) -> dict[str, Any]:
    """Mark today's briefing as shown in the web chat. Audited."""
    from mycelos.knowledge.briefing import mark_first_message_shown

    mycelos = request.app.state.mycelos
    return {"shown": mark_first_message_shown(mycelos, resolve_user_id(request))}


@router.post("/api/briefing/rebuild")
def briefing_rebuild(request: Request) -> dict[str, Any]:
    """Build today's briefing again, after fetching due web sources."""
    from mycelos.knowledge.briefing import get_or_build_briefing
    from mycelos.knowledge.web_sources import WebSourceService

    mycelos = request.app.state.mycelos
    user_id = resolve_user_id(request)
    WebSourceService(mycelos, user_id).fetch_due(budget_seconds=30.0)
    return get_or_build_briefing(mycelos, user_id, rebuild=True)


@router.post("/api/briefing/send-now")
def briefing_send_now(request: Request) -> Any:
    """Send today's briefing to Telegram now, to check that delivery works.

    Does not mark the day as sent: the scheduled briefing still goes out.
    Audited.
    """
    from mycelos.knowledge.briefing import get_or_build_briefing
    from mycelos.knowledge.reminder import ReminderService

    mycelos = request.app.state.mycelos
    user_id = resolve_user_id(request)
    service = ReminderService(mycelos)
    if "telegram" not in service._default_channels():
        return JSONResponse({"sent": False, "reason": "telegram_not_configured"}, status_code=409)
    briefing = get_or_build_briefing(mycelos, user_id)
    sent = service.dispatch("telegram", briefing["markdown"])
    try:
        mycelos.audit.log("briefing.test_sent", user_id=user_id,
                          details={"date": briefing["date"], "sent": bool(sent)})
    except Exception:
        pass
    if not sent:
        return JSONResponse({"sent": False, "reason": "dispatch_failed"}, status_code=502)
    return {"sent": True}


def _timezone_name(mycelos: Any, user_id: str) -> str | None:
    try:
        name = mycelos.memory.get(user_id, "system", "user.timezone")
    except Exception:
        name = None
    return str(name) if name else None


@router.get("/api/briefing/settings")
async def briefing_get_settings(request: Request) -> dict[str, Any]:
    from mycelos.knowledge.briefing import (
        DEFAULT_BRIEFING_TIME,
        MAX_ITEMS_LIMIT,
        SECTIONS,
        briefing_settings,
        local_now,
    )

    mycelos = request.app.state.mycelos
    user_id = resolve_user_id(request)
    settings = briefing_settings(mycelos, user_id)
    telegram = False
    try:
        from mycelos.knowledge.reminder import ReminderService
        telegram = "telegram" in ReminderService(mycelos)._default_channels()
    except Exception:
        telegram = False
    return {
        "enabled": bool(mycelos.memory.get(user_id, "system", "briefing_enabled")),
        "time": mycelos.memory.get(user_id, "system", "briefing_time")
        or DEFAULT_BRIEFING_TIME,
        "auto_ingest_enabled": bool(
            mycelos.memory.get(user_id, "system", "auto_ingest_enabled")
        ),
        "last_sent": mycelos.memory.get(user_id, "system", "briefing_last_sent"),
        "sections": settings["sections"],
        "section_keys": list(SECTIONS),
        "max_items": settings["max_items"],
        "max_items_limit": MAX_ITEMS_LIMIT,
        "timezone": _timezone_name(mycelos, user_id),
        "local_time": local_now(mycelos, user_id).strftime("%H:%M"),
        "x_bridge": mycelos.memory.get(user_id, "system", "briefing_x_bridge") or "",
        "telegram_configured": telegram,
    }


@router.post("/api/briefing/settings")
async def briefing_set_settings(request: Request) -> Any:
    """Update briefing/auto-ingest settings. Audited."""
    mycelos = request.app.state.mycelos
    user_id = resolve_user_id(request)
    try:
        body = await request.json()
    except Exception:
        body = {}

    changes: dict[str, Any] = {}
    if "time" in body:
        time_str = str(body["time"])
        if not _TIME_RE.match(time_str):
            return JSONResponse(
                {"error": f"Invalid time '{time_str}' — expected HH:MM (24h)"},
                status_code=422,
            )
        changes["briefing_time"] = time_str
    if "enabled" in body:
        changes["briefing_enabled"] = bool(body["enabled"])
    if "auto_ingest_enabled" in body:
        changes["auto_ingest_enabled"] = bool(body["auto_ingest_enabled"])
    if "sections" in body:
        from mycelos.knowledge.briefing import SECTIONS
        raw = body["sections"]
        if not isinstance(raw, dict) or any(k not in SECTIONS for k in raw):
            return JSONResponse(
                {"error": "sections must map known section names to true/false"},
                status_code=422,
            )
        current = mycelos.memory.get(user_id, "system", "briefing_sections")
        merged = dict(current) if isinstance(current, dict) else {}
        merged.update({k: bool(v) for k, v in raw.items()})
        changes["briefing_sections"] = merged
    if "max_items" in body:
        from mycelos.knowledge.briefing import MAX_ITEMS_LIMIT
        try:
            max_items = int(body["max_items"])
        except (TypeError, ValueError):
            max_items = 0
        if not 1 <= max_items <= MAX_ITEMS_LIMIT:
            return JSONResponse(
                {"error": f"max_items must be between 1 and {MAX_ITEMS_LIMIT}"},
                status_code=422,
            )
        changes["briefing_max_items"] = max_items
    if "timezone" in body:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        name = str(body["timezone"] or "").strip()
        try:
            if not name or len(name) > 64:
                raise ValueError(name)
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            return JSONResponse({"error": f"Unknown timezone '{name[:64]}'"}, status_code=422)
        changes["user.timezone"] = name
    if "x_bridge" in body:
        from mycelos.knowledge.feeds import safe_url
        raw_bridge = str(body["x_bridge"] or "").strip()
        bridge = safe_url(raw_bridge) if raw_bridge else ""
        if raw_bridge and not bridge:
            return JSONResponse({"error": "x_bridge must be an http(s) URL"}, status_code=422)
        changes["briefing_x_bridge"] = bridge

    if not changes:
        return JSONResponse(
            {"error": "No settings provided — accepted keys: enabled, time, "
                      "auto_ingest_enabled, sections, max_items, timezone, x_bridge"},
            status_code=422,
        )

    for key, value in changes.items():
        mycelos.memory.set(user_id, "system", key, value, created_by="user")

    try:
        mycelos.audit.log(
            "briefing.settings.updated", user_id=user_id, details=changes,
        )
    except Exception:
        pass

    return {"updated": sorted(changes)}
