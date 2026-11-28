"""Briefing web sources: feeds, watched pages and news searches.

Every change goes through ``WebSourceService`` (audit + config generation).
Endpoints are plain ``def`` so the network work of ``discover`` and ``fetch``
runs in the thread pool, not on the event loop.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from mycelos.gateway.routers._helpers import resolve_user_id
from mycelos.knowledge.web_sources import WebSourceError, WebSourceService

router = APIRouter(prefix="/api/web-sources")


class WebSourceCreate(BaseModel):
    kind: Literal["feed", "page", "search"]
    name: str = Field(default="", max_length=300)
    url: str = Field(default="", max_length=2000)
    query: str = Field(default="", max_length=400)
    platform: str = Field(default="", max_length=20)
    mode: Literal["normal", "always"] = "normal"
    fetch: bool = True


class WebSourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=300)
    mode: Literal["normal", "always"] | None = None
    enabled: bool | None = None
    query: str | None = Field(default=None, max_length=400)


class DiscoverRequest(BaseModel):
    url: str = Field(max_length=2000)


def _service(request: Request) -> WebSourceService:
    return WebSourceService(request.app.state.mycelos, resolve_user_id(request))


def _invoke(fn):
    try:
        return fn()
    except WebSourceError as error:
        raise HTTPException(422, str(error)) from error


@router.get("")
def list_sources(request: Request):
    return {"sources": _service(request).list()}


@router.post("/discover")
def discover(body: DiscoverRequest, request: Request):
    """Find feeds for a page or profile URL. Read-only."""
    return _invoke(lambda: _service(request).discover(body.url))


@router.post("")
def add_source(body: WebSourceCreate, request: Request):
    service = _service(request)
    source = _invoke(lambda: service.add(
        kind=body.kind, name=body.name, url=body.url, query=body.query,
        platform=body.platform, mode=body.mode,
    ))
    if body.fetch:
        # First fetch right away, so the card shows whether it works. The
        # first fetch is the baseline; only fresh entries count as new.
        service.fetch(source["id"])
        source = service.get(source["id"])
    return source


@router.patch("/{source_id}")
def update_source(source_id: str, body: WebSourceUpdate, request: Request):
    return _invoke(lambda: _service(request).update(
        source_id, name=body.name, mode=body.mode, enabled=body.enabled, query=body.query,
    ))


@router.delete("/{source_id}")
def remove_source(source_id: str, request: Request):
    return _invoke(lambda: _service(request).remove(source_id))


@router.post("/{source_id}/fetch")
def fetch_source(source_id: str, request: Request):
    service = _service(request)
    result = _invoke(lambda: service.fetch(source_id))
    return {**result, "source": service.get(source_id)}


@router.get("/{source_id}/items")
def source_items(source_id: str, request: Request):
    """The latest entries of one source (also the baseline), newest first."""
    service = _service(request)
    _invoke(lambda: service.get(source_id))
    rows = service.db.fetchall(
        """SELECT title, url, summary, published_at, fetched_at, baseline
             FROM web_items WHERE source_id = ? AND user_id = ?
         ORDER BY COALESCE(published_at, fetched_at) DESC, id DESC LIMIT 10""",
        (source_id, service.user_id),
    )
    return {"items": [dict(r) for r in rows]}
