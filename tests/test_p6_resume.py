"""P6: upload, parse (text + scanned image path), review/confirm, master JSON, renders.
Fake resume only (tests/docgen.py); fake gateway only."""

from __future__ import annotations

import json
import shutil

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from app.db import session_scope
from app.embed.fake import FakeEmbedder
from app.llm.gateway import Gateway
from app.models import LlmQueue, Resume, ResumeVersion, SearchProfile
from app.resume import extract, render, service
from app.resume.form import form_to_master
from app.resume.parse import parse_warnings
from app.resume.schema import bullet_index, normalize_master
from app.web.runtime import Runtime
from tests.docgen import make_docx_template, make_pdf, make_scanned_pdf, parsed_from_fake
from tests.fakes import FakeGateway, default_score


def _responder(body):
    name = (body.get("response_format") or {}).get("json_schema", {}).get("name")
    if name == "parse_resume":
        return json.dumps(parsed_from_fake())
    return default_score(body)


@pytest.fixture
def fake_gw(clock, mock):
    g = FakeGateway(clock).install(mock)
    g.responder = _responder
    return g


@pytest.fixture
def client(migrated, sm, clock, fake_gw):
    from app.main import create_app

    s = migrated.model_copy(update={"llm_api_key": SecretStr("k")})
    rt = Runtime(settings=s, sm=sm, clock=clock, embedder_factory=FakeEmbedder,
                 gateway_factory=lambda: Gateway(s, clock=clock))
    with TestClient(create_app(s, runtime=rt)) as c:
        yield c


def master_to_form(m: dict) -> dict:
    f = {f"basics.{k}": m["basics"].get(k, "") for k in ("name", "email", "phone", "location")}
    f["basics.links"] = "\n".join(l["url"] for l in m["basics"].get("links", []))
    f["summary"] = m.get("summary", "")
    for sec, fields in (("work", ("company", "title", "start", "end", "location")),
                        ("projects", ("name", "description")),
                        ("education", ("institution", "degree", "area", "start", "end")),
                        ("certifications", ("name", "issuer", "date"))):
        for i, x in enumerate(m.get(sec) or []):
            for k in fields:
                f[f"{sec}.{i}.{k}"] = x.get(k) or ""
            if sec in ("work", "projects"):
                f[f"{sec}.{i}.highlights"] = "\n".join(h["text"] for h in x["highlights"])
    for i, g in enumerate(m.get("skills") or []):
        f[f"skills.{i}.category"] = g["category"]
        f[f"skills.{i}.items"] = ", ".join(g["items"])
    return f


# ------------------------------------------------------------------ schema / form
def test_normalize_assigns_stable_bullet_ids():
    m = normalize_master(parsed_from_fake())
    assert [w["id"] for w in m["work"]] == ["w1", "w2"]
    assert list(bullet_index(m)) == ["w1b1", "w1b2", "w2b1"]
    m2 = normalize_master(m)  # idempotent
    assert m2 == m


def test_form_round_trip_is_lossless():
    m = normalize_master(parsed_from_fake())
    assert form_to_master(master_to_form(m), m) == m


def test_form_keeps_ids_and_adds_new_bullets():
    m = normalize_master(parsed_from_fake())
    f = master_to_form(m)
    f["work.0.highlights"] += "\nMentored two engineers."
    m2 = form_to_master(f, m)
    assert [b["id"] for b in m2["work"][0]["highlights"]] == ["w1b1", "w1b2", "w1b3"]


def test_blank_rows_dropped():
    m = normalize_master(parsed_from_fake())
    f = master_to_form(m)
    f.update({"work.2.company": "", "work.2.title": "", "work.2.highlights": ""})
    assert len(form_to_master(f, m)["work"]) == 2


# ------------------------------------------------------------------ extraction
def test_extract_pdf_and_docx(tmp_path):
    p = tmp_path / "r.pdf"
    p.write_bytes(make_pdf())
    t = extract.extract_text(p, "pdf")
    assert "Kalman filters" in t and not extract.is_scanned(t)
    d = make_docx_template(tmp_path / "r.docx")
    assert "ESC/ABS" in extract.extract_text(d, "docx")


def test_scanned_pdf_detected(tmp_path):
    p = tmp_path / "s.pdf"
    p.write_bytes(make_scanned_pdf())
    assert extract.is_scanned(extract.extract_text(p, "pdf"))


@pytest.mark.parametrize("name,data", [("x.pdf", b"PK\x03\x04zip"), ("x.docx", b"%PDF-1.4"), ("x.exe", b"MZ")])
def test_sniff_rejects(name, data):
    with pytest.raises(extract.UploadRejected):
        extract.sniff_type(name, data)


def test_upload_too_large(migrated, sm):
    with pytest.raises(extract.UploadRejected):
        service.save_upload(migrated, sm, "big.pdf", b"%PDF" + b"0" * (10 * 1024 * 1024 + 1))


# ------------------------------------------------------------------ upload -> parse -> review -> confirm
def _upload(client, name, data):
    """Upload, then wait for the background parse task (if one started)."""
    from tests.conftest import wait_task

    r = client.post("/resumes/upload", files={"file": (name, data)}, follow_redirects=False)
    if "task=" in r.headers.get("location", ""):
        r.task = wait_task(client, r.headers["location"])
    return r


def test_pdf_upload_parse_review_confirm_round_trip(client, sm, fake_gw):
    r = _upload(client, "alex.pdf", make_pdf())
    assert r.status_code == 303 and r.headers["location"].startswith("/resumes/1/review")
    with session_scope(sm) as s:
        res = s.get(Resume, 1)
        assert res.master is None and res.draft is not None  # not master until Confirm
        assert res.status == "pending_review"
    page = client.get("/resumes/1/review")
    assert page.status_code == 200 and "Original text" in page.text and "Kalman" in page.text
    body = fake_gw.payloads[-1]
    assert body["temperature"] == 0.0 and "<resume_text>" in body["messages"][1]["content"]
    with session_scope(sm) as s:
        draft = s.get(Resume, 1).draft
    r = client.post("/resumes/1/confirm", data=master_to_form(draft), follow_redirects=False)
    assert r.status_code == 303
    with session_scope(sm) as s:
        res = s.get(Resume, 1)
        assert res.status == "confirmed" and res.is_default and res.draft is None
        assert res.master["work"][0]["highlights"][1]["text"] == "Led calibration tooling for 40 test vehicles."
    md = client.get("/resumes/1/download.md")
    assert md.status_code == 200 and "- Led calibration tooling for 40 test vehicles." in md.text
    dx = client.get("/resumes/1/download.docx")
    assert dx.status_code == 200 and dx.headers["x-render"] == "builtin"  # PDF upload: built-in template


def test_docx_upload_renders_with_users_template_styles(client, sm, tmp_path):
    import io

    import docx

    data = make_docx_template(tmp_path / "alex.docx").read_bytes()
    _upload(client, "alex.docx", data)
    with session_scope(sm) as s:
        draft = s.get(Resume, 1).draft
    client.post("/resumes/1/confirm", data=master_to_form(draft))
    r = client.get("/resumes/1/download.docx")
    assert r.headers["x-render"] == "template"
    out = docx.Document(io.BytesIO(r.content))
    by_text = {p.text: p for p in out.paragraphs}
    bullet = by_text["Led calibration tooling for 40 test vehicles."]
    assert bullet.style.name == "ResumeBullet"
    assert bullet.runs[0].font.name == "Garamond"
    assert by_text["Alex Example"].style.name == "ResumeName"
    assert by_text["Experience"].style.name == "ResumeHeading"
    assert out.styles["ResumeHeading"].font.name == "Georgia"
    assert out.sections[0].left_margin == docx.Document(str(tmp_path / "alex.docx")).sections[0].left_margin


def test_scanned_pdf_goes_to_image_path(client, sm, fake_gw, monkeypatch):
    png = b"\x89PNG\r\n\x1a\nfakepng"
    monkeypatch.setattr(extract, "pdf_pages_to_png", lambda path, **kw: [png, png])
    _upload(client, "scan.pdf", make_scanned_pdf())
    content = fake_gw.payloads[-1]["messages"][1]["content"]
    assert isinstance(content, list)
    imgs = [c for c in content if c["type"] == "image_url"]
    assert len(imgs) == 2 and imgs[0]["image_url"]["url"].startswith("data:image/png;base64,")
    with session_scope(sm) as s:
        assert s.get(Resume, 1).draft is not None


def test_parse_queued_when_gaming(client, sm, fake_gw):
    fake_gw.mode = "game"
    r = _upload(client, "alex.pdf", make_pdf())
    assert r.task["ok"] is False and r.task["stage"] == "waiting" and "LLM unavailable" in r.task["message"]
    with session_scope(sm) as s:
        assert s.get(Resume, 1).draft is None
        assert s.scalars(select(LlmQueue)).one().status == "queued"
    assert fake_gw.chat_calls == 0
    assert "Parse now" in client.get("/resumes/1/review").text


def test_upload_rejects_wrong_type(client):
    r = _upload(client, "notes.txt", b"hello")
    assert "Upload+rejected" in r.headers["location"] or "Upload%20rejected" in r.headers["location"]


def test_parse_warnings_flag_invented_numbers():
    m = normalize_master(parsed_from_fake())
    m["work"][0]["highlights"][1]["text"] = "Led calibration tooling for 400 test vehicles."
    w = parse_warnings(m, "\n".join(__import__("tests.docgen", fromlist=["x"]).FAKE_LINES))
    assert w == [{"bullet_id": "w1b2", "kind": "number_not_in_source", "token": "400"}]


# ------------------------------------------------------------------ master editor / versions
def test_edit_creates_history_and_restore(client, sm):
    _upload(client, "alex.pdf", make_pdf())
    with session_scope(sm) as s:
        draft = s.get(Resume, 1).draft
    client.post("/resumes/1/confirm", data=master_to_form(draft))
    f = master_to_form(draft)
    f["summary"] = "Edited summary."
    client.post("/resumes/1/save", data=f)
    with session_scope(sm) as s:
        assert s.get(Resume, 1).master["summary"] == "Edited summary."
        v = s.scalars(select(ResumeVersion).where(ResumeVersion.status == "master_history")
                      .order_by(ResumeVersion.id.desc())).first()
        vid = v.id
    client.post(f"/resumes/1/restore/{vid}")
    with session_scope(sm) as s:
        assert s.get(Resume, 1).master["summary"].startswith("Perception and sensor fusion")
    assert client.get("/resumes/1").status_code == 200


def test_toggle_resume_off_disables_profiles(migrated, sm):
    with session_scope(sm) as s:
        r = Resume(label="x", master=normalize_master(parsed_from_fake()))
        s.add(r)
        s.flush()
        s.add(SearchProfile(name="p", resume_id=r.id, keywords={}, filters={}, enabled=True))
        rid = r.id
    service.set_enabled(sm, rid, False)
    with session_scope(sm) as s:
        assert s.scalars(select(SearchProfile)).one().enabled is False


def test_template_mapping_failure_falls_back(tmp_path):
    import docx

    d = docx.Document()
    d.add_paragraph("Completely unrelated document")
    d.save(str(tmp_path / "t.docx"))
    m = normalize_master(parsed_from_fake())
    _, how = render.to_docx(m, tmp_path / "out.docx", template=tmp_path / "t.docx", master_for_mapping=m)
    assert how == "builtin"


def test_markdown_render():
    md = render.to_markdown(normalize_master(parsed_from_fake()))
    assert md.startswith("# Alex Example") and "## Experience" in md and "**Skills" not in md


def test_first_confirm_suggests_a_profile_from_the_resume(client, sm, fake_gw):
    import json as _json

    def responder(body):
        name = (body.get("response_format") or {}).get("json_schema", {}).get("name")
        if name == "suggest_profile":
            return _json.dumps({"titles": ["Network Engineer", "Network Administrator", "Senior Network Engineer"],
                                "must_have": ["Cisco"], "exclude": ["intern"], "seniority": ["mid", "senior", "bogus"],
                                "location": "Sacramento, CA", "remote_ok": True})
        return _responder(body)

    fake_gw.responder = responder
    _upload(client, "friend.pdf", make_pdf())
    with session_scope(sm) as s:
        draft = s.get(Resume, 1).draft
    r = client.post("/resumes/1/confirm", data=master_to_form(draft), follow_redirects=False)
    assert r.headers["location"].startswith("/resumes/1/profile?task=")
    from tests.conftest import wait_task

    assert wait_task(client, r.headers["location"])["ok"] is True
    page = client.get("/resumes/1/profile").text
    assert "Network Administrator" in page and "Sacramento, CA" in page and "Suggested from this resume" in page
    # save + find jobs runs THIS person's search, as a live task
    r = client.post("/resumes/1/profile", data={"name": "Sam: job search", "titles": "Network Engineer\nEngineer, Network Operations",
                                                "locations": "Sacramento, CA", "remote_ok": "1",
                                                "seniority": ["mid", "senior"], "find_jobs": "1"}, follow_redirects=False)
    assert r.headers["location"].startswith("/jobs?person=1&task=")
    t = wait_task(client, r.headers["location"])
    assert t["ok"] is True and t["kind"] == "search" and t["result_url"] == "/jobs?person=1"
    with session_scope(sm) as s:
        p = s.scalars(select(SearchProfile)).one()
        assert p.resume_id == 1 and not p.temporary
        assert p.keywords["titles"] == ["Network Engineer", "Engineer, Network Operations"]  # commas kept
        assert p.filters["locations"] == ["Sacramento, CA"]
    with session_scope(sm) as s:
        from app.models import RunLog

        assert [x.profile_id for x in s.scalars(select(RunLog).where(RunLog.kind == "profile"))] == [p.id]


def test_suggestion_falls_back_to_resume_titles_without_llm(client, sm, fake_gw):
    _upload(client, "alex.pdf", make_pdf())
    with session_scope(sm) as s:
        draft = s.get(Resume, 1).draft
    fake_gw.mode = "game"
    r = client.post("/resumes/1/confirm", data=master_to_form(draft), follow_redirects=False)
    from tests.conftest import wait_task

    t = wait_task(client, r.headers["location"])
    assert t["stage"] == "waiting"
    page = client.get("/resumes/1/profile").text
    assert "Filled in from the job titles" in page
    assert "Perception Engineer" in page and "Brake Systems Engineer" in page


def test_find_jobs_without_profile_goes_to_setup(client, sm):
    with session_scope(sm) as s:
        s.add(Resume(label="x", master=normalize_master(parsed_from_fake()), is_default=False))
    r = client.post("/resumes/1/find-jobs", follow_redirects=False)
    assert r.headers["location"].startswith("/resumes/1/profile")


def test_fallback_suggestion_and_schema():
    from app.llm.schemas import ProfileSuggestion
    from app.resume.suggest import fallback_suggestion, locations_for

    f = fallback_suggestion(normalize_master(parsed_from_fake()))
    assert f["titles"][:2] == ["Perception Engineer", "Senior Perception Engineer"] and "senior" in f["seniority"]
    assert locations_for("Oakland, CA") == ["Bay Area"] and locations_for("Austin, TX") == ["Austin, TX"]
    sug = ProfileSuggestion.model_validate({"titles": ["  IT  Admin ", "it admin", "x" * 99], "seniority": ["MID", "wizard"]})
    assert sug.titles == ["IT Admin", "x" * 60] and sug.seniority == ["mid"]


def test_people_picker_separates_jobs(client, migrated, sm):
    from app.pipeline.dedupe import ingest
    from app.pipeline.matching import match_profile
    from app.models import Source
    from app.sources.base import RawJob
    from app.timeutil import utcnow

    with session_scope(sm) as s:
        a = Resume(label="Justin", master=normalize_master(parsed_from_fake()), is_default=True)
        b = Resume(label="Sam", master=normalize_master(parsed_from_fake()))
        s.add_all([a, b])
        s.flush()
        pa = SearchProfile(name="Perception", keywords={"titles": ["perception engineer"]}, filters={})  # unlinked = default
        pb = SearchProfile(name="Sam: network", resume_id=b.id, keywords={"titles": ["network engineer"]}, filters={})
        src = Source(type="greenhouse", name="g", config={})
        s.add_all([pa, pb, src])
        s.flush()
        ingest(s, src, [RawJob("greenhouse", "1", "Senior Perception Engineer", "Acme", "https://a.example/1", "Oakland, CA", "x"),
                        RawJob("greenhouse", "2", "Network Engineer", "Bolt IT", "https://b.example/2", "Oakland, CA", "y")])
        aid, bid, pid_a, pid_b = a.id, b.id, pa.id, pb.id
    for pid in (pid_a, pid_b):
        match_profile(sm, migrated, __import__("app.embed.fake", fromlist=["x"]).FakeEmbedder(), pid, now=utcnow())
    every = client.get("/jobs?person=all").text
    assert "Senior Perception Engineer" in every and "Network Engineer" in every and "Everyone" in every
    sam = client.get(f"/jobs?person={bid}")
    assert "Network Engineer" in sam.text and "Senior Perception Engineer" not in sam.text
    assert "jh_person" in sam.headers.get("set-cookie", "")
    # the cookie remembers the person on the next visit (dashboard too)
    assert "Senior Perception Engineer" not in client.get("/jobs").text
    assert "Sam's job search" in client.get("/").text
    justin = client.get(f"/jobs?person={aid}").text
    assert "Senior Perception Engineer" in justin and ">Network Engineer<" not in justin


def test_rename_resume(client, sm):
    with session_scope(sm) as s:
        s.add(Resume(label="resume_final_v3", master=normalize_master(parsed_from_fake())))
    client.post("/resumes/1/rename", data={"label": "  Sam   Lee "})
    with session_scope(sm) as s:
        assert s.get(Resume, 1).label == "Sam Lee"


# ------------------------------------------------------------------ system (CT 110)
@pytest.mark.system
@pytest.mark.skipif(not (shutil.which("soffice") or shutil.which("libreoffice")), reason="LibreOffice not installed")
def test_pdf_render_with_libreoffice(tmp_path, migrated):
    m = normalize_master(parsed_from_fake())
    docx_path, _ = render.to_docx(m, tmp_path / "r.docx")
    pdf = render.docx_to_pdf(docx_path, tmp_path / "home")
    assert pdf.read_bytes().startswith(b"%PDF")
    assert "Kalman" in extract.extract_pdf(pdf)


@pytest.mark.system
@pytest.mark.skipif(not shutil.which("pdftoppm"), reason="poppler-utils not installed")
def test_pdftoppm_renders_pages(tmp_path):
    p = tmp_path / "s.pdf"
    p.write_bytes(make_scanned_pdf())
    pages = extract.pdf_pages_to_png(p)
    assert pages and pages[0].startswith(b"\x89PNG")
