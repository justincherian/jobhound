"""Shared web helpers: templates, flash messages via query string, unread bell count."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

from app.db import session_scope
from app.models import Notification

WEB = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(WEB / "templates"))


def safe_href(url) -> str:
    """Only http(s) URLs become links; anything else (javascript:, data:) becomes '#'."""
    u = (url or "").strip()
    return u if u.lower().startswith(("http://", "https://")) else "#"


templates.env.filters["safe_href"] = safe_href


def rt(request: Request):
    return request.app.state.runtime


PERSON_COOKIE = "jh_person"


def current_person(request: Request, s) -> tuple[Any, list[Any]]:
    """(selected person Resume or None for everyone, all people). ?person=<id>|all wins over the cookie."""
    from app.resume.suggest import people

    everyone = people(s)
    raw = request.query_params.get("person", request.cookies.get(PERSON_COOKIE, ""))
    if raw and raw != "all":
        try:
            rid = int(raw)
        except ValueError:
            rid = None
        for p in everyone:
            if p.id == rid:
                return p, everyone
    return None, everyone


def remember_person(request: Request, response) -> None:
    raw = request.query_params.get("person")
    if raw is not None:
        response.set_cookie(PERSON_COOKIE, raw, max_age=365 * 86400, samesite="lax", httponly=True)


def render(request: Request, name: str, ctx: dict[str, Any] | None = None, status_code: int = 200):
    ctx = dict(ctx or {})
    try:
        with session_scope(rt(request).sm) as s:
            ctx.setdefault("unread", s.scalar(select(func.count(Notification.id)).where(Notification.read.is_(False))) or 0)
    except Exception:
        ctx.setdefault("unread", 0)
    ctx.setdefault("msg", request.query_params.get("msg"))
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
