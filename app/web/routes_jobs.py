"""Jobs (SPEC §10.2): table with filters/sort, detail with score breakdown and actions,
tailoring diff UI, cover letters."""

from __future__ import annotations

import subprocess
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import select

from app.db import session_scope
from app.letters.generate import TONES, render_letter, save_user_edit
from app.models import Company, CoverLetter, Job, JobSource, LlmQueue, Match, Resume, ResumeVersion, RunLog, SearchProfile
from app.pipeline.matching import enqueue, rank_value
from app.resume import tailor as T
from app.web.common import render, rt

router = APIRouter()
STATUSES = ("new", "seen", "saved", "applied", "rejected", "hidden")
MEDIA = {"md": "text/markdown", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         "pdf": "application/pdf"}


def _go(url: str, msg: str | None = None) -> RedirectResponse:
    if msg:
        url += ("&" if "?" in url else "?") + "msg=" + quote(msg)
    return RedirectResponse(url, status_code=303)


def job_rows(s, settings, *, profile_id=None, status=None, q=None, remote=None, min_score=None, sort="rank",
             include_closed=False, limit=500, since=None, profile_ids=None):
    ms = list(s.scalars(select(Match).where(Match.profile_id == profile_id) if profile_id else select(Match)))
    if profile_ids is not None:
        ms = [m for m in ms if m.profile_id in profile_ids]
    best: dict[int, tuple[float, Match]] = {}
    for m in ms:
        if not m.passed_filters:
            continue
        if since is not None and (m.created_at is None or m.created_at < since):
            continue
        r = rank_value(m, settings)
        if m.job_id not in best or r > best[m.job_id][0]:
            best[m.job_id] = (r, m)
    rows = []
    for jid, (r, m) in best.items():
        job = s.get(Job, jid)
        if job is None or not job.is_active:
            continue
        if status and m.status != status:
            continue
        if not status and not include_closed and m.status in ("hidden", "rejected"):
            continue
        if remote and job.remote_type != remote:
            continue
        company = s.get(Company, job.company_id) if job.company_id else None
        if q and q.lower() not in f"{job.title} {company.name if company else ''}".lower():
            continue
        score = m.llm_score
        if min_score is not None and (score if score is not None else 100 * (m.embed_score or 0)) < min_score:
            continue
        nsrc = len(list(s.scalars(select(JobSource.id).where(JobSource.job_id == jid))))
        rows.append({"job": job, "company": company, "match": m, "rank": round(r, 1), "sources": nsrc})
    keys = {"rank": lambda x: -x["rank"], "score": lambda x: -(x["match"].llm_score or -1),
            "posted": lambda x: -(x["job"].posted_at.timestamp() if x["job"].posted_at else 0),
            "company": lambda x: (x["company"].name.lower() if x["company"] else "~"),
            "title": lambda x: x["job"].title.lower()}
    rows.sort(key=keys.get(sort, keys["rank"]))
    return rows[:limit]


def _int(v: str | None) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except ValueError:
        return None


def _float(v: str | None) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


def _since(v: str | None):
    import datetime as dt

    try:
        return dt.datetime.fromisoformat(v) if v else None
    except ValueError:
        return None


@router.get("/jobs")
def jobs(request: Request, profile: str | None = None, status: str | None = None, q: str | None = None,
         remote: str | None = None, min_score: str | None = None, sort: str = "rank", since: str | None = None):
    """Query params arrive as strings: an empty filter box is ignored, never an error."""
    from app.resume.suggest import person_profile_ids
    from app.web.common import current_person, remember_person

    r = rt(request)
    pid, ms, since_dt = _int(profile), _float(min_score), _since(since)
    with session_scope(r.sm) as s:
        person, people = current_person(request, s)
        allowed = person_profile_ids(s, person.id) if person else None
        rows = job_rows(s, r.settings, profile_id=pid, status=status or None, q=q, remote=remote or None,
                        min_score=ms, sort=sort if sort in ("rank", "score", "posted", "company", "title") else "rank",
                        since=since_dt, profile_ids=allowed)
        profiles = [p for p in s.scalars(select(SearchProfile).order_by(SearchProfile.temporary, SearchProfile.position,
                                                                        SearchProfile.id))
                    if allowed is None or p.id in allowed]
        names = {p.id: p.name for p in profiles}
        q_runs = select(RunLog).where(RunLog.kind == "profile").order_by(RunLog.id.desc())
        searches = [{"run": x, "profile": names.get(x.profile_id, f"profile {x.profile_id}")}
                    for x in s.scalars(q_runs.limit(40)) if allowed is None or x.profile_id in allowed][:8]
        active = next((p for p in profiles if p.id == pid), None)
    resp = render(request, "jobs.html", {"title": "Jobs", "rows": rows, "profiles": profiles, "statuses": STATUSES,
                                         "searches": searches, "active": active, "since": since_dt,
                                         "person": person, "people": people,
                                         "f": {"profile": pid, "status": status, "q": q or "", "remote": remote,
                                               "min_score": ms, "sort": sort, "since": since or ""}})
    remember_person(request, resp)
    return resp


@router.get("/jobs/{jid}")
def job_detail(request: Request, jid: int):
    r = rt(request)
    with session_scope(r.sm) as s:
        job = s.get(Job, jid)
        if job is None:
            return _go("/jobs", "Job not found")
        company = s.get(Company, job.company_id) if job.company_id else None
        matches = [(m, s.get(SearchProfile, m.profile_id)) for m in s.scalars(select(Match).where(Match.job_id == jid))]
        for m, _ in matches:
            if m.status == "new":
                m.status = "seen"
        links = list(s.scalars(select(JobSource).where(JobSource.job_id == jid)))
        resumes = list(s.scalars(select(Resume).where(Resume.master.is_not(None))))
        from app.web.common import current_person

        person, _ = current_person(request, s)
        drafts = list(s.scalars(select(ResumeVersion).where(ResumeVersion.job_id == jid).order_by(ResumeVersion.id.desc())))
        letters = list(s.scalars(select(CoverLetter).where(CoverLetter.job_id == jid).order_by(CoverLetter.id.desc())))
        pending = [i for i in s.scalars(select(LlmQueue).where(LlmQueue.status == "queued"))
                   if i.payload.get("job_id") == jid]
    return render(request, "job_detail.html", {"title": job.title, "job": job, "company": company, "matches": matches,
                                               "links": links, "resumes": resumes, "drafts": drafts, "letters": letters,
                                               "pending": pending, "tones": TONES, "rank": lambda m: round(rank_value(m, r.settings), 1),
                                               "person": person})


@router.post("/jobs/{jid}/status")
def set_status(request: Request, jid: int, status: str = Form(...)):
    if status not in STATUSES:
        return _go(f"/jobs/{jid}", "Unknown status")
    with session_scope(rt(request).sm) as s:
        for m in s.scalars(select(Match).where(Match.job_id == jid)):
            m.status = status
    return _go(f"/jobs/{jid}", f"Marked {status}")


def _job_label(s, jid: int) -> str:
    job = s.get(Job, jid)
    return (job.title[:60] if job else f"job {jid}")


@router.post("/jobs/{jid}/score")
def score(request: Request, jid: int):
    from app.resume.suggest import person_profile_ids
    from app.web.common import current_person

    r = rt(request)
    with session_scope(r.sm) as s:
        person, _ = current_person(request, s)
        allowed = person_profile_ids(s, person.id) if person else None
        pids = [m.profile_id for m in s.scalars(select(Match).where(Match.job_id == jid, Match.passed_filters.is_(True)))
                if allowed is None or m.profile_id in allowed]
        if not pids:
            pids = [p.id for p in s.scalars(select(SearchProfile).where(SearchProfile.enabled.is_(True)))
                    if allowed is None or p.id in allowed][:3]
        label = f"Scoring · {_job_label(s, jid)}"
    t = r.start_score_task(jid, pids, label, f"/jobs/{jid}")
    return _go(f"/jobs/{jid}?task={t.id}")


@router.post("/jobs/{jid}/tailor")
def start_tailor(request: Request, jid: int, resume_id: int = Form(...)):
    r = rt(request)
    with session_scope(r.sm) as s:
        label = f"Tailoring resume · {_job_label(s, jid)}"
    t = r.start_llm_task(kind="tailor", payload={"resume_id": resume_id, "job_id": jid}, label=label,
                         stage="tailoring",
                         result=lambda res: (f"/tailor/{res.get('version_id')}", "Review the edits"))
    return _go(f"/jobs/{jid}?task={t.id}")


@router.get("/tailor/{vid}")
def tailor_view(request: Request, vid: int):
    r = rt(request)
    with session_scope(r.sm) as s:
        v = s.get(ResumeVersion, vid)
        if v is None:
            return _go("/jobs", "Not found")
        job = s.get(Job, v.job_id)
        company = s.get(Company, job.company_id) if job and job.company_id else None
        from app.llm.score import job_posting_text

        posting = job_posting_text(job, company) if job else ""
        profiles = [s.get(SearchProfile, m.profile_id) for m in s.scalars(select(Match).where(Match.job_id == v.job_id))]
        extra = sorted({t for p in profiles if p for t in (p.keywords or {}).get("must_have", [])})
        doc = v.json if v.status != "draft" else None
    changes = (v.diff or {}).get("changes") or []
    kws = T.jd_keywords(posting, extra)
    coverage = T.keyword_coverage(doc or v.json, kws)
    return render(request, "tailor.html", {"title": "Tailor", "v": v, "job": job, "changes": changes,
                                           "coverage": coverage})


@router.post("/tailor/{vid}/accept")
async def tailor_accept(request: Request, vid: int):
    form = await request.form()
    selected = sorted(int(x) for x in form.getlist("change"))
    try:
        new_id = T.accept(rt(request).sm, vid, selected)
    except T.AcceptRefused as e:
        return _go(f"/tailor/{vid}", f"Refused: {e}")
    return _go(f"/tailor/{new_id}", "Accepted: tailored version saved (master unchanged)")


@router.post("/tailor/{vid}/apply-to-master")
def tailor_apply(request: Request, vid: int):
    try:
        T.apply_to_master(rt(request).sm, vid)
    except T.AcceptRefused as e:
        return _go(f"/tailor/{vid}", f"Refused: {e}")
    with session_scope(rt(request).sm) as s:
        rid = s.get(ResumeVersion, vid).resume_id
    return _go(f"/resumes/{rid}", "Applied to master (previous master kept in history)")


@router.post("/jobs/{jid}/cover-letter")
def start_letter(request: Request, jid: int, resume_id: int = Form(...), resume_version_id: str = Form(""),
                 notes: str = Form(""), tone: str = Form("direct")):
    r = rt(request)
    payload = {"job_id": jid, "resume_id": resume_id,
               "resume_version_id": int(resume_version_id) if resume_version_id else None,
               "notes": notes.strip(), "tone": tone if tone in TONES else "direct"}
    with session_scope(r.sm) as s:
        label = f"Cover letter · {_job_label(s, jid)}"
    t = r.start_llm_task(kind="cover_letter", payload=payload, label=label, stage="writing",
                         result=lambda res: (f"/letters/{res.get('cover_letter_id')}", "Open the letter"))
    return _go(f"/jobs/{jid}?task={t.id}")


@router.get("/letters/{lid}")
def letter_view(request: Request, lid: int):
    with session_scope(rt(request).sm) as s:
        cl = s.get(CoverLetter, lid)
        if cl is None:
            return _go("/jobs", "Not found")
        job = s.get(Job, cl.job_id)
        versions = list(s.scalars(select(CoverLetter).where(CoverLetter.job_id == cl.job_id).order_by(CoverLetter.id.desc())))
    return render(request, "letter.html", {"title": "Cover letter", "cl": cl, "job": job, "versions": versions,
                                           "words": len(cl.text.split())})


@router.post("/letters/{lid}/save")
def letter_save(request: Request, lid: int, text: str = Form(...), verified: str = Form("")):
    r = rt(request)
    new_id = save_user_edit(r.settings, r.sm, lid, text, verified=verified == "1")
    return _go(f"/letters/{new_id}", "Saved as a new version")


@router.get("/letters/{lid}/download.{fmt}")
def letter_download(request: Request, lid: int, fmt: str):
    if fmt not in MEDIA:
        return _go(f"/letters/{lid}", "Unknown format")
    r = rt(request)
    try:
        p = render_letter(r.settings, r.sm, lid, fmt)
    except (ValueError, RuntimeError, subprocess.SubprocessError) as e:
        return _go(f"/letters/{lid}", f"Export refused: {type(e).__name__ if isinstance(e, subprocess.SubprocessError) else e}")
    return FileResponse(p, media_type=MEDIA[fmt], filename=p.name)
