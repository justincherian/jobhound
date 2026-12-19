"""Tailor a resume for a job (SPEC §7): the LLM proposes a structured diff against the master;
code validates every change (anti-fabrication guardrail) and only valid changes can be accepted.

Flow: queue item `tailor` -> proposal stored as resume_version(status=draft, diff={changes...})
      -> user ticks changes -> accept() re-validates server-side, refuses blocked ones
      -> resume_version(status=accepted, job_id, json=tailored) ; master untouched
      -> "Apply to master" is a separate explicit action.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.db import session_scope
from app.llm import prompts
from app.llm.queue import ItemFailed, LlmContext, call_json, processor
from app.llm.schemas import TAILOR_JSON_SCHEMA, TailorProposal
from app.llm.score import job_posting_text
from app.models import Company, Job, Resume, ResumeVersion
from app.resume.guardrail import KNOWN_SKILLS, Guardrail
from app.resume.schema import bullet_index, normalize_master
from app.timeutil import utcnow


class AcceptRefused(ValueError):
    pass


# ------------------------------------------------------------------ validation
def _role(master: dict[str, Any], role_id: str) -> dict[str, Any] | None:
    for sec in ("work", "projects"):
        for x in master.get(sec) or []:
            if x.get("id") == role_id:
                return x
    return None


def _role_of_bullet(master: dict[str, Any], bid: str) -> dict[str, Any] | None:
    for sec in ("work", "projects"):
        for x in master.get(sec) or []:
            if any(b["id"] == bid for b in x.get("highlights") or []):
                return x
    return None


def validate_change(ch: dict[str, Any], master: dict[str, Any], guard: Guardrail) -> list[dict[str, str]]:
    """Issues for one change (empty = OK). Anything blocked can never be accepted."""
    t = ch.get("type")
    bullets = bullet_index(master)
    issues: list[dict[str, str]] = []
    if t == "rephrase_bullet":
        sid = ch.get("source_bullet_id") or ""
        if sid not in bullets:
            return [{"kind": "missing_source", "token": sid or "source_bullet_id"}]
        if not (ch.get("text") or "").strip():
            return [{"kind": "empty", "token": "text"}]
        issues += guard.check(ch["text"], source_ids=[sid], require_source=True).as_list()
    elif t == "drop_bullet":
        if (ch.get("source_bullet_id") or "") not in bullets:
            issues.append({"kind": "missing_source", "token": ch.get("source_bullet_id") or ""})
    elif t == "reorder_bullets":
        role = _role(master, ch.get("role_id") or "")
        if role is None:
            return [{"kind": "unknown_role", "token": ch.get("role_id") or ""}]
        have = [b["id"] for b in role.get("highlights") or []]
        order = list(ch.get("order") or [])
        if sorted(order) != sorted(have) or len(set(order)) != len(order):
            issues.append({"kind": "bad_order", "token": ",".join(order)})
    elif t == "reorder_skills":
        groups = {g["category"]: g["items"] for g in master.get("skills") or []}
        cat = ch.get("category") or ""
        if cat not in groups:
            return [{"kind": "unknown_category", "token": cat}]
        have = {i.lower() for i in groups[cat]}
        all_skills = {i.lower() for g in groups.values() for i in g}
        for it in ch.get("items") or []:
            if it.lower() not in have:
                issues.append({"kind": "known_skill" if it.lower() in KNOWN_SKILLS or it.lower() not in all_skills
                               else "wrong_category", "token": it})
        if len(set(i.lower() for i in ch.get("items") or [])) != len(ch.get("items") or []):
            issues.append({"kind": "duplicate", "token": cat})
    elif t == "summary_rewrite":
        if not (ch.get("text") or "").strip():
            return [{"kind": "empty", "token": "text"}]
        issues += guard.check(ch["text"]).as_list()
    else:
        issues.append({"kind": "unknown_type", "token": str(t)})
    return issues


def review_changes(proposal: list[dict[str, Any]], master: dict[str, Any], posting: str) -> list[dict[str, Any]]:
    guard = Guardrail(master, posting)
    out = []
    for ch in proposal:
        issues = validate_change(ch, master, guard)
        out.append({**ch, "issues": issues, "blocked": bool(issues), "original": _original(ch, master)})
    return out


def _original(ch: dict[str, Any], master: dict[str, Any]) -> str:
    if ch.get("type") in ("rephrase_bullet", "drop_bullet"):
        return bullet_index(master).get(ch.get("source_bullet_id") or "", "")
    if ch.get("type") == "summary_rewrite":
        return master.get("summary") or ""
    if ch.get("type") == "reorder_skills":
        for g in master.get("skills") or []:
            if g["category"] == ch.get("category"):
                return ", ".join(g["items"])
    if ch.get("type") == "reorder_bullets":
        role = _role(master, ch.get("role_id") or "")
        return ", ".join(b["id"] for b in (role or {}).get("highlights") or [])
    return ""


# ------------------------------------------------------------------ apply
def apply_changes(master: dict[str, Any], changes: list[dict[str, Any]]) -> dict[str, Any]:
    doc = copy.deepcopy(master)
    drops = {c["source_bullet_id"] for c in changes if c["type"] == "drop_bullet"}
    for c in changes:
        t = c["type"]
        if t == "rephrase_bullet":
            role = _role_of_bullet(doc, c["source_bullet_id"])
            for b in role["highlights"]:
                if b["id"] == c["source_bullet_id"]:
                    b["text"] = c["text"].strip()
        elif t == "reorder_bullets":
            role = _role(doc, c["role_id"])
            by_id = {b["id"]: b for b in role["highlights"]}
            role["highlights"] = [by_id[i] for i in c["order"]]
        elif t == "reorder_skills":
            for g in doc["skills"]:
                if g["category"] == c["category"]:
                    rest = [i for i in g["items"] if i.lower() not in {x.lower() for x in c["items"]}]
                    canon = {i.lower(): i for i in g["items"]}
                    g["items"] = [canon[i.lower()] for i in c["items"]] + rest
        elif t == "summary_rewrite":
            doc["summary"] = c["text"].strip()
    for sec in ("work", "projects"):
        for x in doc.get(sec) or []:
            x["highlights"] = [b for b in x["highlights"] if b["id"] not in drops]
    return normalize_master(doc)


# ------------------------------------------------------------------ keyword coverage (informational)
_TERM = re.compile(r"[A-Za-z][A-Za-z0-9+#./-]{1,30}")


def jd_keywords(posting: str, extra: list[str] | None = None, limit: int = 25) -> list[str]:
    low = posting.lower()
    found = [k for k in KNOWN_SKILLS if re.search(rf"(?<![\w]){re.escape(k)}(?![\w])", low)]
    caps = {m.group(0) for m in _TERM.finditer(posting) if (m.group(0).isupper() and len(m.group(0)) >= 2)
            or re.search(r"[0-9+#]", m.group(0))}
    caps = {c for c in caps if not c.replace(".", "").isdigit()}
    terms = list(dict.fromkeys([*(extra or []), *found, *sorted(caps, key=str.lower)]))
    return terms[:limit]


def keyword_coverage(doc: dict[str, Any], keywords: list[str]) -> dict[str, list[str]]:
    from app.resume.guardrail import master_text

    text = master_text(doc).lower()
    hit = [k for k in keywords if re.search(rf"(?<![\w]){re.escape(k.lower())}(?![\w])", text)]
    return {"found": hit, "missing": [k for k in keywords if k not in hit]}


# ------------------------------------------------------------------ LLM processor
def build_tailor_messages(master: dict[str, Any], posting: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": prompts.body("tailor_resume")},
        {"role": "user", "content": prompts.tag("master_resume", json.dumps(master, ensure_ascii=False, sort_keys=True))
         + "\n\n" + prompts.tag("job_posting", posting)},
    ]


def _posting(s: Session, job_id: int) -> str:
    job = s.get(Job, job_id)
    if job is None:
        raise ItemFailed("missing_job")
    company = s.get(Company, job.company_id) if job.company_id else None
    return job_posting_text(job, company)


@processor("tailor")
async def tailor_item(ctx: LlmContext, item) -> dict[str, Any]:
    rid, jid = item.payload["resume_id"], item.payload["job_id"]
    with session_scope(ctx.sm) as s:
        r = s.get(Resume, rid)
        if r is None or not r.master:
            raise ItemFailed("no_master")
        master = r.master
        posting = _posting(s, jid)
    prop: TailorProposal = await call_json(ctx, kind="tailor", prompt_name="tailor_resume",
                                           messages=build_tailor_messages(master, posting),
                                           schema=TAILOR_JSON_SCHEMA, model_cls=TailorProposal, temperature=0.3,
                                           max_tokens=max(ctx.settings.llm_max_tokens, 3000))
    reviewed = review_changes([c.model_dump() for c in prop.changes], master, posting)
    with session_scope(ctx.sm) as s:
        v = ResumeVersion(resume_id=rid, job_id=jid, json=master, status="draft", created_at=utcnow(),
                          diff={"changes": reviewed, "prompt_version": prompts.version("tailor_resume")})
        s.add(v)
        s.flush()
        vid = v.id
    return {"version_id": vid, "changes": len(reviewed), "blocked": sum(c["blocked"] for c in reviewed)}


# ------------------------------------------------------------------ accept / apply to master
def accept(sm: sessionmaker[Session], draft_version_id: int, selected: list[int]) -> int:
    """Create an accepted resume_version from the selected changes. Re-validates everything
    against the CURRENT master; refuses if any selected change is blocked."""
    with session_scope(sm) as s:
        d = s.get(ResumeVersion, draft_version_id)
        if d is None or d.status != "draft":
            raise AcceptRefused("not a draft")
        r = s.get(Resume, d.resume_id)
        master = r.master
        posting = _posting(s, d.job_id)
        changes = (d.diff or {}).get("changes") or []
        chosen = [changes[i] for i in selected if 0 <= i < len(changes)]
        clean = [{k: c.get(k) for k in ("type", "role_id", "source_bullet_id", "text", "order", "category", "items")}
                 for c in chosen]
        recheck = review_changes(clean, master, posting)
        bad = [i for i, c in zip(selected, recheck) if c["blocked"]]
        if bad:
            raise AcceptRefused(f"blocked changes can't be accepted: {bad}")
        doc = apply_changes(master, clean)
        v = ResumeVersion(resume_id=r.id, job_id=d.job_id, json=doc, status="accepted", created_at=utcnow(),
                          diff={"from_draft": d.id, "accepted": selected, "changes": clean,
                                "master_hash": master_hash(master)})
        s.add(v)
        s.flush()
        return v.id


def master_hash(master: dict[str, Any]) -> str:
    import hashlib

    return hashlib.sha256(json.dumps(master, sort_keys=True).encode()).hexdigest()


def apply_to_master(sm: sessionmaker[Session], version_id: int) -> None:
    from app.resume.service import update_master

    with session_scope(sm) as s:
        v = s.get(ResumeVersion, version_id)
        if v is None or v.status != "accepted":
            raise AcceptRefused("only accepted versions can be applied to the master")
        rid, doc = v.resume_id, v.json
        current = s.get(Resume, rid).master
        if (v.diff or {}).get("master_hash") != master_hash(current):
            raise AcceptRefused("the master changed after this version was accepted; tailor again")
    update_master(sm, rid, doc, note=f"apply tailored v{version_id}")
