"""Delete and reorder search profiles and resumes (Justin, 2026-12-20).

Deleting a profile removes the profile, its matches and its queued LLM work; the jobs themselves stay
(other searches may share them). Deleting a resume (a person) removes the resume, its versions, its
cover letters, its uploaded file and renders, its stored search suggestion and its linked profiles;
if it was the default, the next resume becomes the default.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import session_scope
from app.models import AppSetting, CoverLetter, LlmQueue, Match, Resume, ResumeVersion, SearchProfile


def ordered(s: Session, model) -> list[Any]:
    return list(s.scalars(select(model).order_by(model.position, model.id)))


def move(sm: sessionmaker[Session], model, item_id: int, direction: str) -> bool:
    """Move an item up or down by one place. Positions are renumbered 0..n-1 first."""
    with session_scope(sm) as s:
        items = ordered(s, model)
        if model is SearchProfile:
            items = [p for p in items if not p.temporary] + [p for p in items if p.temporary]
        idx = next((i for i, x in enumerate(items) if x.id == item_id), None)
        if idx is None:
            return False
        j = idx - 1 if direction == "up" else idx + 1
        if not 0 <= j < len(items):
            return False
        items[idx], items[j] = items[j], items[idx]
        for pos, x in enumerate(items):
            x.position = pos
        return True


def _cancel_queue(s: Session, pred) -> int:
    n = 0
    for it in s.scalars(select(LlmQueue).where(LlmQueue.status.in_(("queued", "running")))):
        if pred(it.payload or {}):
            it.status, it.last_error = "cancelled", "deleted_by_user"
            n += 1
    return n


def profile_impact(s: Session, pid: int) -> dict[str, int]:
    return {"matches": len(list(s.scalars(select(Match.job_id).where(Match.profile_id == pid))))}


def delete_profile(sm: sessionmaker[Session], pid: int) -> dict[str, int]:
    with session_scope(sm) as s:
        p = s.get(SearchProfile, pid)
        if p is None:
            return {"deleted": 0}
        out = profile_impact(s, pid)
        out["cancelled"] = _cancel_queue(s, lambda pl: pl.get("profile_id") == pid)
        s.execute(delete(Match).where(Match.profile_id == pid))
        s.delete(p)
        out["deleted"] = 1
        return out


def resume_impact(s: Session, rid: int) -> dict[str, Any]:
    versions = list(s.scalars(select(ResumeVersion.id).where(ResumeVersion.resume_id == rid)))
    letters = [c for c in s.scalars(select(CoverLetter))
               if (c.meta or {}).get("resume_id") == rid or (c.resume_version_id in versions)]
    profiles = [p.name for p in s.scalars(select(SearchProfile).where(SearchProfile.resume_id == rid))]
    return {"versions": len(versions), "letters": len(letters), "profiles": profiles}


def delete_resume(settings: Settings, sm: sessionmaker[Session], rid: int) -> dict[str, Any]:
    with session_scope(sm) as s:
        r = s.get(Resume, rid)
        if r is None:
            return {"deleted": 0}
        impact = resume_impact(s, rid)
        versions = set(s.scalars(select(ResumeVersion.id).where(ResumeVersion.resume_id == rid)))
        for c in list(s.scalars(select(CoverLetter))):
            if (c.meta or {}).get("resume_id") == rid or c.resume_version_id in versions:
                s.delete(c)
        pids = [p.id for p in s.scalars(select(SearchProfile).where(SearchProfile.resume_id == rid))]
        cancelled = _cancel_queue(s, lambda pl: pl.get("resume_id") == rid or pl.get("profile_id") in pids)
        for pid in pids:
            s.execute(delete(Match).where(Match.profile_id == pid))
            s.delete(s.get(SearchProfile, pid))
        s.execute(delete(ResumeVersion).where(ResumeVersion.resume_id == rid))
        sug = s.get(AppSetting, f"profile_suggestion:{rid}")
        if sug is not None:
            s.delete(sug)
        files = [r.original_file, r.template_file]
        was_default = r.is_default
        s.delete(r)
        s.flush()
        if was_default:
            nxt = s.scalars(select(Resume).where(Resume.master.is_not(None)).order_by(Resume.position, Resume.id)).first()
            if nxt is not None:
                nxt.is_default = True
    removed_files = 0
    renders = settings.data_dir / "renders"
    for f in set(x for x in files if x):
        try:
            Path(f).unlink(missing_ok=True)
            removed_files += 1
        except OSError:
            pass
    if renders.exists():
        for f in renders.glob(f"resume-{rid}.*"):
            f.unlink(missing_ok=True)
        for f in renders.glob(f"resume-{rid}-v*"):
            f.unlink(missing_ok=True)
    return {"deleted": 1, "versions": impact["versions"], "letters": impact["letters"],
            "profiles": len(impact["profiles"]), "cancelled": cancelled, "files": removed_files}
