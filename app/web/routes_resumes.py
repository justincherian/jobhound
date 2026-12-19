"""Resumes (SPEC §7, §10.3): upload, review/confirm, master editor, versions, renders."""

from __future__ import annotations

import subprocess
from urllib.parse import quote

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import select

from app.db import session_scope
from app.models import Resume, ResumeVersion, SearchProfile
from app.pipeline.matching import enqueue
from app.resume import extract, service
from app.resume.form import form_to_master, rows
from app.web.common import render, rt

router = APIRouter()
MEDIA = {"md": "text/markdown", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         "pdf": "application/pdf"}


def _go(url: str, msg: str | None = None) -> RedirectResponse:
    if msg:
        url += ("&" if "?" in url else "?") + "msg=" + quote(msg)
    return RedirectResponse(url, status_code=303)


@router.get("/resumes")
def resumes(request: Request):
    with session_scope(rt(request).sm) as s:
        items = list(s.scalars(select(Resume).order_by(Resume.id.desc())))
    return render(request, "resumes.html", {"title": "Resumes", "resumes": items})


@router.post("/resumes/upload")
async def upload(request: Request, file: UploadFile = File(...)):
    data = await file.read(extract.MAX_UPLOAD_BYTES + 1)
    r = rt(request)
    try:
        info = service.save_upload(r.settings, r.sm, file.filename or "resume", data)
    except extract.UploadRejected as e:
        return _go("/resumes", f"Upload rejected: {e}")
    msg = None
    if info["queue_item_id"]:
        res = await r.drain_user([info["queue_item_id"]])
        msg = res["message"] if res["status"] != "ok" else None
    return _go(f"/resumes/{info['resume_id']}/review", msg)


@router.post("/resumes/{rid}/parse")
async def parse_again(request: Request, rid: int):
    r = rt(request)
    with session_scope(r.sm) as s:
        item = enqueue(s, "parse_resume", {"resume_id": rid}, origin="user")
        from app.models import LlmQueue

        ids = [item.id] if item else [i.id for i in s.scalars(select(LlmQueue).where(
            LlmQueue.kind == "parse_resume", LlmQueue.status == "queued"))
            if i.payload.get("resume_id") == rid]
    res = await r.drain_user(ids)
    return _go(f"/resumes/{rid}/review", res["message"] if res["status"] != "ok" else None)


@router.get("/resumes/{rid}/review")
def review(request: Request, rid: int):
    with session_scope(rt(request).sm) as s:
        res = s.get(Resume, rid)
        if res is None:
            return _go("/resumes", "Resume not found")
        doc = res.draft or res.master
    return render(request, "resume_review.html", {"title": "Review parse", "resume": res, "doc": doc, "rows": rows,
                                                   "warnings": res.draft_warnings or []})


@router.post("/resumes/{rid}/confirm")
async def confirm(request: Request, rid: int):
    form = await request.form()
    r = rt(request)
    with session_scope(r.sm) as s:
        base = s.get(Resume, rid).draft or {}
    service.confirm(r.sm, rid, form_to_master(form, base))
    if form.get("find_jobs"):
        return await find_jobs(request, rid)
    return _go(f"/resumes/{rid}", "Confirmed: this is now the master resume")


@router.get("/resumes/{rid}")
def detail(request: Request, rid: int):
    with session_scope(rt(request).sm) as s:
        res = s.get(Resume, rid)
        if res is None:
            return _go("/resumes", "Resume not found")
        versions = list(s.scalars(select(ResumeVersion).where(ResumeVersion.resume_id == rid)
                                  .order_by(ResumeVersion.id.desc())))
    return render(request, "resume_edit.html", {"title": res.label, "resume": res, "doc": res.master, "rows": rows,
                                                 "versions": versions})


@router.post("/resumes/{rid}/save")
async def save(request: Request, rid: int):
    form = await request.form()
    r = rt(request)
    with session_scope(r.sm) as s:
        base = s.get(Resume, rid).master or {}
    service.update_master(r.sm, rid, form_to_master(form, base))
    return _go(f"/resumes/{rid}", "Saved (previous master kept in history)")


@router.post("/resumes/{rid}/restore/{vid}")
def restore(request: Request, rid: int, vid: int):
    service.restore(rt(request).sm, rid, vid)
    return _go(f"/resumes/{rid}", f"Restored version {vid}")


@router.post("/resumes/{rid}/toggle")
def toggle(request: Request, rid: int, enabled: str = Form("0")):
    service.set_enabled(rt(request).sm, rid, enabled == "1")
    return _go("/resumes", "Resume " + ("enabled" if enabled == "1" else "disabled (its profiles' schedules are off)"))


@router.post("/resumes/{rid}/default")
def make_default(request: Request, rid: int):
    with session_scope(rt(request).sm) as s:
        for x in s.scalars(select(Resume)):
            x.is_default = x.id == rid
    return _go("/resumes", "Default resume set")


@router.get("/resumes/{rid}/download.{fmt}")
def download(request: Request, rid: int, fmt: str, version: int | None = None):
    if fmt not in MEDIA:
        return _go(f"/resumes/{rid}", "Unknown format")
    r = rt(request)
    try:
        path, how = service.render_files(r.settings, r.sm, rid, version, fmt)
    except (ValueError, RuntimeError, subprocess.SubprocessError) as e:
        return _go(f"/resumes/{rid}", f"Render failed: {type(e).__name__ if isinstance(e, subprocess.SubprocessError) else e}")
    return FileResponse(path, media_type=MEDIA[fmt], filename=path.name, headers={"X-Render": how})


@router.post("/resumes/{rid}/find-jobs")
async def find_jobs(request: Request, rid: int):
    """Temporary profile for this resume, a budget-limited scrape, then a scoring pass (SPEC §7 step 5)."""
    r = rt(request)
    with session_scope(r.sm) as s:
        res = s.get(Resume, rid)
        profiles = list(s.scalars(select(SearchProfile).where(SearchProfile.enabled.is_(True),
                                                              SearchProfile.temporary.is_(False))))
        titles = sorted({t for p in profiles for t in (p.keywords or {}).get("titles", [])})
        if not titles:
            titles = sorted({w["title"] for w in (res.master or {}).get("work", []) if w.get("title")})
        filters = dict(profiles[0].filters) if profiles else {}
        name = f"Quick search: {res.label} #{rid}"
        tmp = s.scalars(select(SearchProfile).where(SearchProfile.name == name)).first()
        if tmp is None:
            tmp = SearchProfile(name=name, resume_id=rid, keywords={"titles": titles}, filters=filters,
                                schedule_cron=None, enabled=True, temporary=True)
            s.add(tmp)
            s.flush()
        pid = tmp.id
    r.spawn(_quick_search(r, pid))
    return _go(f"/jobs?profile={pid}", "Search started: results appear as sources finish (budgets and cache apply)")


async def _quick_search(r, pid: int) -> None:
    from app.services import run_profile, score_now

    f = r.fetcher()
    try:
        await run_profile(r.settings, r.sm, f, r.embedder(), pid, trigger="manual")
    finally:
        await f.aclose()
    gw = r.gateway()
    try:
        from app.models import LlmQueue

        with session_scope(r.sm) as s:
            jobs = [i.payload["job_id"] for i in s.scalars(select(LlmQueue).where(LlmQueue.status == "queued",
                                                                                  LlmQueue.kind == "score"))
                    if i.payload.get("profile_id") == pid]
        if jobs:
            await score_now(r.settings, r.sm, gw, r.clock, job_ids=jobs, profile_id=pid)
    finally:
        await gw.aclose()
