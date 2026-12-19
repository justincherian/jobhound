"""Resume lifecycle: upload -> parse (LLM, queued) -> review -> Confirm -> master;
direct edits with version history and restore; renders (SPEC §7)."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import session_scope
from app.models import Resume, ResumeVersion, SearchProfile
from app.pipeline.matching import enqueue
from app.resume import extract, render
from app.resume.schema import normalize_master
from app.timeutil import utcnow


def uploads_dir(settings: Settings) -> Path:
    d = settings.data_dir / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def renders_dir(settings: Settings) -> Path:
    d = settings.data_dir / "renders"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_upload(settings: Settings, sm: sessionmaker[Session], filename: str, data: bytes) -> dict[str, Any]:
    """Store the file, extract text, create a pending resume and queue its parse (user action)."""
    if len(data) > extract.MAX_UPLOAD_BYTES:
        raise extract.UploadRejected("file is larger than 10 MB")
    if not data:
        raise extract.UploadRejected("empty file")
    kind = extract.sniff_type(filename, data[:8])
    path = uploads_dir(settings) / f"{uuid.uuid4().hex}.{kind}"
    path.write_bytes(data)
    try:
        text = extract.extract_text(path, kind)
    except Exception as e:
        path.unlink(missing_ok=True)
        raise extract.UploadRejected(f"could not read the file ({type(e).__name__})") from None
    label = Path(filename).stem[:200] or "Resume"
    with session_scope(sm) as s:
        r = Resume(label=label, master=None, original_file=str(path), file_kind=kind, source_text=text,
                   template_file=str(path) if kind == "docx" else None, status="parsing",
                   is_default=False, created_at=utcnow())
        s.add(r)
        s.flush()
        item = enqueue(s, "parse_resume", {"resume_id": r.id}, origin="user")
        return {"resume_id": r.id, "queue_item_id": item.id if item else None, "kind": kind,
                "scanned": kind == "pdf" and extract.is_scanned(text), "chars": len(text)}


def _snapshot(s: Session, r: Resume, note: str) -> None:
    if r.master:
        s.add(ResumeVersion(resume_id=r.id, job_id=None, json=r.master, diff={"note": note},
                            status="master_history", created_at=utcnow()))


def confirm(sm: sessionmaker[Session], resume_id: int, edited: dict[str, Any]) -> dict[str, Any]:
    """Only an explicit Confirm turns the reviewed parse into the master."""
    master = normalize_master(edited)
    with session_scope(sm) as s:
        r = s.get(Resume, resume_id)
        _snapshot(s, r, "before confirm")
        r.master = master
        r.draft = None
        r.draft_warnings = None
        r.status = "confirmed"
        if not s.scalars(select(Resume).where(Resume.is_default.is_(True), Resume.id != r.id)).first():
            r.is_default = True
        return {"resume_id": r.id, "roles": len(master["work"])}


def update_master(sm: sessionmaker[Session], resume_id: int, edited: dict[str, Any], note: str = "edit") -> None:
    master = normalize_master(edited)
    with session_scope(sm) as s:
        r = s.get(Resume, resume_id)
        _snapshot(s, r, note)
        r.master = master


def restore(sm: sessionmaker[Session], resume_id: int, version_id: int) -> None:
    with session_scope(sm) as s:
        v = s.get(ResumeVersion, version_id)
        if v is None or v.resume_id != resume_id:
            raise ValueError("version not found")
        doc = v.json
    update_master(sm, resume_id, doc, note=f"restore v{version_id}")


def set_enabled(sm: sessionmaker[Session], resume_id: int, enabled: bool) -> None:
    """Toggling a resume off disables its profiles' schedules (SPEC §9)."""
    with session_scope(sm) as s:
        r = s.get(Resume, resume_id)
        r.enabled = enabled
        if not enabled:
            for p in s.scalars(select(SearchProfile).where(SearchProfile.resume_id == resume_id)):
                p.enabled = False


def render_files(settings: Settings, sm: sessionmaker[Session], resume_id: int, version_id: int | None,
                 fmt: str) -> tuple[Path, str]:
    """fmt: md|docx|pdf. Returns (path, how)."""
    with session_scope(sm) as s:
        r = s.get(Resume, resume_id)
        if r is None:
            raise ValueError("resume not found")
        doc = r.master
        if version_id is not None:
            v = s.get(ResumeVersion, version_id)
            if v is None or v.resume_id != resume_id:
                raise ValueError("version not found")
            doc = v.json
        if not doc:
            raise ValueError("resume has no confirmed content")
        template = Path(r.template_file) if r.template_file else None
        master = r.master
    stem = f"resume-{resume_id}" + (f"-v{version_id}" if version_id else "")
    out = renders_dir(settings) / stem
    if fmt == "md":
        p = out.with_suffix(".md")
        p.write_text(render.to_markdown(doc))
        return p, "markdown"
    docx_path, how = render.to_docx(doc, out.with_suffix(".docx"), template=template, master_for_mapping=master)
    if fmt == "docx":
        return docx_path, how
    if fmt == "pdf":
        return render.docx_to_pdf(docx_path, settings.data_dir / "home"), how
    raise ValueError("unknown format")
