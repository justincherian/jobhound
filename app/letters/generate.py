"""Cover letters (SPEC §8).

Generated text is checked in code:
- banned phrases (config): regenerate once; still present -> flagged and export blocked
- 250-350 words, 3-4 paragraphs: regenerate once if outside
- anti-fabrication (same rule as §7): numbers must come from the resume (or the posting/notes),
  proper nouns/tools must be in resume + posting + notes, and a tool/skill the resume doesn't
  list is blocked even if the posting asks for it; evidence ids must exist
At most ONE regenerate (2 calls) per letter. Every version is stored (cover_letter rows).
Text the user edits and saves is the user's own: issues still show, but export is allowed.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import session_scope
from app.llm import prompts
from app.llm.queue import ItemFailed, LlmContext, call_json, processor
from app.llm.schemas import LETTER_JSON_SCHEMA, CoverLetterOut
from app.llm.score import job_posting_text
from app.models import Company, CoverLetter, Job, Resume, ResumeVersion
from app.resume.guardrail import KNOWN_SKILLS, Guardrail, master_text
from app.resume.schema import bullet_index
from app.timeutil import utcnow

TONES = ("direct", "warm", "formal")


def letter_text(out: CoverLetterOut) -> str:
    parts = [out.greeting.strip()] + [p.text.strip() for p in out.paragraphs] + [out.closing.strip()]
    return "\n\n".join(p for p in parts if p)


def body_words(out: CoverLetterOut) -> int:
    return sum(len(p.text.split()) for p in out.paragraphs)


def banned_hits(text: str, banned: list[str]) -> list[str]:
    low = text.lower()
    return [b for b in banned if re.search(rf"(?<!\w){re.escape(b.lower())}(?!\w)", low)]


def check_letter(text: str, *, resume_doc: dict[str, Any], posting: str, notes: str, settings: Settings,
                 evidence_ids: list[str] | None = None, paragraphs: int | None = None) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for b in banned_hits(text, settings.banned_phrases):
        issues.append({"kind": "banned_phrase", "token": b})
    # anti-fabrication: the allowed vocabulary is resume + posting + the user's notes ...
    combined = {"_resume": resume_doc, "_posting": posting, "_notes": notes}
    guard = Guardrail(combined)
    for i in guard.check(text).as_list():
        issues.append(i)
    # ... but a tool/skill is only allowed if the RESUME (or the user's notes) has it
    rtext = (master_text(resume_doc) + "\n" + notes).lower()
    for tok in set(re.findall(r"[a-z][a-z0-9+#.\-]*[a-z0-9+#]", text.lower())):
        if tok in KNOWN_SKILLS and not re.search(rf"(?<![\w]){re.escape(tok)}(?![\w])", rtext):
            issues.append({"kind": "skill_not_in_resume", "token": tok})
    # numbers: from the resume or notes only (a posting's "5+ years" is not the candidate's)
    rnums = Guardrail({"_resume": resume_doc, "_notes": notes}).master_numbers
    from app.resume.guardrail import numbers_in

    for n in numbers_in(text):
        if n not in rnums and re.sub(r"[^0-9.]", "", n) not in rnums:
            issues.append({"kind": "number", "token": n})
    known = bullet_index(resume_doc)
    for bid in evidence_ids or []:
        if bid not in known:
            issues.append({"kind": "missing_source", "token": bid})
    if paragraphs is not None and not (3 <= paragraphs <= 4):
        issues.append({"kind": "paragraphs", "token": str(paragraphs)})
    seen, out = set(), []
    for i in issues:
        key = (i["kind"], i["token"].lower())
        if key not in seen:
            seen.add(key)
            out.append(i)
    return out


def build_letter_messages(resume_doc: dict[str, Any], posting: str, notes: str, tone: str,
                          feedback: str | None = None) -> list[dict[str, str]]:
    user = (prompts.tag("resume", json.dumps(resume_doc, ensure_ascii=False, sort_keys=True)) + "\n\n"
            + prompts.tag("job_posting", posting) + "\n\n" + prompts.tag("user_notes", notes or "(none)")
            + f"\n\nTone: {tone}")
    if feedback:
        user += f"\n\nYour previous draft was rejected by automatic checks: {feedback}. Write it again and fix that."
    return [{"role": "system", "content": prompts.body("cover_letter")}, {"role": "user", "content": user}]


def _inputs(s: Session, payload: dict[str, Any]) -> tuple[dict[str, Any], str, int | None]:
    job = s.get(Job, payload["job_id"])
    if job is None:
        raise ItemFailed("missing_job")
    company = s.get(Company, job.company_id) if job.company_id else None
    vid = payload.get("resume_version_id")
    if vid:
        v = s.get(ResumeVersion, vid)
        if v is None or v.status not in ("accepted", "master_history"):
            raise ItemFailed("bad_resume_version")
        doc = v.json
    else:
        r = s.get(Resume, payload["resume_id"])
        if r is None or not r.master:
            raise ItemFailed("no_master")
        doc = r.master
    return doc, job_posting_text(job, company), vid


@processor("cover_letter")
async def cover_letter_item(ctx: LlmContext, item) -> dict[str, Any]:
    p = item.payload
    tone = p.get("tone") if p.get("tone") in TONES else "direct"
    notes = (p.get("notes") or "")[:2000]
    with session_scope(ctx.sm) as s:
        doc, posting, vid = _inputs(s, p)
    feedback = None
    out: CoverLetterOut | None = None
    issues: list[dict[str, str]] = []
    for attempt in range(2):  # at most one regenerate
        out = await call_json(ctx, kind="cover_letter", prompt_name="cover_letter",
                              messages=build_letter_messages(doc, posting, notes, tone, feedback),
                              schema=LETTER_JSON_SCHEMA, model_cls=CoverLetterOut, temperature=0.5,
                              max_tokens=max(ctx.settings.llm_max_tokens, 1500))
        text = letter_text(out)
        ev = [e for para in out.paragraphs for e in para.evidence_bullet_ids]
        issues = check_letter(text, resume_doc=doc, posting=posting, notes=notes, settings=ctx.settings,
                              evidence_ids=ev, paragraphs=len(out.paragraphs))
        wc = body_words(out)
        if not (ctx.settings.letter_min_words <= wc <= ctx.settings.letter_max_words):
            issues.append({"kind": "length", "token": f"{wc} words"})
        if not issues:
            break
        feedback = "; ".join(f"{i['kind']}: {i['token']}" for i in issues[:8])
    with session_scope(ctx.sm) as s:
        cl = CoverLetter(job_id=p["job_id"], resume_version_id=vid, text=letter_text(out), created_at=utcnow(),
                         meta={"tone": tone, "notes": notes, "issues": issues, "blocked": bool(issues),
                               "author": "llm", "resume_id": p.get("resume_id"),
                               "requirements": [r.model_dump() for r in out.requirements_addressed],
                               "prompt_version": prompts.version("cover_letter")})
        s.add(cl)
        s.flush()
        return {"cover_letter_id": cl.id, "issues": len(issues)}


def save_user_edit(settings: Settings, sm: sessionmaker[Session], letter_id: int, text: str) -> int:
    """A new version authored by the user. Checks still run and are shown; export is allowed."""
    with session_scope(sm) as s:
        old = s.get(CoverLetter, letter_id)
        meta = dict(old.meta or {})
        job_id, vid = old.job_id, old.resume_version_id
        payload = {"job_id": job_id, "resume_version_id": vid, "resume_id": meta.get("resume_id")}
        doc, posting, _ = _inputs(s, payload)
        issues = check_letter(text, resume_doc=doc, posting=posting, notes=meta.get("notes", ""), settings=settings)
        meta.update({"issues": issues, "blocked": False, "author": "user", "edited_from": letter_id})
        cl = CoverLetter(job_id=job_id, resume_version_id=vid, text=text.strip(), created_at=utcnow(), meta=meta)
        s.add(cl)
        s.flush()
        return cl.id


def render_letter(settings: Settings, sm: sessionmaker[Session], letter_id: int, fmt: str) -> Path:
    from app.resume.render import docx_to_pdf

    with session_scope(sm) as s:
        cl = s.get(CoverLetter, letter_id)
        if cl is None:
            raise ValueError("letter not found")
        if (cl.meta or {}).get("blocked"):
            raise ValueError("this draft failed the automatic checks; edit and save it first")
        text = cl.text
    d = settings.data_dir / "renders"
    d.mkdir(parents=True, exist_ok=True)
    stem = d / f"cover-letter-{letter_id}"
    if fmt == "md":
        p = stem.with_suffix(".md")
        p.write_text(text + "\n")
        return p
    import docx
    from docx.shared import Pt

    doc = docx.Document()
    doc.styles["Normal"].font.name = "Calibri"
    doc.styles["Normal"].font.size = Pt(11)
    for para in text.split("\n\n"):
        doc.add_paragraph(para.strip())
    p = stem.with_suffix(".docx")
    doc.save(str(p))
    if fmt == "docx":
        return p
    if fmt == "pdf":
        return docx_to_pdf(p, settings.data_dir / "home")
    raise ValueError("unknown format")
