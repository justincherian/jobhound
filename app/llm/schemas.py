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
