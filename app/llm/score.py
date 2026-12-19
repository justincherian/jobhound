"""Score one (job, profile) pair with the LLM (SPEC §6). Text in, schema-validated JSON out, no tools."""

from __future__ import annotations

import json
from typing import Any

from app.db import session_scope
from app.llm import prompts
from app.llm.queue import ItemFailed, LlmContext, call_json, processor
from app.llm.schemas import SCORE_JSON_SCHEMA, ScoreResult
from app.models import Company, Job, LlmQueue, Match, SearchProfile
from app.pipeline.injection import is_suspicious
from app.pipeline.matching import profile_resume

MAX_JOB_CHARS = 12_000


def job_posting_text(job: Job, company: Company | None) -> str:
    head = [f"Title: {job.title}", f"Company: {company.name if company else 'unknown'}",
            f"Location: {job.location_raw or 'unknown'} ({job.remote_type})"]
    if job.salary_min or job.salary_max:
        head.append(f"Salary: {job.salary_min or '?'}-{job.salary_max or '?'} {job.currency or ''}".strip())
    return "\n".join(head) + "\n\n" + (job.description_text or "")[:MAX_JOB_CHARS]


def build_score_messages(master: dict[str, Any], posting: str) -> list[dict[str, str]]:
    # Stable prefix first (instructions, then resume), job text last: llama-server reuses the prefix cache.
    return [
        {"role": "system", "content": prompts.body("score_job")},
        {"role": "user", "content": prompts.tag("resume", json.dumps(master, ensure_ascii=False, sort_keys=True))
         + "\n\n" + prompts.tag("job_posting", posting)},
    ]


@processor("score")
async def score_item(ctx: LlmContext, item: LlmQueue) -> dict[str, Any]:
    p = item.payload
    with session_scope(ctx.sm) as s:
        job = s.get(Job, p["job_id"])
        profile = s.get(SearchProfile, p["profile_id"])
        if job is None or profile is None:
            raise ItemFailed("missing_job_or_profile")
        resume = profile_resume(s, profile)
        if resume is None or not resume.master:
            raise ItemFailed("no_resume")
        company = s.get(Company, job.company_id) if job.company_id else None
        posting = job_posting_text(job, company)
        master = resume.master
        suspicious = is_suspicious(job.title, job.description_text, job.location_raw,
                                   company.name if company else None)
    res: ScoreResult = await call_json(ctx, kind="score", prompt_name="score_job",
                                       messages=build_score_messages(master, posting),
                                       schema=SCORE_JSON_SCHEMA, model_cls=ScoreResult, temperature=0.2)
    rationale = res.model_dump()
    rationale["suspicious_text"] = suspicious
    rationale["prompt_version"] = prompts.version("score_job")
    with session_scope(ctx.sm) as s:
        m = s.get(Match, (p["job_id"], p["profile_id"]))
        if m is None:
            m = Match(job_id=p["job_id"], profile_id=p["profile_id"], status="new")
            s.add(m)
        m.llm_score = float(res.fit_score)
        m.rationale = rationale
        m.scored_at = ctx.clock.now()
        job = s.get(Job, p["job_id"])
        if suspicious and "suspicious_text" not in (job.flags or []):
            job.flags = sorted(set(job.flags or []) | {"suspicious_text"})
    return {"fit_score": res.fit_score, "recommend": res.recommend}
