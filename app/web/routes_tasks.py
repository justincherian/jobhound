"""Live task cards, the activity pill and the Tasks page."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.web.common import render, rt, templates

router = APIRouter()


@router.get("/tasks/badge", response_class=HTMLResponse)
def badge(request: Request):
    reg = rt(request).registry
    return templates.TemplateResponse(request, "_task_badge.html", {"n": reg.running_count()})


@router.get("/tasks/{tid}/card", response_class=HTMLResponse)
def card(request: Request, tid: str):
    t = rt(request).registry.get(tid)
    resp = templates.TemplateResponse(request, "_task_card.html", {"t": t})
    if t is not None and not t.running and t.refresh and t.ok and request.headers.get("HX-Request"):
        resp.headers["HX-Refresh"] = "true"  # e.g. the review page: show the parsed fields
    return resp


@router.get("/tasks/{tid}.json")
def as_json(request: Request, tid: str):
    t = rt(request).registry.get(tid)
    return JSONResponse(t.as_dict() if t else {"id": tid, "missing": True}, status_code=200 if t else 404)


@router.post("/tasks/{tid}/retry")
def retry(request: Request, tid: str):
    r = rt(request)
    t = r.registry.get(tid)
    if t is None or t.running or not t.retry:
        return RedirectResponse(request.headers.get("referer", "/tasks"), status_code=303)
    nt = t.retry()
    back = (request.headers.get("referer") or "/tasks").split("?")[0]
    return RedirectResponse(f"{back}?task={nt.id}", status_code=303)


@router.get("/tasks")
def tasks_page(request: Request):
    return render(request, "tasks.html", {"title": "Activity", "tasks": rt(request).registry.recent()})
