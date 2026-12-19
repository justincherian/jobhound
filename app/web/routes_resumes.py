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
    from app.resume.suggest import person_profiles

    with session_scope(r.sm) as s:
        has_profile = bool(person_profiles(s, rid))
    if has_profile:
        if form.get("find_jobs"):
            return await find_jobs(request, rid)
        return _go(f"/resumes/{rid}", "Confirmed: this is now the master resume")
    # first confirm for this person: suggest a search profile from their own resume
    res = await _suggest(r, rid)
    return _go(f"/resumes/{rid}/profile", "Confirmed. Now check the job search suggested from this resume"
               + ("" if res["status"] == "ok" else f" ({res['message'] or 'LLM unavailable'}; filled in from the job titles)"))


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


async def _suggest(r, rid: int) -> dict:
    with session_scope(r.sm) as s:
        item = enqueue(s, "suggest_profile", {"resume_id": rid}, origin="user")
        from app.models import LlmQueue

        ids = [item.id] if item else [i.id for i in s.scalars(select(LlmQueue).where(
            LlmQueue.kind == "suggest_profile", LlmQueue.status == "queued")) if i.payload.get("resume_id") == rid]
    return await r.drain_user(ids)


@router.post("/resumes/{rid}/suggest")
async def suggest(request: Request, rid: int):
    res = await _suggest(rt(request), rid)
    return _go(f"/resumes/{rid}/profile", "Suggested from the resume" if res["status"] == "ok"
               else f"{res['message'] or 'LLM unavailable'}: filled in from the job titles instead")


@router.get("/resumes/{rid}/profile")
def person_profile(request: Request, rid: int):
    """The job search for this person: their linked profile, or a suggestion from their resume."""
    from app.resume.suggest import fallback_suggestion, get_suggestion, locations_for, person_profiles

    r = rt(request)
    with session_scope(r.sm) as s:
        res = s.get(Resume, rid)
        if res is None or not res.master:
            return _go("/resumes", "Confirm the resume first")
        existing = person_profiles(s, rid)
        prof = existing[0] if existing else None
        master = res.master
        label = res.label
    if prof is not None:
        k, f = prof.keywords or {}, prof.filters or {}
        vals = {"id": prof.id, "name": prof.name, "titles": k.get("titles", []), "must_have": k.get("must_have", []),
                "exclude": k.get("exclude", []), "locations": f.get("locations", []), "remote_ok": f.get("remote_ok"),
                "seniority": f.get("seniority", []), "salary_floor": f.get("salary_floor"), "source": "saved"}
    else:
        sug = get_suggestion(r.sm, rid) or fallback_suggestion(master)
        vals = {"id": None, "name": f"{label}: job search", "titles": sug["titles"], "must_have": sug["must_have"],
                "exclude": sug["exclude"], "locations": locations_for(sug.get("location", "")),
                "remote_ok": sug.get("remote_ok", True), "seniority": sug["seniority"], "salary_floor": None,
                "source": sug.get("source", "llm")}
    return render(request, "resume_profile.html", {"title": f"Job search · {label}", "resume": res, "v": vals,
                                                    "others": len(existing) - 1 if existing else 0})


@router.post("/resumes/{rid}/profile")
async def person_profile_save(request: Request, rid: int):
    from app.scheduler import ScheduleRejected, validate_scrape_cron

    f = await request.form()
    r = rt(request)

    def lines(v):
        return [x.strip() for x in (v or "").replace(",", "\n").splitlines() if x.strip()]

    titles = [x.strip() for x in (f.get("titles") or "").splitlines() if x.strip()]  # titles may contain commas
    if not titles:
        return _go(f"/resumes/{rid}/profile", "Add at least one job title to search for")
    with session_scope(r.sm) as s:
        pid = int(f["id"]) if f.get("id") else None
        p = s.get(SearchProfile, pid) if pid else None
        if p is None or p.resume_id not in (rid, None):
            name = (f.get("name") or "").strip() or "Job search"
            base, n = name, 2
            while s.scalars(select(SearchProfile).where(SearchProfile.name == name)).first():
                name, n = f"{base} ({n})", n + 1
            p = SearchProfile(name=name, enabled=True, temporary=False)
            s.add(p)
        else:
            p.name = (f.get("name") or p.name).strip()
        p.resume_id = rid
        p.keywords = {"titles": titles, "must_have": lines(f.get("must_have")), "exclude": lines(f.get("exclude"))}
        floor = (f.get("salary_floor") or "").strip()
        try:
            floor_v = float(floor) if floor else None
        except ValueError:
            floor_v = None
        p.filters = {"locations": [x.strip() for x in (f.get("locations") or "").splitlines() if x.strip()], "remote_ok": f.get("remote_ok") == "1",
                     "seniority": list(f.getlist("seniority")), "salary_floor": floor_v, "max_age_days": None,
                     "remote_types": []}
        s.flush()
        pid = p.id
    sch = getattr(request.app.state, "scheduler", None)
    if sch:
        sch.sync()
    from app.pipeline.matching import match_profile

    match_profile(r.sm, r.settings, r.embedder(), pid, now=r.clock.now())  # sort stored jobs into it now
    if f.get("find_jobs"):
        return await find_jobs(request, rid)
    return _go(f"/jobs?person={rid}", "Saved. Jobs already collected that fit this search are shown")


@router.post("/resumes/{rid}/rename")
def rename(request: Request, rid: int, label: str = Form(...)):
    label = " ".join(label.split())[:200]
    if not label:
        return _go(f"/resumes/{rid}", "A name can't be empty")
    with session_scope(rt(request).sm) as s:
        s.get(Resume, rid).label = label
    return _go(f"/resumes/{rid}", "Renamed")


@router.post("/resumes/{rid}/find-jobs")
async def find_jobs(request: Request, rid: int):
    """Run this person's own search profile(s) now (budgets and cache apply), then score their matches."""
    from app.resume.suggest import person_profiles

    r = rt(request)
    with session_scope(r.sm) as s:
        pids = [p.id for p in person_profiles(s, rid) if p.enabled]
    if not pids:
        return _go(f"/resumes/{rid}/profile", "Set up this person's job search first")
    r.spawn(_person_search(r, pids))
    return _go(f"/jobs?person={rid}", "Search started: results appear as sources finish (budgets and cache apply)")


async def _person_search(r, pids: list[int]) -> None:
    from app.services import run_profile, score_now
    from app.models import LlmQueue

    for pid in pids:
        f = r.fetcher()
        try:
            await run_profile(r.settings, r.sm, f, r.embedder(), pid, trigger="manual")
        finally:
            await f.aclose()
        with session_scope(r.sm) as s:
            jobs = [i.payload["job_id"] for i in s.scalars(select(LlmQueue).where(LlmQueue.status == "queued",
                                                                                  LlmQueue.kind == "score"))
                    if i.payload.get("profile_id") == pid]
        if jobs:
            gw = r.gateway()
            try:
                await score_now(r.settings, r.sm, gw, r.clock, job_ids=jobs, profile_id=pid)
            finally:
                await gw.aclose()
