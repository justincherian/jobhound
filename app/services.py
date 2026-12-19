"""Glue used by the CLI, the web UI and the scheduler: run a profile, score now."""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import session_scope
from app.embed.base import Embedder
from app.fetch.fetcher import Fetcher
from app.llm.gateway import Gateway
from app.llm.queue import drain
from app.models import LlmQueue, RunLog, SearchProfile, Source
from app.pipeline.matching import enqueue, match_profile
from app.pipeline.prefilter import build_prefilter
from app.pipeline.runner import run_source
from app.sources import JOB_API_TYPES

INDEED_MAX_TERMS = 8


def indeed_query_for(profile: SearchProfile) -> str:
    terms = [t for t in (profile.keywords or {}).get("titles", [])][:INDEED_MAX_TERMS]
    return " OR ".join(f'"{t}"' if " " in t else t for t in terms)


def _sources_for(s: Session) -> list[Source]:
    return list(s.scalars(select(Source).where(Source.enabled.is_(True)).order_by(Source.id)))


async def run_profile(settings: Settings, sm: sessionmaker[Session], fetcher: Fetcher, embedder: Embedder,
                      profile_id: int, *, trigger: str = "manual", source_types: tuple[str, ...] | None = None,
                      progress=None) -> dict[str, Any]:
    """progress(stage, done, total): optional callback for the live task card."""
    """Scrape every enabled source with this profile's pre-filter, then embed + filter + queue
    scoring for all enabled profiles. Obeys cache TTLs and budgets (it goes through the Fetcher)."""
    t0 = time.monotonic()
    with session_scope(sm) as s:
        profile = s.get(SearchProfile, profile_id)
        if profile is None:
            return {"profile_id": profile_id, "status": "missing"}
        # one run per profile at a time (a double click or a second process must not start a second scrape)
        import datetime as _dt

        recent = fetcher.clock.now() - _dt.timedelta(hours=1)
        running = s.scalars(select(RunLog).where(RunLog.kind == "profile", RunLog.profile_id == profile_id,
                                                 RunLog.status == "running", RunLog.started_at >= recent)).first()
        if running is not None:
            return {"profile_id": profile_id, "status": "already_running", "run_id": running.id}
        prefilter = build_prefilter([profile])
        sources = [(x.id, x.type) for x in _sources_for(s) if source_types is None or x.type in source_types]
        indeed_q = indeed_query_for(profile)
        api_queries = list((profile.keywords or {}).get("titles", []))
        api_locations = list((profile.filters or {}).get("locations") or [])  # none -> nationwide
        run = RunLog(kind="profile", profile_id=profile_id, trigger=trigger, started_at=fetcher.clock.now())
        s.add(run)
        s.flush()
        run_id = run.id
    results, new_ids, blocked = [], [], []
    if progress:
        progress("scraping", 0, len(sources))
    for n_done, (sid, stype) in enumerate(sources, start=1):
        if stype in JOB_API_TYPES:
            r = await _run_with_params(sm, fetcher, sid, prefilter, trigger, profile_id,
                                       {"queries": api_queries, "locations": api_locations})
        elif stype == "indeed":
            r = await _run_indeed(sm, fetcher, sid, prefilter, indeed_q, trigger, profile_id)
        else:
            r = await run_source(sm, fetcher, sid, prefilter=prefilter, trigger=trigger, profile_id=profile_id)
        results.append({k: r.get(k) for k in ("source_id", "type", "domain", "status", "fetched", "new", "merged",
                                              "error_class")})
        new_ids += r.get("new_job_ids") or []
        blocked += r.get("blocked_domains") or []
        if progress:
            progress("scraping", n_done, len(sources))
    match_stats = {}
    if progress:
        progress("matching", len(sources), len(sources))
    with session_scope(sm) as s:
        profile_ids = [p.id for p in s.scalars(select(SearchProfile).where(SearchProfile.enabled.is_(True)))]
    if profile_id not in profile_ids:
        profile_ids.append(profile_id)
    for pid in profile_ids:
        st = match_profile(sm, settings, embedder, pid, now=fetcher.clock.now())
        match_stats[pid] = {"passed_filters": st.passed_filters, "queued_for_llm": st.queued_for_llm,
                            "embedded": st.embedded, "suspicious": st.suspicious}
    summary = {
        "profile_id": profile_id,
        "sources": results,
        "jobs_fetched": sum(r.get("fetched") or 0 for r in results),
        "jobs_new": len(new_ids),
        "jobs_merged": sum(r.get("merged") or 0 for r in results),
        "blocked_domains": sorted(set(blocked)),
        "match": match_stats,
        "seconds": round(time.monotonic() - t0, 3),
    }
    with session_scope(sm) as s:
        if new_ids:
            from app.notify.base import notify

            notify(s, "new_jobs", {"profile_id": profile_id, "jobs_new": len(new_ids)}, now=fetcher.clock.now())
        run = s.get(RunLog, run_id)
        run.finished_at = fetcher.clock.now()
        run.status = "ok" if not blocked else "partial"
        run.jobs_fetched = summary["jobs_fetched"]
        run.jobs_new = summary["jobs_new"]
        run.jobs_merged = summary["jobs_merged"]
        run.blocked_domains = summary["blocked_domains"]
    return summary


async def _run_with_params(sm, fetcher, sid, prefilter, trigger, profile_id, runtime: dict):
    """Job APIs search with the profile's own titles and location for this run (not persisted)."""
    with session_scope(sm) as s:
        src = s.get(Source, sid)
        original = dict(src.config or {})
        src.config = {**original, **{k: v for k, v in runtime.items() if k not in original}}
    try:
        return await run_source(sm, fetcher, sid, prefilter=prefilter, trigger=trigger, profile_id=profile_id)
    finally:
        with session_scope(sm) as s:
            s.get(Source, sid).config = original


async def _run_indeed(sm, fetcher, sid, prefilter, query, trigger, profile_id):
    """Indeed sources without configured queries use the profile's titles as one OR query."""
    with session_scope(sm) as s:
        src = s.get(Source, sid)
        has_queries = bool((src.config or {}).get("queries"))
        if not has_queries:
            original = dict(src.config or {})
            src.config = {**original, "queries": [query] if query else []}
    try:
        return await run_source(sm, fetcher, sid, prefilter=prefilter, trigger=trigger, profile_id=profile_id)
    finally:
        if not has_queries:
            with session_scope(sm) as s:
                s.get(Source, sid).config = original


async def score_now(settings: Settings, sm: sessionmaker[Session], gateway: Gateway, clock, *,
                    job_ids: list[int] | None = None, profile_id: int | None = None,
                    limit: int | None = None) -> dict[str, Any]:
    """A click: queue (if needed) and score the given jobs, or everything queued."""
    with session_scope(sm) as s:
        ids: list[int] = []
        if job_ids:
            pids = [profile_id] if profile_id else [p.id for p in s.scalars(
                select(SearchProfile).where(SearchProfile.enabled.is_(True)))]
            for jid in job_ids:
                for pid in pids:
                    enqueue(s, "score", {"job_id": jid, "profile_id": pid}, origin="user")
            for it in s.scalars(select(LlmQueue).where(LlmQueue.status == "queued", LlmQueue.kind == "score")):
                if it.payload.get("job_id") in job_ids and (profile_id is None or it.payload.get("profile_id") == profile_id):
                    it.origin = "user"
                    ids.append(it.id)
        else:
            ids = list(s.scalars(select(LlmQueue.id).where(LlmQueue.status == "queued").order_by(LlmQueue.id)))
        if limit:
            ids = ids[:limit]
    res = await drain(settings, sm, gateway, clock, origin="user", item_ids=ids)
    return res.summary()
