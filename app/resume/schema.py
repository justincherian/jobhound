"""Master resume JSON (SPEC §7): JSON Resume-style, with stable ids on every role,
project and bullet so tailoring can cite `source_bullet_id` (anti-fabrication)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class _M(BaseModel):
    model_config = ConfigDict(extra="ignore")


class Bullet(_M):
    id: str = ""
    text: str


class Link(_M):
    label: str = ""
    url: str


class Basics(_M):
    name: str = ""
    email: str = ""
    phone: str = ""
    location: str = ""
    links: list[Link] = Field(default_factory=list)


class Work(_M):
    id: str = ""
    company: str
    title: str
    start: str | None = None
    end: str | None = None
    location: str | None = None
    highlights: list[Bullet] = Field(default_factory=list)


class Education(_M):
    institution: str
    degree: str | None = None
    area: str | None = None
    start: str | None = None
    end: str | None = None


class SkillGroup(_M):
    category: str = "Skills"
    items: list[str] = Field(default_factory=list)


class Project(_M):
    id: str = ""
    name: str
    description: str | None = None
    highlights: list[Bullet] = Field(default_factory=list)


class Certification(_M):
    name: str
    issuer: str | None = None
    date: str | None = None


class MasterResume(_M):
    basics: Basics = Field(default_factory=Basics)
    summary: str = ""
    work: list[Work] = Field(default_factory=list)
    education: list[Education] = Field(default_factory=list)
    skills: list[SkillGroup] = Field(default_factory=list)
    projects: list[Project] = Field(default_factory=list)
    certifications: list[Certification] = Field(default_factory=list)


def _coerce_bullets(items: list[Any]) -> list[dict[str, Any]]:
    out = []
    for b in items or []:
        if isinstance(b, str):
            out.append({"text": b})
        elif isinstance(b, dict) and b.get("text"):
            out.append(b)
    return out


def normalize_master(data: dict[str, Any]) -> dict[str, Any]:
    """Validate, coerce string bullets to objects, and assign stable ids (w1, w1b1, p1, p1b1).
    Existing ids are kept; new ones never collide."""
    data = dict(data or {})
    for sec in ("work", "projects"):
        data[sec] = [dict(x, highlights=_coerce_bullets(x.get("highlights"))) for x in data.get(sec) or []
                     if isinstance(x, dict)]
    m = MasterResume.model_validate(data).model_dump()
    used = {b["id"] for sec in ("work", "projects") for x in m[sec] for b in x["highlights"] if b["id"]}
    used |= {x["id"] for sec in ("work", "projects") for x in m[sec] if x["id"]}
    for sec, prefix in (("work", "w"), ("projects", "p")):
        n = 0
        for x in m[sec]:
            if not x["id"]:
                n += 1
                while f"{prefix}{n}" in used:
                    n += 1
                x["id"] = f"{prefix}{n}"
                used.add(x["id"])
            k = 0
            for b in x["highlights"]:
                if not b["id"]:
                    k += 1
                    while f"{x['id']}b{k}" in used:
                        k += 1
                    b["id"] = f"{x['id']}b{k}"
                    used.add(b["id"])
    return m


def bullet_index(master: dict[str, Any]) -> dict[str, str]:
    """{bullet_id: text} for every work/project bullet."""
    return {b["id"]: b["text"] for sec in ("work", "projects") for x in master.get(sec) or []
            for b in x.get("highlights") or [] if isinstance(b, dict) and b.get("id")}


MASTER_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["basics", "summary", "work", "education", "skills", "projects", "certifications"],
    "properties": {
        "basics": {"type": "object", "additionalProperties": False,
                   "required": ["name", "email", "phone", "location", "links"],
                   "properties": {"name": {"type": "string"}, "email": {"type": "string"},
                                  "phone": {"type": "string"}, "location": {"type": "string"},
                                  "links": {"type": "array", "items": {
                                      "type": "object", "additionalProperties": False, "required": ["label", "url"],
                                      "properties": {"label": {"type": "string"}, "url": {"type": "string"}}}}}},
        "summary": {"type": "string"},
        "work": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["company", "title", "start", "end", "location", "highlights"],
            "properties": {"company": {"type": "string"}, "title": {"type": "string"},
                           "start": {"type": ["string", "null"]}, "end": {"type": ["string", "null"]},
                           "location": {"type": ["string", "null"]},
                           "highlights": {"type": "array", "items": {"type": "string"}}}}},
        "education": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["institution", "degree", "area", "start", "end"],
            "properties": {"institution": {"type": "string"}, "degree": {"type": ["string", "null"]},
                           "area": {"type": ["string", "null"]}, "start": {"type": ["string", "null"]},
                           "end": {"type": ["string", "null"]}}}},
        "skills": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["category", "items"],
            "properties": {"category": {"type": "string"}, "items": {"type": "array", "items": {"type": "string"}}}}},
        "projects": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "description", "highlights"],
            "properties": {"name": {"type": "string"}, "description": {"type": ["string", "null"]},
                           "highlights": {"type": "array", "items": {"type": "string"}}}}},
        "certifications": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "issuer", "date"],
            "properties": {"name": {"type": "string"}, "issuer": {"type": ["string", "null"]},
                           "date": {"type": ["string", "null"]}}}},
    },
}
