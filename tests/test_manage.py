"""Delete and reorder profiles and resumes (2026-12-20)."""

from __future__ import annotations

from sqlalchemy import select

from app.db import session_scope, set_setting
from app.manage import delete_profile, delete_resume, move
from app.models import (AppSetting, CoverLetter, Job, LlmQueue, Match, Resume, ResumeVersion, SearchProfile)
from app.resume.schema import normalize_master
from tests.docgen import parsed_from_fake

M = normalize_master(parsed_from_fake())


def _people(sm, n=3):
    with session_scope(sm) as s:
        rs = [Resume(label=f"P{i}", master=M, is_default=(i == 0)) for i in range(n)]
        s.add_all(rs)
        s.flush()
        return [r.id for r in rs]


def test_move_resumes_and_picker_order(sm):
    from app.resume.suggest import people

    a, b, c = _people(sm)
    assert move(sm, Resume, c, "up") and move(sm, Resume, c, "up")
    assert not move(sm, Resume, c, "up")  # already first
    with session_scope(sm) as s:
        assert [r.label for r in people(s)] == ["P2", "P0", "P1"]
    move(sm, Resume, a, "down")
    with session_scope(sm) as s:
        assert [r.label for r in people(s)] == ["P2", "P1", "P0"]


def test_move_profiles_keeps_temporary_last(sm):
    with session_scope(sm) as s:
        ps = [SearchProfile(name=n, keywords={}, filters={}, temporary=(n == "tmp")) for n in ("a", "tmp", "b")]
        s.add_all(ps)
        s.flush()
        ids = {p.name: p.id for p in ps}
    move(sm, SearchProfile, ids["b"], "up")
    with session_scope(sm) as s:
        order = [p.name for p in s.scalars(select(SearchProfile).order_by(SearchProfile.temporary, SearchProfile.position,
                                                                           SearchProfile.id))]
    assert order == ["b", "a", "tmp"]


def test_delete_profile_keeps_jobs(sm):
    with session_scope(sm) as s:
        p = SearchProfile(name="x", keywords={}, filters={})
        j = Job(fingerprint="f", title="t")
        s.add_all([p, j])
        s.flush()
        s.add(Match(job_id=j.id, profile_id=p.id))
        s.add(LlmQueue(kind="score", payload={"job_id": j.id, "profile_id": p.id}, status="queued"))
        pid = p.id
    out = delete_profile(sm, pid)
    assert out == {"matches": 1, "cancelled": 1, "deleted": 1}
    with session_scope(sm) as s:
        assert s.get(SearchProfile, pid) is None and not s.scalars(select(Match)).all()
        assert len(s.scalars(select(Job)).all()) == 1
        assert s.scalars(select(LlmQueue)).one().status == "cancelled"


def test_delete_resume_cascades_and_moves_default(migrated, sm, tmp_path):
    a, b = _people(sm, 2)
    upload = tmp_path / "u.pdf"
    upload.write_bytes(b"%PDF")
    with session_scope(sm) as s:
        s.get(Resume, a).original_file = str(upload)
        p = SearchProfile(name="P0 search", resume_id=a, keywords={}, filters={})
        j = Job(fingerprint="f", title="t")
        s.add_all([p, j])
        s.flush()
        v = ResumeVersion(resume_id=a, job_id=j.id, json=M, status="accepted")
        s.add(v)
        s.flush()
        s.add(CoverLetter(job_id=j.id, resume_version_id=v.id, text="x", meta={"resume_id": a}))
        s.add(CoverLetter(job_id=j.id, text="y", meta={"resume_id": b}))
        s.add(Match(job_id=j.id, profile_id=p.id))
        s.add(LlmQueue(kind="tailor", payload={"resume_id": a, "job_id": j.id}, status="queued"))
        set_setting(s, f"profile_suggestion:{a}", {"titles": ["x"]})
    out = delete_resume(migrated, sm, a)
    assert out == {"deleted": 1, "versions": 1, "letters": 1, "profiles": 1, "cancelled": 1, "files": 1}
    assert not upload.exists()
    with session_scope(sm) as s:
        assert s.get(Resume, a) is None and s.get(Resume, b).is_default is True
        assert not s.scalars(select(SearchProfile)).all() and not s.scalars(select(ResumeVersion)).all()
        assert [c.text for c in s.scalars(select(CoverLetter))] == ["y"]  # the other person's letter stays
        assert s.get(AppSetting, f"profile_suggestion:{a}") is None
        assert len(s.scalars(select(Job)).all()) == 1


def test_ui_delete_and_move(sm, migrated, clock):
    from fastapi.testclient import TestClient

    from app.embed.fake import FakeEmbedder
    from app.main import create_app
    from app.web.runtime import Runtime

    a, b = _people(sm, 2)
    with session_scope(sm) as s:
        p = SearchProfile(name="Sam search", resume_id=b, keywords={}, filters={})
        s.add(p)
        s.flush()
        pid = p.id
    rt = Runtime(settings=migrated, sm=sm, clock=clock, embedder_factory=FakeEmbedder)
    with TestClient(create_app(migrated, runtime=rt)) as c:
        page = c.get("/profiles").text
        assert "Move up" in page and "Delete the search" in page and "P1 ·" in page  # owner shown
        assert "Delete P0? This also deletes 0 search(es)" in c.get("/resumes").text
        r = c.post(f"/resumes/{b}/move", data={"dir": "up"}, follow_redirects=False)
        assert r.status_code == 303
        r = c.post(f"/profiles/{pid}/delete", follow_redirects=False)
        assert "Deleted+Sam+search" in r.headers["location"] or "Deleted%20Sam%20search" in r.headers["location"]
        r = c.post(f"/resumes/{a}/delete", follow_redirects=False)
        assert "Deleted" in r.headers["location"]
    with session_scope(sm) as s:
        assert [x.label for x in s.scalars(select(Resume))] == ["P1"] and s.get(Resume, b).is_default
