"""Dedupe and ingest (SPEC §6).

canonical_url: lowercase host, strip tracking params and fragments.
fingerprint = sha1(norm(company) | norm(title) | norm(location)).
A canonical_url or fingerprint match merges: add a job_source row, update
last_seen_at, and prefer the ATS record's data over the aggregator's.
A job not seen for 3 runs of its source is set inactive. Match status is
never touched here, so hidden/rejected jobs stay hidden when reposted.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass, field
from typing import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import Company, Job, JobSource, Source
from app.pipeline.normalize import (
    html_to_text,
    infer_seniority,
    norm_company,
    norm_title,
    parse_location,
    parse_salary,
    remote_type,
)
from app.sources.base import ATS_TYPES, RawJob
from app.timeutil import utcnow

TRACKING_PARAMS = {"gh_src", "gh_jid_src", "src", "source", "ref", "referrer", "refid", "trk", "trkinfo", "lever-source",
                   "lever-origin", "fbclid", "gclid", "mc_cid", "mc_eid", "igshid", "from", "vjs", "tk", "_ga",
                   "ashby_jid_src", "utm"}
INACTIVE_AFTER_MISSED_RUNS = 3


def canonical_url(url: str | None) -> str | None:
    if not url:
        return None
    p = urlsplit(url.strip())
    host = (p.hostname or "").lower()
    if not host or p.scheme.lower() not in ("http", "https"):
        return None  # javascript:, data:, file: ... never stored as links
    netloc = host + (f":{p.port}" if p.port and p.port not in (80, 443) else "")
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=False)
         if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS]
    path = p.path.rstrip("/") or "/"
    return urlunsplit(("https" if p.scheme in ("http", "https") else p.scheme, netloc, path, urlencode(sorted(q)), ""))


def fingerprint(company: str | None, title: str | None, location_key: str) -> str:
    key = f"{norm_company(company)}|{norm_title(title)}|{location_key}"
    return hashlib.sha1(key.encode()).hexdigest()


@dataclass
class NormJob:
    raw: RawJob
    title: str
    company: str | None
    canonical_url: str | None
    fingerprint: str
    location_norm: dict
    remote_type: str
    salary_min: float | None
    salary_max: float | None
    currency: str | None
    seniority: str | None
    description_text: str
    flags: list[str] = field(default_factory=list)


def normalize(raw: RawJob) -> NormJob:
    loc = parse_location(raw.location_raw)
    desc = html_to_text(raw.description_html)
    smin, smax, cur = raw.salary_min, raw.salary_max, raw.currency
    if smin is None and smax is None:
        smin, smax, cur = parse_salary(desc)
    flags = [] if (smin or smax) else ["salary_unknown"]
    return NormJob(
        raw=raw,
        title=raw.title.strip(),
        company=raw.company_name,
        canonical_url=canonical_url(raw.url),
        fingerprint=fingerprint(raw.company_name, raw.title, loc.key()),
        location_norm=loc.as_dict(),
        remote_type=remote_type(loc, raw.remote_hint),
        salary_min=smin,
        salary_max=smax,
        currency=cur or ("USD" if (smin or smax) else None),
        seniority=infer_seniority(raw.title),
        description_text=desc,
        flags=flags,
    )


def get_or_create_company(s: Session, name: str | None) -> Company | None:
    if not name:
        return None
    n = norm_company(name)
    if not n:
        return None
    c = s.scalar(select(Company).where(Company.normalized_name == n))
    if c is None:
        c = Company(name=name.strip(), normalized_name=n)
        s.add(c)
        s.flush()
    return c


@dataclass
class IngestStats:
    fetched: int = 0
    new: int = 0
    merged: int = 0
    updated_from_ats: int = 0
    deactivated: int = 0
    new_job_ids: list[int] = field(default_factory=list)


def _apply(job: Job, nj: NormJob, company: Company | None) -> None:
    job.title = nj.title
    job.company_id = company.id if company else job.company_id
    job.canonical_url = nj.canonical_url or job.canonical_url
    job.location_raw = nj.raw.location_raw
    job.location_norm = nj.location_norm
    job.remote_type = nj.remote_type
    job.salary_min, job.salary_max, job.currency = nj.salary_min, nj.salary_max, nj.currency
    job.seniority = nj.seniority
    job.description_text = nj.description_text
    job.posted_at = nj.raw.posted_at or job.posted_at
    job.raw = nj.raw.raw
    job.data_source_type = nj.raw.source_type
    keep = [f for f in (job.flags or []) if f not in ("salary_unknown",)]
    job.flags = sorted(set(keep) | set(nj.flags))


def _fill_missing(job: Job, nj: NormJob) -> None:
    """Aggregator data never overwrites ATS data; it only fills gaps."""
    if job.salary_min is None and job.salary_max is None and (nj.salary_min or nj.salary_max):
        job.salary_min, job.salary_max, job.currency = nj.salary_min, nj.salary_max, nj.currency
        job.flags = [f for f in (job.flags or []) if f != "salary_unknown"]
    if not job.description_text and nj.description_text:
        job.description_text = nj.description_text
    if job.posted_at is None:
        job.posted_at = nj.raw.posted_at


def ingest(s: Session, source: Source, raws: Iterable[RawJob], *, now: dt.datetime | None = None,
           complete: bool = True) -> IngestStats:
    """Store one run's results for `source`.

    complete=True: a full listing; increments source.run_count and deactivates stale jobs.
    complete=False: a partial run (blocked / budget): stores what arrived, no run counted, no deactivation.
    """
    now = now or utcnow()
    st = IngestStats()
    if complete:
        source.run_count = (source.run_count or 0) + 1
    run_no = source.run_count or 0
    seen_job_ids: set[int] = set()
    for raw in raws:
        st.fetched += 1
        nj = normalize(raw)
        conds = [Job.fingerprint == nj.fingerprint]
        if nj.canonical_url:
            conds.append(Job.canonical_url == nj.canonical_url)
        job = s.scalars(select(Job).where(or_(*conds)).order_by(Job.id)).first()
        company = get_or_create_company(s, nj.company)
        if job is None:
            job = Job(fingerprint=nj.fingerprint, first_seen_at=now, last_seen_at=now, is_active=True, flags=[])
            _apply(job, nj, company)
            s.add(job)
            s.flush()
            st.new += 1
            st.new_job_ids.append(job.id)
        else:
            if job.id not in seen_job_ids:
                st.merged += 1
            existing_is_ats = job.data_source_type in ATS_TYPES
            if raw.is_ats and (not existing_is_ats or job.data_source_type == raw.source_type):
                if not existing_is_ats:
                    st.updated_from_ats += 1
                fp = job.fingerprint
                _apply(job, nj, company)
                job.fingerprint = fp  # identity stays stable
            else:
                _fill_missing(job, nj)
            job.last_seen_at = now
            job.is_active = True
        seen_job_ids.add(job.id)
        link = s.scalar(select(JobSource).where(JobSource.job_id == job.id, JobSource.source_id == source.id))
        safe_url = raw.url if canonical_url(raw.url) else None
        if link is None:
            s.add(JobSource(job_id=job.id, source_id=source.id, source_url=safe_url, last_seen_run=run_no))
        else:
            link.source_url = safe_url
            link.last_seen_run = run_no
    s.flush()
    if complete:
        st.deactivated = _deactivate_stale(s, source, run_no)
    source.last_run_at = now
    return st


def _deactivate_stale(s: Session, source: Source, run_no: int) -> int:
    stale = s.scalars(
        select(JobSource).where(JobSource.source_id == source.id,
                                JobSource.last_seen_run <= run_no - INACTIVE_AFTER_MISSED_RUNS)
    ).all()
    n = 0
    for link in stale:
        job = s.get(Job, link.job_id)
        if job is None or not job.is_active:
            continue
        # still listed by another source recently? keep active
        others = s.scalars(select(JobSource).where(JobSource.job_id == job.id, JobSource.source_id != source.id)).all()
        if any(_recent(s, o) for o in others):
            continue
        job.is_active = False
        n += 1
    return n


def _recent(s: Session, link: JobSource) -> bool:
    src = s.get(Source, link.source_id)
    return bool(src and (src.run_count or 0) - link.last_seen_run < INACTIVE_AFTER_MISSED_RUNS)
