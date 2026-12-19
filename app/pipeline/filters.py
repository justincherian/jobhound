"""Per-profile hard filters, applied before the LLM (SPEC §6).

profile.filters:  locations[], remote_ok, remote_types[], salary_floor, seniority[], max_age_days
profile.keywords: titles[] (the job title must match one), must_have[] (any), exclude[]
Excluded companies: company.excluded, plus CURRENT_EMPLOYER from settings.
Unknowns never reject: they add a note (salary_unknown, location_unknown, seniority_unknown).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

from app.models import Company, Job
from app.pipeline.normalize import basic_norm, norm_company, norm_title, parse_location
from app.pipeline.prefilter import expand_keyword, location_rule, phrase_in


def _near_ok(near: str, filters: dict[str, Any]) -> bool:
    from app.sources.job_apis import area

    places = {area(l) for l in filters.get("locations") or []}
    if not places:
        return True  # no location filter on this profile
    return near in places or (near == "" and bool(filters.get("remote_ok")))


@dataclass
class FilterResult:
    passed: bool
    reasons: list[str] = field(default_factory=list)  # why rejected
    notes: list[str] = field(default_factory=list)    # informational flags


def apply_filters(job: Job, company: Company | None, filters: dict[str, Any], keywords: dict[str, Any], *,
                  excluded_names: set[str], now: dt.datetime) -> FilterResult:
    r = FilterResult(passed=True)
    # title keywords: a job belongs to a profile only if its title matches one of them (as at scrape time)
    titles = [e for kw in keywords.get("titles") or [] for e in expand_keyword(kw)]
    if titles and not any(phrase_in(k, norm_title(job.title)) for k in titles):
        r.reasons.append("title")
    # excluded companies
    cname = norm_company(company.name) if company else ""
    if company is not None and (company.excluded or cname in excluded_names):
        r.reasons.append("excluded_company")
    # location / remote
    loc = parse_location(job.location_raw)
    near = (job.raw or {}).get("near") if isinstance(job.raw, dict) else None
    if near is not None and _near_ok(near, filters):
        pass  # found by a job API searching within 50 miles of one of this profile's places
    elif loc.unknown:
        r.notes.append("location_unknown")
    elif not location_rule(filters).allows(job.location_raw):
        r.reasons.append("location")
    rtypes = filters.get("remote_types") or []
    if rtypes and job.remote_type != "unknown" and job.remote_type not in rtypes:
        r.reasons.append("remote_type")
    # salary floor: only when a salary is listed
    floor = filters.get("salary_floor")
    if job.salary_min is None and job.salary_max is None:
        r.notes.append("salary_unknown")
    elif floor and (job.salary_max or job.salary_min or 0) < float(floor):
        r.reasons.append("salary_floor")
    # seniority
    allowed = set(filters.get("seniority") or [])
    if allowed:
        if job.seniority is None:
            r.notes.append("seniority_unknown")
        elif job.seniority not in allowed:
            r.reasons.append("seniority")
    # keywords
    hay = basic_norm(f"{job.title}\n{job.description_text or ''}")
    must = [e for kw in keywords.get("must_have") or [] for e in expand_keyword(kw)]
    if must and not any(phrase_in(k, hay) for k in must):
        r.reasons.append("must_have")
    excl = [e for kw in keywords.get("exclude") or [] for e in expand_keyword(kw)]
    if any(phrase_in(k, hay) for k in excl):
        r.reasons.append("exclude_keyword")
    # age
    max_age = filters.get("max_age_days")
    if max_age and job.posted_at and (now - job.posted_at) > dt.timedelta(days=int(max_age)):
        r.reasons.append("max_age")
    r.passed = not r.reasons
    return r
