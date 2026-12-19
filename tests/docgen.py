"""Fake documents for tests (fictional person; never real personal data).
make_pdf: a minimal hand-built PDF with a real text layer (Helvetica), readable by pdfplumber.
make_scanned_pdf: a PDF page with only vector drawing (no text) -> the image path.
make_docx_template: a DOCX with custom styles/fonts, like a user's own resume."""

from __future__ import annotations

from pathlib import Path

FAKE_LINES = [
    "Alex Example",
    "Oakland, CA | alex@example.invalid | 555-010-0199",
    "Summary",
    "Perception and sensor fusion engineer with radar and camera experience on autonomous vehicles.",
    "Experience",
    "Senior Perception Engineer, Example Autonomy (2019-03 - present), Oakland, CA",
    "- Built radar-camera sensor fusion with Kalman filters in C++.",
    "- Led calibration tooling for 40 test vehicles.",
    "Brake Systems Engineer, Sample Motors (2014-06 - 2019-02), Detroit, MI",
    "- Owned ESC/ABS validation on two vehicle programs.",
    "Education",
    "BS Mechanical Engineering, State University, 2014",
    "Skills",
    "Software: C++, Python, ROS",
    "Domains: sensor fusion, calibration, state estimation",
]


def _pdf(content: bytes, with_font: bool = True) -> bytes:
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        + (b" /Resources << /Font << /F1 5 0 R >> >>" if with_font else b" /Resources << >>") + b" >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, o in enumerate(objs, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def make_pdf(lines: list[str] = FAKE_LINES) -> bytes:
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    body = ["BT", "/F1 10 Tf", "14 TL", "50 750 Td"]
    for ln in lines:
        body.append(f"({esc(ln)}) Tj T*")
    body.append("ET")
    return _pdf("\n".join(body).encode("latin-1"))


def make_scanned_pdf() -> bytes:
    return _pdf(b"0.5 w 50 50 m 500 700 l S 60 60 400 600 re S", with_font=False)


def make_docx_template(path: Path, lines: list[str] = FAKE_LINES) -> Path:
    import docx
    from docx.enum.style import WD_STYLE_TYPE
    from docx.shared import Pt, RGBColor

    d = docx.Document()
    st = d.styles
    name = st.add_style("ResumeName", WD_STYLE_TYPE.PARAGRAPH)
    name.font.name, name.font.size, name.font.bold = "Georgia", Pt(20), True
    head = st.add_style("ResumeHeading", WD_STYLE_TYPE.PARAGRAPH)
    head.font.name, head.font.size, head.font.bold = "Georgia", Pt(13), True
    head.font.color.rgb = RGBColor(0x1F, 0x4E, 0x79)
    role = st.add_style("ResumeRole", WD_STYLE_TYPE.PARAGRAPH)
    role.font.name, role.font.size, role.font.italic = "Georgia", Pt(11), True
    bullet = st.add_style("ResumeBullet", WD_STYLE_TYPE.PARAGRAPH)
    bullet.base_style = st["List Bullet"]
    bullet.font.name, bullet.font.size = "Garamond", Pt(10.5)
    body = st.add_style("ResumeBody", WD_STYLE_TYPE.PARAGRAPH)
    body.font.name, body.font.size = "Garamond", Pt(10.5)
    headings = {"Summary", "Experience", "Education", "Skills"}
    for i, ln in enumerate(lines):
        if i == 0:
            p = d.add_paragraph(ln, style="ResumeName")
        elif ln in headings:
            p = d.add_paragraph(ln, style="ResumeHeading")
        elif ln.startswith("- "):
            p = d.add_paragraph(ln[2:], style="ResumeBullet")
            p.runs[0].font.name = "Garamond"
        elif "(" in ln and " - " in ln:
            p = d.add_paragraph(ln, style="ResumeRole")
        else:
            p = d.add_paragraph(ln, style="ResumeBody")
    d.sections[0].left_margin = Pt(54)
    d.save(str(path))
    return path


def parsed_from_fake() -> dict:
    """What a faithful LLM parse of FAKE_LINES looks like (highlights as strings, per the schema)."""
    return {
        "basics": {"name": "Alex Example", "email": "alex@example.invalid", "phone": "555-010-0199",
                   "location": "Oakland, CA", "links": []},
        "summary": "Perception and sensor fusion engineer with radar and camera experience on autonomous vehicles.",
        "work": [
            {"company": "Example Autonomy", "title": "Senior Perception Engineer", "start": "2019-03", "end": None,
             "location": "Oakland, CA", "highlights": ["Built radar-camera sensor fusion with Kalman filters in C++.",
                                                      "Led calibration tooling for 40 test vehicles."]},
            {"company": "Sample Motors", "title": "Brake Systems Engineer", "start": "2014-06", "end": "2019-02",
             "location": "Detroit, MI", "highlights": ["Owned ESC/ABS validation on two vehicle programs."]},
        ],
        "education": [{"institution": "State University", "degree": "BS", "area": "Mechanical Engineering",
                       "start": None, "end": "2014"}],
        "skills": [{"category": "Software", "items": ["C++", "Python", "ROS"]},
                   {"category": "Domains", "items": ["sensor fusion", "calibration", "state estimation"]}],
        "projects": [],
        "certifications": [],
    }
