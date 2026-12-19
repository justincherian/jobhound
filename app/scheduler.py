"""Scheduling (SPEC §9). APScheduler (asyncio) with a SQLAlchemy jobstore in the app DB, so
jobs survive restarts; on startup the jobs are reconciled with the DB toggles.

Jobs (one modest run each, never a loop; coalesce + max_instances=1, misfires within 1 h run once):
- profile:<id>  profile.schedule_cron (default 06:30) -> ATS + watchlist sources for that profile
- indeed        app_setting indeed_cron (default 07:00) -> Indeed for every enabled profile
- llm_window    LLM_DAILY_WINDOW (default 07:20) -> drain the queue (auto), then the email digest

Rules enforced here (and by the UI, which calls the same validators):
- minimum intervals between scheduled runs: ATS 6 h, aggregators 24 h, watchlist 24 h
  (a profile cron may fire every >= 6 h; its watchlist sources are skipped if run < 24 h ago)
- LLM schedules may never fall in quiet hours (00:00-05:30) and must start before 23:00
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from typing import Any

from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from app.config import WINDOW_LATEST, in_quiet_hours
from app.db import get_setting, session_scope, set_setting
from app.fetch import limits as L
from app.models import Resume, SearchProfile, Source

log = logging.getLogger("jobhound.scheduler")

DEFAULT_PROFILE_CRON = "30 6 * * *"
DEFAULT_INDEED_CRON = "0 7 * * *"
from app.sources.base import AGGREGATOR_TYPES, ATS_TYPES  # noqa: E402

PROFILE_SOURCE_TYPES = ATS_TYPES + ("watchlist_html",)
MISFIRE_GRACE_S = 3600

_RUNTIME = None  # set by start(); APScheduler stores only "module:function" + args
_SCHEDULER = None
SYNC_EVERY_MIN = 5  # reconcile with DB edits made by other processes (e.g. `jobhound import-seed`); DB only


class ScheduleRejected(ValueError):
    pass


# ------------------------------------------------------------------ validation
def cron_trigger(expr: str, tz) -> CronTrigger:
    try:
        return CronTrigger.from_crontab(expr.strip(), timezone=tz)
    except ValueError as e:
        raise ScheduleRejected(f"invalid cron expression: {e}") from None


def min_interval(expr: str, tz, *, samples: int = 400) -> dt.timedelta:
    """Smallest gap between consecutive fires over the next ~year of a cron expression."""
    trig = cron_trigger(expr, tz)
    now = dt.datetime.now(tz)
    prev = None
    t = trig.get_next_fire_time(None, now)
    gaps = []
    for _ in range(samples):
        if t is None:
            break
        if prev is not None:
            gaps.append(t - prev)
        prev = t
        t = trig.get_next_fire_time(prev, prev + dt.timedelta(seconds=1))
    return min(gaps) if gaps else dt.timedelta(days=365)


def validate_scrape_cron(expr: str, kind: str, tz) -> None:
    """kind: ats|aggregator|watchlist. Refuses anything that fires more often than §4 allows."""
    need = L.MIN_RUN_INTERVAL[kind]
    got = min_interval(expr, tz)
    if got < need:
        raise ScheduleRejected(f"{kind} schedules must be at least {int(need.total_seconds() // 3600)} h apart "
                               f"(this one fires every {got})")


def validate_llm_time(t: dt.time | str) -> dt.time:
    if isinstance(t, str):
        try:
            hh, mm = t.strip().split(":")
            t = dt.time(int(hh), int(mm))
        except ValueError:
            raise ScheduleRejected("time must be HH:MM") from None
    if in_quiet_hours(t):
        raise ScheduleRejected("the LLM window can't be in quiet hours (00:00-05:30)")
    if t >= WINDOW_LATEST:
        raise ScheduleRejected("the LLM window must start before 23:00")
    return t


def llm_window_time(settings, sm) -> dt.time:
    with session_scope(sm) as s:
        v = get_setting(s, "llm_window")
    return validate_llm_time(v) if v else settings.llm_daily_window


def indeed_cron(sm) -> str:
    with session_scope(sm) as s:
        return get_setting(s, "indeed_cron") or DEFAULT_INDEED_CRON


def set_indeed_cron(settings, sm, expr: str) -> None:
    validate_scrape_cron(expr, "aggregator", settings.tz)
    with session_scope(sm) as s:
        set_setting(s, "indeed_cron", expr.strip())


def set_profile_cron(settings, sm, profile_id: int, expr: str | None) -> None:
    if expr:
        validate_scrape_cron(expr, "ats", settings.tz)
    with session_scope(sm) as s:
        s.get(SearchProfile, profile_id).schedule_cron = expr.strip() if expr else None


def set_llm_window(settings, sm, value: str) -> None:
    t = validate_llm_time(value)
    with session_scope(sm) as s:
        set_setting(s, "llm_window", t.strftime("%H:%M"))


# ------------------------------------------------------------------ job bodies
def _source_due(src: Source, now_utc: dt.datetime) -> bool:
    kind = "aggregator" if src.type in AGGREGATOR_TYPES else ("watchlist" if src.type == "watchlist_html" else "ats")
    if src.last_run_at is None:
        return True
    # a little slack so a daily job at the same minute isn't skipped by seconds of drift
    return now_utc - src.last_run_at >= L.MIN_RUN_INTERVAL[kind] - dt.timedelta(minutes=10)


async def run_profile_job(profile_id: int, source_types: tuple[str, ...] = PROFILE_SOURCE_TYPES) -> dict[str, Any]:
    from app.services import run_profile

    rt = _RUNTIME
    now = rt.clock.now()
    with session_scope(rt.sm) as s:
        p = s.get(SearchProfile, profile_id)
        if p is None or not p.enabled:
            return {"status": "disabled"}
        if p.resume_id:
            r = s.get(Resume, p.resume_id)
            if r is not None and not r.enabled:
                return {"status": "resume_disabled"}
        due = [src.type for src in s.scalars(select(Source).where(Source.enabled.is_(True)))
               if src.type in source_types and _source_due(src, now)]
    if not due:
        return {"status": "nothing_due"}
    f = rt.fetcher()
    try:
        return await run_profile(rt.settings, rt.sm, f, rt.embedder(), profile_id, trigger="schedule",
                                 source_types=tuple(sorted(set(due))))
    finally:
        await f.aclose()


async def indeed_job() -> dict[str, Any]:
    rt = _RUNTIME
    with session_scope(rt.sm) as s:
        pids = [p.id for p in s.scalars(select(SearchProfile).where(SearchProfile.enabled.is_(True),
                                                                    SearchProfile.temporary.is_(False)))]
    out = {}
    for pid in pids:
        out[pid] = await run_profile_job(pid, AGGREGATOR_TYPES)
    return out


async def llm_window_job() -> dict[str, Any]:
    from app.llm.queue import drain
    from app.notify.digest import send_digest

    rt = _RUNTIME
    gw = rt.gateway()
    try:
        res = await drain(rt.settings, rt.sm, gw, rt.clock, origin="auto")
    finally:
        await gw.aclose()
    digest = send_digest(rt.settings, rt.sm, now=rt.clock.now())
    return {"drain": res.summary(), "digest": digest}


def sync_job() -> dict[str, Any]:
    return _SCHEDULER.sync() if _SCHEDULER else {}


# ------------------------------------------------------------------ scheduler
@dataclass
class Scheduler:
    sched: AsyncIOScheduler
    runtime: Any

    def sync(self) -> dict[str, Any]:
        """Reconcile scheduled jobs with the DB (toggles, crons). Invalid schedules are skipped, never run."""
        st, sm, tz = self.runtime.settings, self.runtime.sm, self.runtime.settings.tz
        wanted: dict[str, tuple[Any, CronTrigger, tuple]] = {}
        skipped = []
        with session_scope(sm) as s:
            for p in s.scalars(select(SearchProfile)):
                resume_ok = True
                if p.resume_id:
                    r = s.get(Resume, p.resume_id)
                    resume_ok = r is None or r.enabled
                if not (p.enabled and resume_ok) or p.temporary:
                    continue
                expr = p.schedule_cron or DEFAULT_PROFILE_CRON
                try:
                    validate_scrape_cron(expr, "ats", tz)
                except ScheduleRejected:
                    skipped.append(f"profile:{p.id}")
                    continue
                wanted[f"profile:{p.id}"] = (run_profile_job, cron_trigger(expr, tz), (p.id,))
            has_indeed = s.scalars(select(Source).where(Source.type.in_(AGGREGATOR_TYPES),
                                                        Source.enabled.is_(True))).first()
        if has_indeed:
            expr = indeed_cron(sm)
            try:
                validate_scrape_cron(expr, "aggregator", tz)
                wanted["indeed"] = (indeed_job, cron_trigger(expr, tz), ())
            except ScheduleRejected:
                skipped.append("indeed")
        w = llm_window_time(st, sm)
        wanted["llm_window"] = (llm_window_job, CronTrigger(hour=w.hour, minute=w.minute, timezone=tz), ())
        from apscheduler.triggers.interval import IntervalTrigger

        wanted["sync"] = (sync_job, IntervalTrigger(minutes=SYNC_EVERY_MIN, timezone=tz), ())
        existing = {j.id: j for j in self.sched.get_jobs()}
        for jid in set(existing) - set(wanted):
            self.sched.remove_job(jid)
        for jid, (fn, trig, args) in wanted.items():
            old = existing.get(jid)
            if old is not None and str(old.trigger) == str(trig) and tuple(old.args) == tuple(args):
                continue  # unchanged: keep its next run time
            self.sched.add_job(fn, trig, args=args, id=jid, replace_existing=True, coalesce=True,
                               max_instances=1, misfire_grace_time=MISFIRE_GRACE_S)
        return {"jobs": sorted(wanted), "skipped": skipped}

    def jobs(self) -> list[dict[str, Any]]:
        return [{"id": j.id, "next_run": j.next_run_time} for j in self.sched.get_jobs()]

    def shutdown(self) -> None:
        if self.sched.running:
            self.sched.shutdown(wait=False)


def build(runtime, *, start: bool = True) -> Scheduler:
    global _RUNTIME, _SCHEDULER
    _RUNTIME = runtime
    sched = AsyncIOScheduler(
        jobstores={"default": SQLAlchemyJobStore(engine=runtime.sm.kw["bind"], tablename="apscheduler_jobs")},
        timezone=runtime.settings.tz,
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": MISFIRE_GRACE_S},
    )
    s = Scheduler(sched, runtime)
    _SCHEDULER = s
    if start:
        sched.start()
    s.sync()
    return s
