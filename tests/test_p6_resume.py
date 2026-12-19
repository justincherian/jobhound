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
    return client.post("/resumes/upload", files={"file": (name, data)}, follow_redirects=False)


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
    assert "LLM+unavailable" in r.headers["location"] or "LLM%20unavailable" in r.headers["location"]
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


def test_find_jobs_creates_temporary_profile(client, sm, monkeypatch):
    import app.web.routes_resumes as rr

    started = []

    async def fake_quick(r, pid):
        started.append(pid)

    monkeypatch.setattr(rr, "_quick_search", fake_quick)
    _upload(client, "alex.pdf", make_pdf())
    with session_scope(sm) as s:
        draft = s.get(Resume, 1).draft
    f = master_to_form(draft)
    f["find_jobs"] = "1"
    r = client.post("/resumes/1/confirm", data=f, follow_redirects=False)
    assert r.headers["location"].startswith("/jobs?profile=")
    with session_scope(sm) as s:
        p = s.scalars(select(SearchProfile)).one()
        assert p.temporary and p.resume_id == 1 and "Senior Perception Engineer" in p.keywords["titles"]
    assert started == [p.id]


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
