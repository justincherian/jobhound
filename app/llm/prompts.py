"""Versioned prompt files in app/llm/prompts/ (SPEC §13)."""

from __future__ import annotations

import hashlib
import re
from functools import lru_cache
from pathlib import Path

PROMPT_DIR = Path(__file__).resolve().parent / "prompts"


@lru_cache(maxsize=None)
def load(name: str) -> str:
    return (PROMPT_DIR / f"{name}.md").read_text()


def version(name: str) -> str:
    """First line of each prompt file is '<!-- version: N -->'."""
    first = load(name).splitlines()[0]
    return first.split("version:", 1)[1].strip(" ->") if "version:" in first else "0"


def body(name: str) -> str:
    lines = load(name).splitlines()
    if lines and lines[0].startswith("<!--"):
        lines = lines[1:]
    return "\n".join(lines).strip()


def prompt_hash(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode())
        h.update(b"\0")
    return h.hexdigest()


# Every tag our prompts use, plus role-like tags. Any of them inside untrusted text is defanged
# (case-insensitive, any whitespace/attributes), so data can't close its wrapper or open a new one.
PROMPT_TAGS = ("job_posting", "resume", "resume_text", "master_resume", "tailored_resume", "user_notes",
               "notes", "instructions", "system", "assistant", "user", "tool")
_TAG_RE = re.compile(r"<\s*(/?)\s*(" + "|".join(PROMPT_TAGS) + r")\b[^>]*>", re.I)


def defang(text: str) -> str:
    return _TAG_RE.sub(lambda m: f"[{m.group(1)}{m.group(2)}]", text)


def tag(name: str, text: str) -> str:
    """Wrap untrusted text in XML-style tags, defanging any prompt tag inside it."""
    return f"<{name}>\n{defang(text)}\n</{name}>"
