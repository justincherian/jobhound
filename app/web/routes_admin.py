"""Dashboard, Profiles, Companies/Watchlist, Schedules & Sources, Settings, Notifications (SPEC §9, §10)."""

from __future__ import annotations

import datetime as dt
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select

from app.db import get_setting, session_scope, set_setting
from app.fetch.fetcher import KILL_SWITCH_KEY
from app.models import Company, DomainState, FetchLog, LlmQueue, Notification, Resume, RunLog, SearchProfile, Source
from app.web.common import render, rt

router = APIRouter()


def _go(url: str, msg: str | None = None) -> RedirectResponse:
    if msg:
        url += ("&" if "?" in url else "?") + "msg=" + quote(msg)
    return RedirectResponse(url, status_code=303)


def _lines(text: str) -> list[str]:
    return [x.strip() for x in (text or "").replace(",", "\n").splitlines() if x.strip()]


def _sync_scheduler(request: Request) -> None:
    sch = getattr(request.app.state, "scheduler", None)
    if sch:
        sch.sync()


def source_health(s, now):
    out = []
    for src in s.scalars(select(Source).order_by(Source.type, Source.name)):
        st = s.get(DomainState, src.domain) if src.domain else None
        paused = st.paused_until if st and st.paused_until and st.paused_until > now else None
        if not src.enabled or (st and st.disabled):
            color = "bad"
        elif paused or src.status not in ("ok",) or (src.consecutive_failures or 0) > 0:
            color = "warn"
        else:
            color = "ok"
        out.append({"src": src, "color": color, "paused_until": paused, "disabled": bool(st and st.disabled)})
    return out


# ------------------------------------------------------------------ dashboard
@router.get("/")
def dashboard(request: Request):
    from app.web.routes_jobs import job_rows

    from app.resume.suggest import person_profile_ids
    from app.web.common import current_person, remember_person

    r = rt(request)
    now = r.clock.now()
    with session_scope(r.sm) as s:
        person, people = current_person(request, s)
        allowed = person_profile_ids(s, person.id) if person else None
        last = get_setting(s, "last_visit_at")
        since = dt.datetime.fromisoformat(last) if last else now - dt.timedelta(days=1)
        top = job_rows(s, r.settings, limit=10, profile_ids=allowed)
        new = [x for x in job_rows(s, r.settings, limit=200, profile_ids=allowed)
               if x["match"].created_at and x["match"].created_at >= since][:15]
        health = source_health(s, now)
        paused = bool(get_setting(s, KILL_SWITCH_KEY, False)) or not r.settings.scraping_enabled
        set_setting(s, "last_visit_at", now.isoformat())
    resp = render(request, "dashboard.html", {"title": "Dashboard", "top": top, "new": new, "since": since,
                                              "health": health, "paused": paused, "person": person, "people": people,
                                              "env_off": not r.settings.scraping_enabled})
    remember_person(request, resp)
    return resp


@router.post("/kill-switch")
def kill_switch(request: Request, paused: str = Form("0")):
    with session_scope(rt(request).sm) as s:
        set_setting(s, KILL_SWITCH_KEY, paused == "1")
    return _go("/", "All scraping paused" if paused == "1" else "Scraping resumed")


# ------------------------------------------------------------------ profiles
@router.get("/profiles")
def profiles(request: Request):
    with session_scope(rt(request).sm) as s:
        from app.manage import profile_impact

        ps = list(s.scalars(select(SearchProfile).order_by(SearchProfile.temporary, SearchProfile.position,
                                                           SearchProfile.id)))
        resumes = list(s.scalars(select(Resume).where(Resume.master.is_not(None)).order_by(Resume.position, Resume.id)))
        owners = {r.id: r.label for r in resumes}
        impact = {p.id: profile_impact(s, p.id) for p in ps}
    return render(request, "profiles.html", {"title": "Profiles", "profiles": ps, "resumes": resumes,
                                             "owners": owners, "impact": impact})


@router.post("/profiles/{pid}/move")
def profile_move(request: Request, pid: int, dir: str = Form("up")):
    from app.manage import move

    move(rt(request).sm, SearchProfile, pid, "down" if dir == "down" else "up")
    return _go("/profiles")


@router.post("/profiles/{pid}/delete")
def profile_delete(request: Request, pid: int):
    from app.manage import delete_profile

    with session_scope(rt(request).sm) as s:
        p = s.get(SearchProfile, pid)
        name = p.name if p else "Search"
    out = delete_profile(rt(request).sm, pid)
    _sync_scheduler(request)
    return _go("/profiles", f"Deleted {name}" + (f" ({out['matches']} matches removed; the jobs stay)" if out.get("matches") else ""))


@router.post("/profiles/save")
async def profile_save(request: Request):
    from app.scheduler import ScheduleRejected, validate_scrape_cron

    f = await request.form()
    r = rt(request)
    cron = (f.get("schedule_cron") or "").strip() or None
    try:
        if cron:
            validate_scrape_cron(cron, "ats", r.settings.tz)
    except ScheduleRejected as e:
        return _go("/profiles", f"Rejected: {e}")
    pid = int(f["id"]) if f.get("id") else None
    with session_scope(r.sm) as s:
        p = s.get(SearchProfile, pid) if pid else None
        if p is None:
            name = (f.get("name") or "").strip()
            if not name:
                return _go("/profiles", "A profile needs a name")
            p = SearchProfile(name=name)
            s.add(p)
        else:
            p.name = (f.get("name") or p.name).strip()
        p.keywords = {"titles": [x.strip() for x in (f.get("titles") or "").splitlines() if x.strip()],
                      "must_have": _lines(f.get("must_have")),
                      "exclude": _lines(f.get("exclude"))}
        floor = (f.get("salary_floor") or "").strip()
        age = (f.get("max_age_days") or "").strip()
        p.filters = {"locations": [x.strip() for x in (f.get("locations") or "").splitlines() if x.strip()],
                     "remote_ok": f.get("remote_ok") == "1",
                     "seniority": list(f.getlist("seniority")), "salary_floor": float(floor) if floor else None,
                     "max_age_days": int(age) if age else None, "remote_types": list(f.getlist("remote_types"))}
        p.resume_id = int(f["resume_id"]) if f.get("resume_id") else None
        p.schedule_cron = cron
        p.enabled = f.get("enabled") == "1"
    _sync_scheduler(request)
    return _go("/profiles", "Profile saved")


@router.post("/profiles/{pid}/toggle")
def profile_toggle(request: Request, pid: int):
    with session_scope(rt(request).sm) as s:
        p = s.get(SearchProfile, pid)
        p.enabled = not p.enabled
        state = p.enabled
    _sync_scheduler(request)
    return _go("/profiles", "Profile " + ("on" if state else "off"))


@router.post("/profiles/{pid}/run")
async def profile_run(request: Request, pid: int):
    """'Run now' still obeys cache TTLs and budgets (it goes through the Fetcher)."""
    r = rt(request)
    with session_scope(r.sm) as s:
        p = s.get(SearchProfile, pid)
        label = f"Running search · {p.name if p else pid}"
    t = r.start_search_task([pid], label, f"/jobs?profile={pid}")
    return _go(f"/jobs?profile={pid}&task={t.id}")


# ------------------------------------------------------------------ companies / watchlist
@router.get("/companies")
def companies(request: Request):
    with session_scope(rt(request).sm) as s:
        cs = list(s.scalars(select(Company).where((Company.on_watchlist.is_(True)) | (Company.excluded.is_(True)))
                            .order_by(Company.name)))
    return render(request, "companies.html", {"title": "Companies", "companies": cs})


@router.post("/companies/add")
async def company_add(request: Request, name: str = Form(...), careers_url: str = Form(""),
                      ats_type: str = Form(""), ats_slug: str = Form("")):
    from app.seed import _company, sync_company_sources
    from app.sources.base import ATS_TYPES

    r = rt(request)
    url = careers_url.strip()
    if url and not url.startswith(("http://", "https://")):
        return _go("/companies", "Careers URL must start with http(s)://")
    with session_scope(r.sm) as s:
        c = _company(s, name)
        c.on_watchlist = True
        c.careers_url = url or c.careers_url
        if ats_type in ATS_TYPES and ats_slug.strip():
            c.ats_type, c.ats_slug = ats_type, ats_slug.strip()
        s.flush()
        sync_company_sources(s, c)
        cid, need_detect = c.id, bool(c.careers_url) and not c.ats_type
    if need_detect:
        return await company_detect(request, cid)
    return _go("/companies", f"Added {name}")


@router.post("/companies/bulk")
def company_bulk(request: Request, text: str = Form("")):
    from app.seed import parse_bulk

    entries = parse_bulk(text)
    if not entries:
        return _go("/companies", "Nothing to import: one company per line, e.g. Acme | https://acme.com/careers")
    if len(entries) > 500:
        return _go("/companies", "Up to 500 companies at a time, please")
    t = rt(request).start_bulk_import_task(entries)
    return _go(f"/companies?task={t.id}")


@router.post("/companies/{cid}/detect")
async def company_detect(request: Request, cid: int):
    from app.seed import sync_company_sources
    from app.sources.detect import detect

    r = rt(request)
    with session_scope(r.sm) as s:
        url = s.get(Company, cid).careers_url
    f = r.fetcher()
    try:
        d, how = await detect(f, url)
    finally:
        await f.aclose()
    with session_scope(r.sm) as s:
        c = s.get(Company, cid)
        if d:
            c.ats_type, c.ats_slug = d.ats_type, d.slug
        sync_company_sources(s, c)
        name = c.name
    return _go("/companies", f"{name}: detected {d.ats_type} ({d.slug})" if d
               else f"{name}: no ATS found ({how}); it'll be watched as a careers page. You can set the ATS by hand.")


@router.post("/companies/{cid}/exclude")
def company_exclude(request: Request, cid: int):
    with session_scope(rt(request).sm) as s:
        c = s.get(Company, cid)
        c.excluded = not c.excluded
        for src in s.scalars(select(Source)):
            if (src.config or {}).get("company_id") == cid:
                src.enabled = not c.excluded and c.on_watchlist
        state = c.excluded
    return _go("/companies", "Excluded" if state else "No longer excluded")


@router.post("/companies/exclude-name")
def exclude_name(request: Request, name: str = Form(...)):
    from app.seed import _company

    with session_scope(rt(request).sm) as s:
        _company(s, name).excluded = True
    return _go("/companies", f"Excluded {name}")


# ------------------------------------------------------------------ schedules & sources
@router.get("/schedules")
async def schedules(request: Request):
    from app.llm import policy
    from app.scheduler import indeed_cron, llm_window_time

    r = rt(request)
    now = r.clock.now()
    gw = r.gateway()
    try:
        health = await gw.health()  # never wakes Ryzenous
    finally:
        await gw.aclose()
    from app.fetch.budget import Budget

    usage = Budget(r.settings, r.sm, r.clock).usage_by_domain()
    with session_scope(r.sm) as s:
        health_rows = source_health(s, now)
        logs = list(s.scalars(select(FetchLog).order_by(FetchLog.id.desc()).limit(500)))
        runs = list(s.scalars(select(RunLog).order_by(RunLog.id.desc()).limit(30)))
        profiles = list(s.scalars(select(SearchProfile).where(SearchProfile.temporary.is_(False))))
        queued = s.scalar(select(func.count(LlmQueue.id)).where(LlmQueue.status == "queued"))
    with session_scope(r.sm) as s:
        existing = {x.type: x for x in s.scalars(select(Source).where(Source.type.in_(tuple(JOB_APIS))))}
        api_rows = [{"type": t, **meta, "key": api_key_set(r.settings, t),
                     "on": bool(existing.get(t) and existing[t].enabled),
                     "status": existing[t].status if existing.get(t) else "not added"} for t, meta in JOB_APIS.items()]
    sch = getattr(request.app.state, "scheduler", None)
    return render(request, "schedules.html", {
        "title": "Schedules & Sources", "health": health, "usage": usage, "sources": health_rows, "logs": logs,
        "runs": runs, "profiles": profiles, "queued": queued, "jobs": sch.jobs() if sch else [],
        "wakes_today": policy.auto_wakes_today(r.sm, r.settings, now), "indeed_cron": indeed_cron(r.sm),
        "llm_window": llm_window_time(r.settings, r.sm).strftime("%H:%M"),
        "budgets": {k: r.settings.budget_for(k) for k in ("ats", "aggregator", "watchlist")},
        "apis": api_rows})


JOB_APIS = {
    "adzuna": {"name": "Adzuna", "domain": "api.adzuna.com", "signup": "https://developer.adzuna.com/signup",
               "what": "Most US employers and job boards, by keyword and place"},
    "careeronestop": {"name": "CareerOneStop (US Dept. of Labor)", "domain": "api.careeronestop.org",
                      "signup": "https://www.careeronestop.org/Developers/WebAPI/registration.aspx",
                      "what": "The national job bank: state job boards and many employers"},
    "usajobs": {"name": "USAJobs", "domain": "data.usajobs.gov", "signup": "https://developer.usajobs.gov/apirequest/",
                "what": "Federal government jobs"},
}


def api_key_set(settings, t: str) -> bool:
    if t == "adzuna":
        return bool(settings.adzuna_app_id and settings.adzuna_app_key.get_secret_value())
    if t == "careeronestop":
        return bool(settings.careeronestop_user_id.get_secret_value() and settings.careeronestop_token.get_secret_value())
    return bool(settings.usajobs_api_key.get_secret_value())


@router.post("/sources/api/{stype}/toggle")
def api_source_toggle(request: Request, stype: str):
    if stype not in JOB_APIS:
        return _go("/schedules", "Unknown API")
    r = rt(request)
    with session_scope(r.sm) as s:
        src = s.scalars(select(Source).where(Source.type == stype)).first()
        if src is None:
            src = Source(type=stype, name=JOB_APIS[stype]["name"], domain=JOB_APIS[stype]["domain"], config={},
                         enabled=True)
            s.add(src)
            state = True
        else:
            src.enabled = not src.enabled
            state = src.enabled
    _sync_scheduler(request)
    msg = f"{JOB_APIS[stype]['name']} " + ("on" if state else "off")
    if state and not api_key_set(r.settings, stype):
        msg += ". It needs its key in /etc/jobhound/jobhound.env before it can search"
    return _go("/schedules", msg)


@router.post("/sources/{sid}/toggle")
def source_toggle(request: Request, sid: int):
    from app.fetch.breaker import Breaker

    r = rt(request)
    with session_scope(r.sm) as s:
        src = s.get(Source, sid)
        src.enabled = not src.enabled
        if src.enabled:
            src.status = "ok"
            src.consecutive_failures = 0
        dom, state = src.domain, src.enabled
    if state and dom:
        Breaker(r.sm, r.clock).reset(dom)  # the user turned it back on (§4)
    _sync_scheduler(request)
    return _go("/schedules", "Source " + ("on" if state else "off"))


@router.post("/schedules/indeed")
def set_indeed(request: Request, cron: str = Form(...)):
    from app.scheduler import ScheduleRejected, set_indeed_cron

    try:
        set_indeed_cron(rt(request).settings, rt(request).sm, cron)
    except ScheduleRejected as e:
        return _go("/schedules", f"Rejected: {e}")
    _sync_scheduler(request)
    return _go("/schedules", "Indeed schedule saved")


@router.post("/schedules/llm-window")
def set_window(request: Request, time: str = Form(...)):
    from app.scheduler import ScheduleRejected, set_llm_window

    try:
        set_llm_window(rt(request).settings, rt(request).sm, time)
    except ScheduleRejected as e:
        return _go("/schedules", f"Rejected: {e}")
    _sync_scheduler(request)
    return _go("/schedules", "LLM window saved")


# ------------------------------------------------------------------ settings
@router.get("/settings")
def settings_page(request: Request):
    r = rt(request)
    st = r.settings
    return render(request, "settings.html", {"title": "Settings", "s": st, "test": request.query_params.get("test")})


@router.post("/settings/test-llm")
async def test_llm(request: Request):
    """Health + model id only: neither wakes Ryzenous."""
    r = rt(request)
    gw = r.gateway()
    try:
        h = await gw.health()
        try:
            model = await gw.model_id() if h.reachable else None
        except Exception:
            model = None
    finally:
        await gw.aclose()
    msg = (f"Gateway {'reachable' if h.reachable else 'unreachable'}; GPU PC {'awake' if h.host_awake else 'asleep'}; "
           f"mode {h.reported_mode}; model {model or 'unknown'}")
    return _go("/settings", msg)


@router.post("/settings/test-email")
def test_email(request: Request):
    from app.notify.digest import send_test_email

    res = send_test_email(rt(request).settings)
    return _go("/settings", {"sent": "Test email sent", "not_configured": "SMTP is not configured"}.get(
        res["status"], f"Test email failed ({res.get('error_class')})"))


# ------------------------------------------------------------------ notifications
@router.get("/notifications")
def notifications(request: Request):
    with session_scope(rt(request).sm) as s:
        items = list(s.scalars(select(Notification).order_by(Notification.id.desc()).limit(200)))
        for n in items:
            n.read = True
    return render(request, "notifications.html", {"title": "Notifications", "items": items, "unread": 0})
