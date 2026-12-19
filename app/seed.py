"""Seed data (SPEC §11, §16): `import-seed seed.yaml` / `export-seed`, lossless round trip.

Format:
excluded_companies: [<CURRENT_EMPLOYER>, ...]
indeed: {enabled: true, location: "San Francisco Bay Area, CA"}          # optional
profiles:
  - {name, keywords: [...], exclude_keywords: [...], locations: [...], remote_ok, seniority: [...],
     salary_floor, must_have: [...], max_age_days, remote_types: [...], schedule_cron, enabled}   # last 5 optional
watchlist:
  - {company, careers_url, ats_type?, ats_slug?}   # ATS auto-detected later; never guessed

`<CURRENT_EMPLOYER>` maps to CURRENT_EMPLOYER from the env file on import and back on export,
so the real employer name never lands in an exported file.
"""

from __future__ import annotations

from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import session_scope
from app.models import Company, SearchProfile, Source
from app.pipeline.normalize import norm_company
from app.sources.base import ATS_TYPES

PLACEHOLDER = "<CURRENT_EMPLOYER>"
OPTIONAL_PROFILE_KEYS = ("must_have", "max_age_days", "remote_types", "schedule_cron", "enabled")


def _company(s: Session, name: str) -> Company:
    n = norm_company(name) or name.strip().lower()
    c = s.scalars(select(Company).where(Company.normalized_name == n)).first()
    if c is None:
        c = Company(name=name.strip(), normalized_name=n)
        s.add(c)
        s.flush()
    return c


def source_params(c: Company) -> tuple[str, dict[str, Any], str] | None:
    """(type, config, domain) for a company's ATS, or None."""
    if c.ats_type == "workday" and c.ats_slug and "/" in c.ats_slug:
        host, site = c.ats_slug.split("/", 1)
        return "workday", {"host": host, "site": site, "company": c.name}, host
    if c.ats_type and c.ats_slug and c.ats_type != "workday":
        from app.sources import ADAPTERS

        cls = ADAPTERS.get(c.ats_type)
        if cls is None:
            return None
        params = {"slug": c.ats_slug, "company": c.name}
        return c.ats_type, params, cls.domain_for(params)
    return None


def sync_company_sources(s: Session, c: Company) -> str:
    """Create/update this company's source: its ATS if known, else a watchlist_html source. Returns the type."""
    existing = [x for x in s.scalars(select(Source)) if (x.config or {}).get("company_id") == c.id]
    sp = source_params(c)
    if sp:
        stype, cfg, dom = sp
    elif c.careers_url:
        from urllib.parse import urlsplit

        stype, cfg, dom = "watchlist_html", {"careers_url": c.careers_url, "company": c.name}, \
            (urlsplit(c.careers_url).hostname or "").lower()
    else:
        for x in existing:
            x.enabled = False
        return "none"
    cfg["company_id"] = c.id
    keep = None
    for x in existing:
        if x.type == stype:
            keep = x
        else:
            s.delete(x)  # e.g. watchlist_html replaced by the detected ATS
    if keep is None:
        keep = Source(type=stype, name=c.name, config=cfg, domain=dom, enabled=c.on_watchlist and not c.excluded)
        s.add(keep)
    else:
        keep.config, keep.domain = cfg, dom
    return stype


def import_seed(settings: Settings, sm: sessionmaker[Session], data: dict[str, Any] | str) -> dict[str, Any]:
    if isinstance(data, str):
        data = yaml.safe_load(data) or {}
    stats = {"excluded": 0, "profiles": 0, "watchlist": 0, "sources": 0}
    emp = settings.current_employer
    with session_scope(sm) as s:
        for name in data.get("excluded_companies") or []:
            real = emp if (name == PLACEHOLDER and not emp.startswith("<")) else name
            c = _company(s, str(real))
            c.excluded = True
            stats["excluded"] += 1
        for p in data.get("profiles") or []:
            prof = s.scalars(select(SearchProfile).where(SearchProfile.name == p["name"])).first()
            if prof is None:
                prof = SearchProfile(name=p["name"])
                s.add(prof)
            prof.keywords = {"titles": list(p.get("keywords") or []), "exclude": list(p.get("exclude_keywords") or []),
                             "must_have": list(p.get("must_have") or [])}
            prof.filters = {"locations": list(p.get("locations") or []), "remote_ok": bool(p.get("remote_ok")),
                            "seniority": list(p.get("seniority") or []), "salary_floor": p.get("salary_floor"),
                            "max_age_days": p.get("max_age_days"), "remote_types": list(p.get("remote_types") or [])}
            if p.get("schedule_cron"):
                from app.scheduler import validate_scrape_cron

                validate_scrape_cron(p["schedule_cron"], "ats", settings.tz)
            prof.schedule_cron = p.get("schedule_cron")
            prof.enabled = bool(p.get("enabled", True))
            prof.temporary = False
            stats["profiles"] += 1
        for w in data.get("watchlist") or []:
            c = _company(s, w["company"])
            c.on_watchlist = True
            c.careers_url = w.get("careers_url") or None
            if w.get("ats_type") in ATS_TYPES and w.get("ats_slug"):
                c.ats_type, c.ats_slug = w["ats_type"], w["ats_slug"]
            s.flush()
            if sync_company_sources(s, c) != "none":
                stats["sources"] += 1
            stats["watchlist"] += 1
        ind = data.get("indeed")
        if ind is not None:
            src = s.scalars(select(Source).where(Source.type == "indeed")).first()
            if src is None:
                src = Source(type="indeed", name="Indeed", domain="www.indeed.com", config={})
                s.add(src)
            src.enabled = bool(ind.get("enabled", True))
            cfg = {"location": ind.get("location", "")}
            if ind.get("queries"):
                cfg["queries"] = list(ind["queries"])
            src.config = cfg
    return stats


def export_seed(settings: Settings, sm: sessionmaker[Session]) -> dict[str, Any]:
    emp_norm = norm_company(settings.current_employer)
    out: dict[str, Any] = {"excluded_companies": [], "profiles": [], "watchlist": []}
    with session_scope(sm) as s:
        for c in s.scalars(select(Company).where(Company.excluded.is_(True)).order_by(Company.id)):
            out["excluded_companies"].append(PLACEHOLDER if c.normalized_name == emp_norm else c.name)
        src = s.scalars(select(Source).where(Source.type == "indeed")).first()
        if src is not None:
            ind = {"enabled": src.enabled, "location": (src.config or {}).get("location", "")}
            if (src.config or {}).get("queries"):
                ind["queries"] = src.config["queries"]
            out["indeed"] = ind
        for p in s.scalars(select(SearchProfile).where(SearchProfile.temporary.is_(False)).order_by(SearchProfile.id)):
            k, f = p.keywords or {}, p.filters or {}
            row: dict[str, Any] = {"name": p.name, "keywords": k.get("titles", []),
                                   "exclude_keywords": k.get("exclude", []), "locations": f.get("locations", []),
                                   "remote_ok": bool(f.get("remote_ok")), "seniority": f.get("seniority", []),
                                   "salary_floor": f.get("salary_floor")}
            opt = {"must_have": k.get("must_have") or None, "max_age_days": f.get("max_age_days"),
                   "remote_types": f.get("remote_types") or None, "schedule_cron": p.schedule_cron,
                   "enabled": None if p.enabled else False}
            row.update({kk: v for kk, v in opt.items() if v is not None})
            out["profiles"].append(row)
        for c in s.scalars(select(Company).where(Company.on_watchlist.is_(True)).order_by(Company.id)):
            row = {"company": c.name, "careers_url": c.careers_url}
            if c.ats_type and c.ats_slug:
                row.update(ats_type=c.ats_type, ats_slug=c.ats_slug)
            out["watchlist"].append(row)
    return out


def dump(data: dict[str, Any]) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


async def detect_watchlist(sm: sessionmaker[Session], fetcher, *, only_unresolved: bool = True) -> dict[str, Any]:
    """Auto-detect ATS for watchlist companies (network: run in CT 110 only). Counts only."""
    from app.sources.detect import detect

    with session_scope(sm) as s:
        todo = [(c.id, c.careers_url) for c in s.scalars(select(Company).where(Company.on_watchlist.is_(True)))
                if c.careers_url and not (only_unresolved and c.ats_type)]
    stats: dict[str, int] = {"checked": 0, "resolved": 0, "unresolved": 0}
    hows: dict[str, int] = {}
    for cid, url in todo:
        d, how = await detect(fetcher, url)
        stats["checked"] += 1
        hows[how] = hows.get(how, 0) + 1
        with session_scope(sm) as s:
            c = s.get(Company, cid)
            if d:
                c.ats_type, c.ats_slug = d.ats_type, d.slug
                stats["resolved"] += 1
            else:
                stats["unresolved"] += 1
            sync_company_sources(s, c)
    stats["how"] = hows  # type: ignore[assignment]
    return stats


def parse_bulk(text: str) -> list[tuple[str, str]]:
    """Lines 'Company | https://careers...', 'https://careers...' or 'Company'. -> [(name, url)]"""
    from urllib.parse import urlsplit

    out: list[tuple[str, str]] = []
    for line in (text or "").splitlines():
        line = line.strip().strip(",")
        if not line or line.startswith("#"):
            continue
        name, url = "", ""
        if "|" in line:
            name, url = (x.strip() for x in line.split("|", 1))
        elif line.lower().startswith(("http://", "https://")):
            url = line
        else:
            name = line
        if url and not url.lower().startswith(("http://", "https://")):
            url = "https://" + url
        if url and not name:
            from app.sources.detect import detect_from_text

            d = detect_from_text(url)
            if d is not None:  # a job-board link names the company in its slug
                slug = d.slug.split("/")[-1] if d.ats_type != "workday" else d.params.get("tenant", d.slug)
                out.append((slug.replace("-", " ").replace("_", " ").title()[:200], url))
                continue
            host = (urlsplit(url).hostname or "").lower()
            parts = [p for p in host.split(".") if p not in ("www", "careers", "jobs", "com", "io", "ai", "co", "org", "net")]
            name = (parts[0] if parts else host).replace("-", " ").title()
        if name:
            out.append((name[:200], url))
    return out


async def import_companies(sm: sessionmaker[Session], fetcher, entries: list[tuple[str, str]], *,
                           progress=None) -> dict[str, int]:
    """Add companies to the watchlist and detect each one's job board (one careers-page request each,
    watchlist budget; none when the URL itself names the board)."""
    from app.sources.detect import detect, detect_from_text

    stats = {"added": 0, "resolved": 0, "careers_page_only": 0, "no_url": 0, "failed": 0}
    for n, (name, url) in enumerate(entries, start=1):
        if progress:
            progress(n - 1, len(entries))
        with session_scope(sm) as s:
            c = _company(s, name)
            c.on_watchlist = True
            c.origin = c.origin or "bulk"
            if url:
                c.careers_url = url
            s.flush()
            cid, curl, has_ats = c.id, c.careers_url, bool(c.ats_type)
        stats["added"] += 1
        if has_ats:
            stats["resolved"] += 1
            continue
        if not curl:
            stats["no_url"] += 1
            continue
        d = detect_from_text(curl)
        how = "url"
        if d is None:
            try:
                d, how = await detect(fetcher, curl)
            except Exception:
                d, how = None, "error"
        with session_scope(sm) as s:
            c = s.get(Company, cid)
            if d:
                c.ats_type, c.ats_slug = d.ats_type, d.slug
                stats["resolved"] += 1
            elif how == "error" or how.startswith("fetch_"):
                stats["failed"] += 1
            else:
                stats["careers_page_only"] += 1
            sync_company_sources(s, c)
    if progress:
        progress(len(entries), len(entries))
    return stats
