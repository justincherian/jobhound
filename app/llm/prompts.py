"""Versioned prompt files in app/llm/prompts/ (SPEC §13)."""

from __future__ import annotations

import hashlib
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


def tag(name: str, text: str) -> str:
    """Wrap untrusted text in XML-style tags, neutralizing any closing tag inside it."""
    safe = text.replace(f"</{name}>", f"</ {name}>").replace(f"<{name}>", f"< {name}>")
    return f"<{name}>\n{safe}\n</{name}>"
