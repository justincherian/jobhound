"""Render a resume (master or tailored version) to Markdown, DOCX and PDF (SPEC §7).

DOCX with the user's own template: the uploaded DOCX is kept as a template. Example paragraphs
for each role (name, contact, heading, role line, bullet, body) are found by matching the
template's text against the confirmed master; those paragraphs are cloned (keeping paragraph
style, numbering and run formatting) and given the new text. If mapping fails, a clean built-in
template is used. PDF goes through LibreOffice headless with HOME under the data dir.
"""

from __future__ import annotations

import copy
import difflib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

SECTION_WORDS = {
    "summary": ("summary", "profile", "professional summary", "about"),
    "work": ("experience", "work experience", "professional experience", "employment", "work history"),
    "education": ("education",),
    "skills": ("skills", "technical skills", "core skills", "skills & tools"),
    "projects": ("projects", "selected projects"),
    "certifications": ("certifications", "certificates", "licenses"),
}
SECTION_TITLES = {"summary": "Summary", "work": "Experience", "projects": "Projects", "education": "Education",
                  "skills": "Skills", "certifications": "Certifications"}
ORDER = ("summary", "work", "projects", "education", "skills", "certifications")


def _dates(x: dict[str, Any]) -> str:
    s, e = x.get("start"), x.get("end")
    if not s and not e:
        return ""
    return f"{s or ''} – {e or 'Present'}"


def role_line(w: dict[str, Any]) -> str:
    parts = [w.get("title") or "", w.get("company") or ""]
    line = " — ".join(p for p in parts if p)
    extra = ", ".join(p for p in (w.get("location"), _dates(w)) if p)
    return f"{line} ({extra})" if extra else line


def edu_line(e: dict[str, Any]) -> str:
    deg = " ".join(p for p in (e.get("degree"), e.get("area")) if p)
    return ", ".join(p for p in (deg, e.get("institution"), e.get("end")) if p)


def contact_line(b: dict[str, Any]) -> str:
    items = [b.get("location"), b.get("email"), b.get("phone")] + [l.get("url") for l in b.get("links") or []]
    return " · ".join(i for i in items if i)


def has_content(doc: dict[str, Any], sec: str) -> bool:
    v = doc.get(sec)
    return bool(v.strip()) if isinstance(v, str) else bool(v)


# ------------------------------------------------------------------ markdown
def to_markdown(doc: dict[str, Any]) -> str:
    b = doc.get("basics") or {}
    out = [f"# {b.get('name') or 'Resume'}"]
    if contact_line(b):
        out.append(contact_line(b))
    for sec in ORDER:
        if not has_content(doc, sec):
            continue
        out.append(f"\n## {SECTION_TITLES[sec]}")
        if sec == "summary":
            out.append(doc["summary"])
        elif sec == "work":
            for w in doc["work"]:
                out.append(f"\n**{role_line(w)}**")
                out += [f"- {h['text']}" for h in w.get("highlights") or []]
        elif sec == "projects":
            for p in doc["projects"]:
                out.append(f"\n**{p.get('name')}**" + (f": {p['description']}" if p.get("description") else ""))
                out += [f"- {h['text']}" for h in p.get("highlights") or []]
        elif sec == "education":
            out += [f"- {edu_line(e)}" for e in doc["education"]]
        elif sec == "skills":
            out += [f"- **{g.get('category')}:** {', '.join(g.get('items') or [])}" for g in doc["skills"]]
        elif sec == "certifications":
            out += [f"- {', '.join(p for p in (c.get('name'), c.get('issuer'), c.get('date')) if p)}"
                    for c in doc["certifications"]]
    return "\n".join(out).strip() + "\n"


# ------------------------------------------------------------------ docx: template mapping
def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (s or "").lower())).strip()


def _similar(a: str, b: str) -> float:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def map_template(template: Path, master: dict[str, Any]) -> dict[str, int] | None:
    """Indices of example paragraphs per role in the template body, or None if mapping fails."""
    import docx

    d = docx.Document(str(template))
    paras = d.paragraphs
    found: dict[str, int] = {}
    name = (master.get("basics") or {}).get("name") or ""
    bullets = [h["text"] for sec in ("work", "projects") for x in master.get(sec) or [] for h in x.get("highlights") or []]
    roles = [(w.get("company") or "", w.get("title") or "") for w in master.get("work") or []]
    heading_words = {w for ws in SECTION_WORDS.values() for w in ws}
    for i, p in enumerate(paras):
        t = p.text.strip()
        if not t:
            continue
        n = _norm(t)
        if "name" not in found and name and _norm(name) == n:
            found["name"] = i
            continue
        if "heading" not in found and n in heading_words:
            found["heading"] = i
            continue
        if "contact" not in found and ("@" in t or re.search(r"\d{3}[\s.\-)]\d{3}", t)) and len(t) < 200:
            found["contact"] = i
            continue
        if "role" not in found and any(c and t_ and _norm(c) in n and _norm(t_) in n for c, t_ in roles):
            found["role"] = i
            continue
        if "bullet" not in found and bullets and max(_similar(t, b) for b in bullets) >= 0.8:
            found["bullet"] = i
            continue
        if "body" not in found and master.get("summary") and _similar(t, master["summary"]) >= 0.6:
            found["body"] = i
    if "heading" not in found or "bullet" not in found:
        return None
    found.setdefault("role", found["bullet"])
    found.setdefault("body", found["bullet"])
    found.setdefault("name", found["heading"])
    found.setdefault("contact", found["body"])
    return found


def _set_text(p_el, text: str) -> None:
    """Keep pPr and the first run's rPr; replace all runs with one run holding `text`."""
    from docx.oxml.ns import qn

    runs = p_el.findall(qn("w:r"))
    rpr = None
    for r in runs:
        if r.find(qn("w:t")) is not None:
            rp = r.find(qn("w:rPr"))
            rpr = copy.deepcopy(rp) if rp is not None else None
            break
    for child in list(p_el):
        if child.tag != qn("w:pPr"):
            p_el.remove(child)
    from docx.oxml import OxmlElement

    r = OxmlElement("w:r")
    if rpr is not None:
        r.append(rpr)
    t = OxmlElement("w:t")
    t.set(qn("xml:space"), "preserve")
    t.text = text
    r.append(t)
    p_el.append(r)


def _lines(doc: dict[str, Any]) -> list[tuple[str, str]]:
    """(role, text) in output order."""
    b = doc.get("basics") or {}
    out = [("name", b.get("name") or "Resume")]
    if contact_line(b):
        out.append(("contact", contact_line(b)))
    for sec in ORDER:
        if not has_content(doc, sec):
            continue
        out.append(("heading", SECTION_TITLES[sec]))
        if sec == "summary":
            out.append(("body", doc["summary"]))
        elif sec == "work":
            for w in doc["work"]:
                out.append(("role", role_line(w)))
                out += [("bullet", h["text"]) for h in w.get("highlights") or []]
        elif sec == "projects":
            for p in doc["projects"]:
                out.append(("role", p.get("name", "") + (f": {p['description']}" if p.get("description") else "")))
                out += [("bullet", h["text"]) for h in p.get("highlights") or []]
        elif sec == "education":
            out += [("body", edu_line(e)) for e in doc["education"]]
        elif sec == "skills":
            out += [("body", f"{g.get('category')}: {', '.join(g.get('items') or [])}") for g in doc["skills"]]
        elif sec == "certifications":
            out += [("body", ", ".join(p for p in (c.get("name"), c.get("issuer"), c.get("date")) if p))
                    for c in doc["certifications"]]
    return out


def to_docx_template(doc: dict[str, Any], template: Path, mapping: dict[str, int], out: Path) -> Path:
    import docx
    from docx.oxml.ns import qn

    d = docx.Document(str(template))
    paras = d.paragraphs
    examples = {role: copy.deepcopy(paras[i]._p) for role, i in mapping.items()}
    body = d.element.body
    for child in list(body):
        if child.tag in (qn("w:p"), qn("w:tbl")):
            body.remove(child)
    sect = body.find(qn("w:sectPr"))
    for role, text in _lines(doc):
        p_el = copy.deepcopy(examples[role])
        _set_text(p_el, text)
        if sect is not None:
            sect.addprevious(p_el)
        else:
            body.append(p_el)
    d.save(str(out))
    return out


def to_docx_builtin(doc: dict[str, Any], out: Path) -> Path:
    import docx
    from docx.shared import Pt

    d = docx.Document()
    st = d.styles["Normal"]
    st.font.name = "Calibri"
    st.font.size = Pt(11)
    for role, text in _lines(doc):
        if role == "name":
            d.add_heading(text, level=0)
        elif role == "heading":
            d.add_heading(text, level=1)
        elif role == "role":
            p = d.add_paragraph()
            p.add_run(text).bold = True
        elif role == "bullet":
            d.add_paragraph(text, style="List Bullet")
        else:
            d.add_paragraph(text)
    d.save(str(out))
    return out


def to_docx(doc: dict[str, Any], out: Path, *, template: Path | None = None,
            master_for_mapping: dict[str, Any] | None = None) -> tuple[Path, str]:
    """Returns (path, 'template'|'builtin')."""
    if template and template.exists():
        try:
            mapping = map_template(template, master_for_mapping or doc)
        except Exception:  # corrupt template: fall back
            mapping = None
        if mapping:
            return to_docx_template(doc, template, mapping, out), "template"
    return to_docx_builtin(doc, out), "builtin"


# ------------------------------------------------------------------ pdf
def soffice_path() -> str | None:
    return shutil.which("soffice") or shutil.which("libreoffice")


def docx_to_pdf(docx_path: Path, home_dir: Path, timeout: int = 120) -> Path:
    exe = soffice_path()
    if not exe:
        raise RuntimeError("LibreOffice (soffice) not installed")
    home_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, HOME=str(home_dir))
    with tempfile.TemporaryDirectory(dir=str(home_dir)) as td:
        subprocess.run([exe, "--headless", "--norestore", "--convert-to", "pdf", "--outdir", td, str(docx_path)],
                       check=True, capture_output=True, timeout=timeout, env=env)
        produced = Path(td) / (docx_path.stem + ".pdf")
        if not produced.exists():
            raise RuntimeError("soffice produced no PDF")
        final = docx_path.with_suffix(".pdf")
        shutil.move(str(produced), final)
    return final
