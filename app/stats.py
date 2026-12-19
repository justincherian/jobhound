"""`jobhound stats --since <date> --summary-json` (SPEC §16 field list, single build).
Counts and timings only: never posting text."""

from __future__ import annotations

import ast
import datetime as dt
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.db import session_scope
from app.models import FetchLog, Job, LlmCall, LlmQueue, Match, Notification, RunLog, WakeEvent

FIELDS = (
    "runs", "jobs_fetched", "jobs_new", "jobs_merged_as_duplicates", "jobs_active",
    "requests_by_domain", "cache_hit_rate", "blocks_by_domain", "breaker_trips",
    "scrape_seconds_p50", "scrape_seconds_p95",
    "llm_calls", "llm_parse_failures", "llm_latency_s_p50", "llm_latency_s_p95", "llm_tokens_in", "llm_tokens_out",
    "auto_wakes", "queued_llm_items", "suspicious_text_flags",
    "matches_scored", "matches_score_ge_70", "test_count",
)


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 3)


def test_count(root: Path | None = None) -> int:
    root = root or Path(__file__).resolve().parent.parent / "tests"
    n = 0
    for py in root.glob("test_*.py"):
        try:
            tree = ast.parse(py.read_text())
        except (OSError, SyntaxError):
            continue
        n += sum(1 for node in ast.walk(tree)
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"))
    return n


def stats(sm: sessionmaker[Session], since: dt.datetime) -> dict[str, Any]:
    with session_scope(sm) as s:
        runs = list(s.scalars(select(RunLog).where(RunLog.started_at >= since, RunLog.kind == "source")))
        logs = s.execute(select(FetchLog.domain, FetchLog.from_cache, FetchLog.blocked, FetchLog.status_code)
                         .where(FetchLog.ts >= since)).all()
        calls = list(s.scalars(select(LlmCall).where(LlmCall.ts >= since)))
        out: dict[str, Any] = {
            "runs": len(runs),
            "jobs_fetched": sum(r.jobs_fetched for r in runs),
            "jobs_new": sum(r.jobs_new for r in runs),
            "jobs_merged_as_duplicates": sum(r.jobs_merged for r in runs),
            "jobs_active": s.scalar(select(func.count(Job.id)).where(Job.is_active.is_(True))) or 0,
        }
        req: dict[str, int] = {}
        blocks: dict[str, int] = {}
        hits = total = 0
        for dom, cached, blocked, code in logs:
            if code < 0:
                continue
            total += 1
            if cached:
                hits += 1
            else:
                req[dom] = req.get(dom, 0) + 1
            if blocked:
                blocks[dom] = blocks.get(dom, 0) + 1
        out["requests_by_domain"] = dict(sorted(req.items()))
        out["cache_hit_rate"] = round(hits / total, 3) if total else None
        out["blocks_by_domain"] = dict(sorted(blocks.items()))
        out["breaker_trips"] = s.scalar(select(func.count(Notification.id)).where(
            Notification.created_at >= since, Notification.kind.in_(("domain_paused", "source_disabled")))) or 0
        secs = [(r.finished_at - r.started_at).total_seconds() for r in runs if r.finished_at]
        out["scrape_seconds_p50"] = _pct(secs, 0.5)
        out["scrape_seconds_p95"] = _pct(secs, 0.95)
        lat = [c.latency_s for c in calls if c.parse_ok]
        out.update({
            "llm_calls": len(calls),
            "llm_parse_failures": sum(1 for c in calls if not c.parse_ok),
            "llm_latency_s_p50": _pct(lat, 0.5),
            "llm_latency_s_p95": _pct(lat, 0.95),
            "llm_tokens_in": sum(c.tokens_in for c in calls),
            "llm_tokens_out": sum(c.tokens_out for c in calls),
            "auto_wakes": s.scalar(select(func.count(WakeEvent.id)).where(WakeEvent.ts >= since,
                                                                           WakeEvent.origin == "auto")) or 0,
            "queued_llm_items": s.scalar(select(func.count(LlmQueue.id)).where(LlmQueue.status == "queued")) or 0,
            "suspicious_text_flags": sum(1 for j in s.scalars(select(Job).where(Job.first_seen_at >= since))
                                         if "suspicious_text" in (j.flags or [])),
            "matches_scored": s.scalar(select(func.count()).select_from(Match).where(Match.scored_at >= since)) or 0,
            "matches_score_ge_70": s.scalar(select(func.count()).select_from(Match).where(
                Match.scored_at >= since, Match.llm_score >= 70)) or 0,
            "test_count": test_count(),
        })
    assert tuple(out) == FIELDS
    return out
