"""Run one source: discover through the politeness layer, then ingest.

Returns a summary (counts, status, domain, error class): never posting text.
"""

from __future__ import annotations

import time
from dataclasses import asdict
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.db import session_scope
from app.fetch.errors import Blocked, FetchError, FetchRefused
from app.fetch.fetcher import Fetcher
from app.models import RunLog, Source
from app.pipeline.dedupe import ingest
from app.sources import ADAPTERS
from app.sources.base import PreFilter, keep_all


async def run_source(sm: sessionmaker[Session], fetcher: Fetcher, source_id: int, *,
                     prefilter: PreFilter = keep_all, trigger: str = "schedule",
                     profile_id: int | None = None) -> dict[str, Any]:
    with session_scope(sm) as s:
        src = s.get(Source, source_id)
        if src is None:
            return {"source_id": source_id, "status": "missing"}
        stype, params, enabled = src.type, dict(src.config or {}), src.enabled
        run = RunLog(kind="source", source_id=source_id, profile_id=profile_id, trigger=trigger,
                     started_at=fetcher.clock.now())
        s.add(run)
        s.flush()
        run_id = run.id
    adapter_cls = ADAPTERS[stype]
    try:
        domain = adapter_cls.domain_for(params)
    except (KeyError, ValueError) as e:
        summary = {"source_id": source_id, "type": stype, "status": "bad_config", "error_class": type(e).__name__}
        _finish(sm, run_id, fetcher, "bad_config", summary)
        return summary
    with session_scope(sm) as s:  # keep source.domain in sync so breaker pauses/disables reach the source
        src = s.get(Source, source_id)
        if src.domain != domain:
            src.domain = domain
    summary: dict[str, Any] = {"source_id": source_id, "type": stype, "domain": domain}
    if not enabled:
        summary["status"] = "disabled"
        _finish(sm, run_id, fetcher, "skipped", summary)
        return summary
    adapter = adapter_cls(fetcher)
    t0 = time.monotonic()
    status, error_class, raws = "ok", None, []
    try:
        raws = await adapter.discover(params, prefilter)
    except FetchRefused as e:
        status, error_class = e.reason, type(e).__name__
    except Blocked as e:
        status, error_class = "blocked", f"Blocked:{e.kind}"
        summary["blocked_domains"] = [e.domain]
    except FetchError as e:
        status, error_class = "error", f"FetchError:{e.status}"
    except (ValueError, KeyError, TypeError) as e:  # unexpected shape, or a missing API key
        from app.sources.job_apis import MissingKey

        status, error_class = ("missing_key", "MissingKey") if isinstance(e, MissingKey) else ("parse_error", type(e).__name__)
    if status != "ok":
        raws = adapter.collected  # partial results survive a mid-run stop
    complete = status == "ok" and not adapter.stats.errors.get("budget_exhausted")
    summary["discover"] = asdict(adapter.stats)
    summary["complete"] = complete
    with session_scope(sm) as s:
        src = s.get(Source, source_id)
        if raws or status == "ok":
            st = ingest(s, src, raws, now=fetcher.clock.now(), complete=complete)
            summary.update(fetched=st.fetched, new=st.new, merged=st.merged, deactivated=st.deactivated,
                           new_job_ids=st.new_job_ids)
        from app.sources import JOB_API_TYPES

        if stype in JOB_API_TYPES and raws:
            from app.pipeline.discovery import discover_from

            summary["discovery"] = discover_from(s, fetcher.settings, raws, fetcher.clock.now())
        if status == "ok":
            src.consecutive_failures = 0
            if src.status not in ("paused", "disabled_blocked"):
                src.status = "ok"
        else:
            src.consecutive_failures = (src.consecutive_failures or 0) + 1
            if src.status not in ("paused", "disabled_blocked"):
                src.status = status
        src.last_run_at = fetcher.clock.now()
    summary["status"] = status
    summary["error_class"] = error_class
    summary["seconds"] = round(time.monotonic() - t0, 3)
    _finish(sm, run_id, fetcher, status, summary)
    return summary


def _finish(sm, run_id: int, fetcher: Fetcher, status: str, summary: dict[str, Any]) -> None:
    with session_scope(sm) as s:
        run = s.get(RunLog, run_id)
        run.finished_at = fetcher.clock.now()
        run.status = status
        run.jobs_fetched = summary.get("fetched", 0)
        run.jobs_new = summary.get("new", 0)
        run.jobs_merged = summary.get("merged", 0)
        run.blocked_domains = summary.get("blocked_domains", [])
        run.error_class = summary.get("error_class")
