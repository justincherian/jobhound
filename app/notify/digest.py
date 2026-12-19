"""Daily email digest (SPEC §9): new matches with score >= 70 since the last digest (title,
company, location, score, pitch, link), plus a separate "not yet scored" section. Sent after the
LLM window, only if there's something new. Always leaves an in-app notification."""

from __future__ import annotations

import datetime as dt
import html
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import get_setting, session_scope, set_setting
from app.models import Company, Job, Match
from app.notify.base import notify
from app.notify.smtp import SMTPNotifier

THRESHOLD = 70
MAX_UNSCORED = 20


def _since(s: Session, now: dt.datetime) -> dt.datetime:
    v = get_setting(s, "last_digest_at")
    return dt.datetime.fromisoformat(v) if v else now - dt.timedelta(days=1)


def collect(s: Session, since: dt.datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    scored, unscored, seen = [], [], set()
    for m in s.scalars(select(Match).where(Match.created_at >= since, Match.passed_filters.is_(True),
                                           Match.status.in_(("new", "seen", "saved")))):
        if m.job_id in seen:
            continue
        job = s.get(Job, m.job_id)
        if job is None or not job.is_active:
            continue
        c = s.get(Company, job.company_id) if job.company_id else None
        url = job.canonical_url or ""
        row = {"job_id": job.id, "title": job.title, "company": c.name if c else "", "location": job.location_raw or "",
               "url": url if url.lower().startswith(("http://", "https://")) else "", "score": m.llm_score, "pitch": (m.rationale or {}).get("one_line_pitch", ""),
               "embed": m.embed_score or 0}
        if m.llm_score is not None and m.llm_score >= THRESHOLD:
            scored.append(row)
            seen.add(job.id)
        elif m.llm_score is None:
            unscored.append(row)
            seen.add(job.id)
    scored.sort(key=lambda r: -r["score"])
    unscored.sort(key=lambda r: -r["embed"])
    return scored, unscored[:MAX_UNSCORED]


def render(scored, unscored) -> tuple[str, str]:
    lines, h = [], ["<h2>New matches (score ≥ 70)</h2><ul>"]
    if scored:
        lines.append("New matches (score >= 70)")
    for r in scored:
        lines.append(f"- {r['score']:.0f}  {r['title']} — {r['company']} ({r['location']})\n  {r['pitch']}\n  {r['url']}")
        h.append(f"<li><b>{r['score']:.0f}</b> <a href=\"{html.escape(r['url'])}\">{html.escape(r['title'])}</a> — "
                 f"{html.escape(r['company'])} ({html.escape(r['location'])})<br><i>{html.escape(r['pitch'])}</i></li>")
    h.append("</ul>")
    if unscored:
        lines.append("\nNot yet scored")
        h.append("<h3>Not yet scored</h3><ul>")
        for r in unscored:
            lines.append(f"- {r['title']} — {r['company']} ({r['location']})  {r['url']}")
            h.append(f"<li><a href=\"{html.escape(r['url'])}\">{html.escape(r['title'])}</a> — "
                     f"{html.escape(r['company'])} ({html.escape(r['location'])})</li>")
        h.append("</ul>")
    return "\n".join(lines), "".join(h)


def send_digest(settings: Settings, sm: sessionmaker[Session], *, now: dt.datetime, notifier=None) -> dict[str, Any]:
    notifier = notifier or SMTPNotifier(settings)
    with session_scope(sm) as s:
        since = _since(s, now)
        scored, unscored = collect(s, since)
        if not scored and not unscored:
            return {"status": "nothing_new"}
        notify(s, "digest", {"matches_ge_70": len(scored), "unscored": len(unscored)}, now=now)
        set_setting(s, "last_digest_at", now.isoformat())
    if not notifier.enabled:
        return {"status": "in_app_only", "matches_ge_70": len(scored), "unscored": len(unscored)}
    text, html_ = render(scored, unscored)
    try:
        notifier.send(f"JobHound: {len(scored)} new matches", text, html_)
    except Exception as e:  # never break the window over email
        return {"status": "email_failed", "error_class": type(e).__name__}
    return {"status": "sent", "matches_ge_70": len(scored), "unscored": len(unscored)}


def send_test_email(settings: Settings, notifier=None) -> dict[str, Any]:
    notifier = notifier or SMTPNotifier(settings)
    if not notifier.enabled:
        return {"status": "not_configured"}
    try:
        notifier.send("JobHound test email", "SMTP works.")
    except Exception as e:
        return {"status": "failed", "error_class": type(e).__name__}
    return {"status": "sent"}
