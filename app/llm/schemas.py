"""Pydantic schemas for every LLM output (SPEC §13). Values are clamped/validated in code."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ScoreResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    fit_score: int
    seniority_match: Literal["under", "match", "over"]
    matched_requirements: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    dealbreakers: list[str] = Field(default_factory=list)
    one_line_pitch: str = ""
    recommend: Literal["apply", "maybe", "skip"]

    @field_validator("fit_score", mode="before")
    @classmethod
    def _clamp(cls, v):  # injection defense: clamp, never trust
        try:
            v = int(round(float(v)))
        except (TypeError, ValueError):
            raise ValueError("fit_score must be a number")
        return max(0, min(100, v))

    @field_validator("one_line_pitch")
    @classmethod
    def _pitch_len(cls, v: str) -> str:
        words = v.split()
        return " ".join(words[:30])

    @field_validator("matched_requirements", "gaps", "dealbreakers")
    @classmethod
    def _cap_lists(cls, v: list[str]) -> list[str]:
        return [str(x)[:300] for x in v[:15]]


SCORE_JSON_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["fit_score", "seniority_match", "matched_requirements", "gaps", "dealbreakers",
                 "one_line_pitch", "recommend"],
    "properties": {
        "fit_score": {"type": "integer", "minimum": 0, "maximum": 100},
        "seniority_match": {"type": "string", "enum": ["under", "match", "over"]},
        "matched_requirements": {"type": "array", "items": {"type": "string"}},
        "gaps": {"type": "array", "items": {"type": "string"}},
        "dealbreakers": {"type": "array", "items": {"type": "string"}},
        "one_line_pitch": {"type": "string"},
        "recommend": {"type": "string", "enum": ["apply", "maybe", "skip"]},
    },
}


# ------------------------------------------------------------------ tailoring (§7)
CHANGE_TYPES = ("reorder_bullets", "rephrase_bullet", "drop_bullet", "reorder_skills", "summary_rewrite")


class TailorChange(BaseModel):
    model_config = ConfigDict(extra="ignore")
    type: Literal["reorder_bullets", "rephrase_bullet", "drop_bullet", "reorder_skills", "summary_rewrite"]
    role_id: str = ""
    source_bullet_id: str = ""
    text: str = ""
    order: list[str] = Field(default_factory=list)
    category: str = ""
    items: list[str] = Field(default_factory=list)
    reason: str = ""


class TailorProposal(BaseModel):
    model_config = ConfigDict(extra="ignore")
    changes: list[TailorChange] = Field(default_factory=list)

    @field_validator("changes")
    @classmethod
    def _cap(cls, v):
        return v[:60]


TAILOR_JSON_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["changes"],
    "properties": {"changes": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["type", "role_id", "source_bullet_id", "text", "order", "category", "items", "reason"],
        "properties": {
            "type": {"type": "string", "enum": list(CHANGE_TYPES)},
            "role_id": {"type": "string"}, "source_bullet_id": {"type": "string"}, "text": {"type": "string"},
            "order": {"type": "array", "items": {"type": "string"}}, "category": {"type": "string"},
            "items": {"type": "array", "items": {"type": "string"}}, "reason": {"type": "string"}}}}},
}


# ------------------------------------------------------------------ cover letters (§8)
class LetterParagraph(BaseModel):
    model_config = ConfigDict(extra="ignore")
    text: str
    evidence_bullet_ids: list[str] = Field(default_factory=list)


class LetterRequirement(BaseModel):
    model_config = ConfigDict(extra="ignore")
    requirement: str
    evidence_bullet_ids: list[str] = Field(default_factory=list)


class CoverLetterOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    greeting: str = "Dear Hiring Team,"
    paragraphs: list[LetterParagraph]
    requirements_addressed: list[LetterRequirement] = Field(default_factory=list)
    closing: str = "Sincerely,"


LETTER_JSON_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["greeting", "paragraphs", "requirements_addressed", "closing"],
    "properties": {
        "greeting": {"type": "string"},
        "paragraphs": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["text", "evidence_bullet_ids"],
            "properties": {"text": {"type": "string"}, "evidence_bullet_ids": {"type": "array", "items": {"type": "string"}}}}},
        "requirements_addressed": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["requirement", "evidence_bullet_ids"],
            "properties": {"requirement": {"type": "string"},
                           "evidence_bullet_ids": {"type": "array", "items": {"type": "string"}}}}},
        "closing": {"type": "string"},
    },
}


# ------------------------------------------------------------------ profile suggestion (per person)
SENIORITY_LEVELS = ("intern", "junior", "mid", "senior", "staff", "principal", "lead", "manager", "director")


class ProfileSuggestion(BaseModel):
    model_config = ConfigDict(extra="ignore")
    titles: list[str] = Field(default_factory=list)
    must_have: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    seniority: list[str] = Field(default_factory=list)
    location: str = ""
    remote_ok: bool = True

    @field_validator("titles", "must_have", "exclude")
    @classmethod
    def _clean(cls, v: list[str]) -> list[str]:
        out = []
        for x in v:
            x = " ".join(str(x).split())[:60]
            if 2 <= len(x) and x.lower() not in {o.lower() for o in out}:
                out.append(x)
        return out[:15]

    @field_validator("seniority")
    @classmethod
    def _levels(cls, v: list[str]) -> list[str]:
        return [x for x in dict.fromkeys(str(s).lower().strip() for s in v) if x in SENIORITY_LEVELS]

    @field_validator("location")
    @classmethod
    def _loc(cls, v: str) -> str:
        return " ".join(str(v).split())[:80]


PROFILE_SUGGESTION_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["titles", "must_have", "exclude", "seniority", "location", "remote_ok"],
    "properties": {
        "titles": {"type": "array", "items": {"type": "string"}},
        "must_have": {"type": "array", "items": {"type": "string"}},
        "exclude": {"type": "array", "items": {"type": "string"}},
        "seniority": {"type": "array", "items": {"type": "string", "enum": list(SENIORITY_LEVELS)}},
        "location": {"type": "string"},
        "remote_ok": {"type": "boolean"},
    },
}
