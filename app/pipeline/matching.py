"""Embed -> hard filters -> match rows -> queue LLM scoring (SPEC §6). No LLM here.

embed_score = max cosine similarity between the job vector and the resume's section vectors.
Keep the top K per profile plus everything above the threshold; queue those for llm_score.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import session_scope
from app.embed.base import Embedder, content_hash, from_blob, to_blob
from app.models import Company, Job, JobEmbedding, LlmQueue, Match, Resume, SearchProfile
from app.pipeline.filters import apply_filters
from app.pipeline.injection import is_suspicious
from app.pipeline.normalize import norm_company

_REQ_HEAD = re.compile(
    r"^\W*(requirements?|qualifications?|minimum qualifications|basic qualifications|preferred qualifications|"
    r"what you('| wi)ll (need|bring)|what we('re| are) looking for|you have|about you|must[- ]haves?|skills)\b",
    re.I | re.M)
MAX_WORDS = 350
CLOSED_STATUSES = ("hidden", "rejected", "applied")


def job_embed_text(job: Job, company_name: str | None) -> str:
    desc = job.description_text or ""
    m = _REQ_HEAD.search(desc)
    part = desc[m.start():] if m else desc
    words = part.split()[:MAX_WORDS]
    return "\n".join(x for x in (job.title, company_name or "", " ".join(words)) if x)


def resume_sections(master: dict[str, Any] | None) -> list[str]:
    if not master:
        return []
    out = []
    if master.get("summary"):
        out.append(str(master["summary"]))
    skills = [i for g in master.get("skills") or [] for i in (g.get("items") or [])]
    if skills:
        out.append("Skills: " + ", ".join(map(str, skills)))
    for w in master.get("work") or []:
        hl = [h["text"] if isinstance(h, dict) else str(h) for h in w.get("highlights") or []]
        out.append(f"{w.get('title', '')} at {w.get('company', '')}\n" + "\n".join(hl))
    for p in master.get("projects") or []:
        hl = [h["text"] if isinstance(h, dict) else str(h) for h in p.get("highlights") or []]
        out.append(f"{p.get('name', '')}: {p.get('description', '')}\n" + "\n".join(hl))
    return [s for s in out if s.strip()]


def ensure_job_embeddings(s: Session, embedder: Embedder, jobs: list[Job]) -> int:
    """Embed jobs whose text changed (content-hash cache). Returns the number embedded."""
    todo: list[tuple[Job, str, str]] = []
    for job in jobs:
        company = s.get(Company, job.company_id) if job.company_id else None
        text = job_embed_text(job, company.name if company else None)
        h = content_hash(text, embedder.model_name)
        row = s.get(JobEmbedding, (job.id, embedder.model_name))
        if row is None or row.content_hash != h:
            todo.append((job, text, h))
    if not todo:
        return 0
    vecs = embedder.embed([t for _, t, _ in todo])
    for (job, _, h), v in zip(todo, vecs):
        row = s.get(JobEmbedding, (job.id, embedder.model_name))
        if row is None:
            s.add(JobEmbedding(job_id=job.id, model=embedder.model_name, content_hash=h, vector=to_blob(v)))
        else:
            row.content_hash, row.vector = h, to_blob(v)
    s.flush()
    return len(todo)


def profile_resume(s: Session, profile: SearchProfile) -> Resume | None:
    if profile.resume_id:
        r = s.get(Resume, profile.resume_id)
        if r is not None:
            return r
    return s.scalars(select(Resume).where(Resume.is_default.is_(True), Resume.master.is_not(None))).first()


@dataclass
class MatchStats:
    jobs_considered: int = 0
    embedded: int = 0
    passed_filters: int = 0
    queued_for_llm: int = 0
    suspicious: int = 0
    cancelled: int = 0
    reasons: dict[str, int] = field(default_factory=dict)


def enqueue(s: Session, kind: str, payload: dict[str, Any], origin: str = "auto") -> LlmQueue | None:
    """Add a queue item unless an identical one is already queued/running."""
    key = json.dumps(payload, sort_keys=True)
    for it in s.scalars(select(LlmQueue).where(LlmQueue.kind == kind, LlmQueue.status.in_(("queued", "running")))):
        if json.dumps(it.payload, sort_keys=True) == key:
            if origin == "user" and it.origin != "user":
                it.origin = "user"
            return None
    item = LlmQueue(kind=kind, payload=payload, origin=origin, status="queued")
    s.add(item)
    s.flush()
    return item


def match_profile(sm: sessionmaker[Session], settings: Settings, embedder: Embedder, profile_id: int, *,
                  now: dt.datetime, job_ids: list[int] | None = None, queue_llm: bool = True) -> MatchStats:
    st = MatchStats()
    with session_scope(sm) as s:
        profile = s.get(SearchProfile, profile_id)
        if profile is None:
            return st
        resume = profile_resume(s, profile)
        sections = resume_sections(resume.master if resume else None)
        rvecs = embedder.embed(sections) if sections else np.zeros((0, embedder.dim), dtype=np.float32)
        q = select(Job).where(Job.is_active.is_(True))
        if job_ids is not None:
            q = q.where(Job.id.in_(job_ids))
        jobs = list(s.scalars(q))
        st.jobs_considered = len(jobs)
        st.embedded = ensure_job_embeddings(s, embedder, jobs)
        excluded = {norm_company(settings.current_employer)} | {
            c.normalized_name for c in s.scalars(select(Company).where(Company.excluded.is_(True)))}
        excluded.discard("")
        candidates: list[tuple[float, Match]] = []
        for job in jobs:
            company = s.get(Company, job.company_id) if job.company_id else None
            if is_suspicious(job.title, job.description_text, job.location_raw, company.name if company else None):
                if "suspicious_text" not in (job.flags or []):
                    job.flags = sorted(set(job.flags or []) | {"suspicious_text"})
                st.suspicious += 1
            fr = apply_filters(job, company, profile.filters or {}, profile.keywords or {},
                               excluded_names=excluded, now=now)
            for reason in fr.reasons:
                st.reasons[reason] = st.reasons.get(reason, 0) + 1
            emb = s.get(JobEmbedding, (job.id, embedder.model_name))
            score = float(np.max(rvecs @ from_blob(emb.vector))) if (emb is not None and len(rvecs)) else None
            m = s.get(Match, (job.id, profile.id))
            if m is None:
                # hidden/rejected jobs never resurface, not even under a new profile
                closed = s.scalars(select(Match.status).where(Match.job_id == job.id,
                                                              Match.status.in_(("hidden", "rejected")))).first()
                m = Match(job_id=job.id, profile_id=profile.id, status=closed or "new", created_at=now)
                s.add(m)
            m.embed_score = score
            m.passed_filters = fr.passed
            m.filter_notes = fr.reasons + fr.notes
            if fr.passed:
                st.passed_filters += 1
                if score is not None and m.status not in CLOSED_STATUSES:
                    candidates.append((score, m))
        s.flush()
        # drop queued scoring for jobs that no longer pass this profile's filters
        unwanted = {(m.job_id, m.profile_id) for m in s.scalars(select(Match).where(
            Match.profile_id == profile.id, Match.passed_filters.is_(False), Match.llm_score.is_(None)))}
        if unwanted:
            for it in s.scalars(select(LlmQueue).where(LlmQueue.kind == "score", LlmQueue.status == "queued")):
                if (it.payload.get("job_id"), it.payload.get("profile_id")) in unwanted:
                    it.status, it.last_error = "cancelled", "no_longer_matches_profile"
                    st.cancelled += 1
        if queue_llm and resume is not None:
            candidates.sort(key=lambda x: x[0], reverse=True)
            chosen = [m for i, (sc, m) in enumerate(candidates)
                      if i < settings.embed_top_k or sc >= settings.embed_threshold]
            for m in chosen:
                if m.llm_score is None and enqueue(s, "score", {"job_id": m.job_id, "profile_id": m.profile_id}):
                    st.queued_for_llm += 1
    return st


def rank_value(m: Match, settings: Settings) -> float:
    """Final rank = w_llm * llm_score + w_embed * embed_score (config).
    Unscored jobs estimate llm_score as 100 * embed_score so they sort among scored ones."""
    e = m.embed_score or 0.0
    llm = m.llm_score if m.llm_score is not None else 100.0 * e
    return settings.rank_llm_weight * llm + settings.rank_embed_weight * e
