"""Text extraction from uploaded resumes (SPEC §7). PDF: pdfplumber (layout-aware);
DOCX: python-docx (paragraphs + tables). Scanned PDFs (< ~200 chars) go to the image path:
pdftoppm at 150 dpi (system binary, CT 110)."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
SCANNED_THRESHOLD = 200
MAX_PAGES_AS_IMAGES = 4


class UploadRejected(ValueError):
    pass


def sniff_type(filename: str, head: bytes) -> str:
    """'pdf' or 'docx' by extension AND magic bytes."""
    name = filename.lower()
    if name.endswith(".pdf") and head.startswith(b"%PDF"):
        return "pdf"
    if name.endswith(".docx") and head.startswith(b"PK\x03\x04"):
        return "docx"
    raise UploadRejected("only PDF or DOCX files are accepted")


def extract_pdf(path: Path) -> str:
    import pdfplumber

    parts = []
    with pdfplumber.open(str(path)) as pdf:
        for page in pdf.pages:
            parts.append(page.extract_text(x_tolerance=2, y_tolerance=3, layout=False) or "")
    return "\n\n".join(p.strip() for p in parts if p.strip())


def extract_docx(path: Path) -> str:
    import docx

    d = docx.Document(str(path))
    lines = [p.text for p in d.paragraphs]
    for table in d.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                lines.append(" | ".join(dict.fromkeys(cells)))
    return "\n".join(l for l in lines if l.strip())


def extract_text(path: Path, kind: str) -> str:
    return extract_pdf(path) if kind == "pdf" else extract_docx(path)


def is_scanned(text: str) -> bool:
    return len(text.strip()) < SCANNED_THRESHOLD


def pdf_pages_to_png(path: Path, *, dpi: int = 150, max_pages: int = MAX_PAGES_AS_IMAGES) -> list[bytes]:
    exe = shutil.which("pdftoppm")
    if not exe:
        raise RuntimeError("pdftoppm not installed")
    with tempfile.TemporaryDirectory() as td:
        subprocess.run([exe, "-r", str(dpi), "-png", "-f", "1", "-l", str(max_pages), str(path), f"{td}/page"],
                       check=True, capture_output=True, timeout=120)
        return [p.read_bytes() for p in sorted(Path(td).glob("page*.png"))]
