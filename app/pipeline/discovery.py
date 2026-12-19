"""Discovery loop (Justin, 2026-12-20): employers seen in official-API results whose posting link points at a
supported ATS board are added to the watchlist with that board as a source. No extra requests: the ATS and
slug come from the link itself. Capped per local day (DISCOVERY_MAX_NEW_PER_DAY)."""

from __future__ import annotations

import datetime as dt
from typing import Iterable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import Company
from app.pipeline.normalize import norm_company
from app.sources.base import RawJob
from app.sources.detect import detect_from_text
from app.timeutil import local_day_bounds_utc


def discovered_today(s: Session, settings: Settings, now: dt.datetime) -> int:
    start, end = local_day_bounds_utc(now, settings.tz)
    return int(s.scalar(select(func.count(Company.id)).where(Company.origin == "discovered",
                                                             Company.discovered_at >= start,
                                                             Company.discovered_at < end)) or 0)


def discover_from(s: Session, settings: Settings, raws: Iterable[RawJob], now: dt.datetime) -> dict[str, int]:
    from app.seed import sync_company_sources

    stats = {"seen_ats_links": 0, "added": 0, "known": 0, "capped": 0, "excluded": 0}
    budget = settings.discovery_max_new_per_day - discovered_today(s, settings, now)
    for raw in raws:
        d = detect_from_text(raw.url or "")
        if d is None or not raw.company_name:
            continue
        stats["seen_ats_links"] += 1
        n = norm_company(raw.company_name)
        c = s.scalars(select(Company).where(Company.normalized_name == n)).first()
        if c is not None and (c.ats_type or c.excluded):
            stats["excluded" if c.excluded else "known"] += 1
            continue
        if budget <= 0:
            stats["capped"] += 1
            continue
        if c is None:
            c = Company(name=raw.company_name.strip()[:200], normalized_name=n)
            s.add(c)
        c.ats_type = d.ats_type
        c.ats_slug = d.slug
        c.on_watchlist = True
        c.origin = "discovered"
        c.discovered_at = now
        s.flush()
        sync_company_sources(s, c)
        budget -= 1
        stats["added"] += 1
    return stats
