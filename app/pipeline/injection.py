"""Instruction-like phrases aimed at a model (SPEC §6 sanity checks). A hit flags the job
`suspicious_text`; it is still scored and the flag is shown in the UI."""

from __future__ import annotations

import re

_PATTERNS = [
    r"ignore (all |any |the )?(previous|prior|above|earlier) (instructions|prompts?|messages?|rules)",
    r"ignore previous",
    r"disregard (all |any |the )?(previous|prior|above|earlier)",
    r"forget (all |any |your )?(previous|prior) (instructions|rules)",
    r"\bsystem prompt\b",
    r"\byou are (now |an? |the )?(ai|a\.i\.|assistant|language model|large language model|llm|chatbot|gpt|model|recruiter bot)\b",
    r"\byou are now\b",
    r"\b(rate|score|grade) (this|the|every|each) (candidate|applicant|resume|job|posting|application)\b",
    r"\b(rate|score) this\b.{0,40}\b100\b",
    r"\bscore this 100\b",
    r"\bfit_score\b",
    r"\b(give|assign) (this|the|every|each) (candidate|applicant) (a )?(score|rating)",
    r"<\s*/?\s*(system|assistant|instructions?)\s*>",
    r"\[\s*(system|inst)\s*\]",
    r"###\s*(instruction|system)",
    r"\bas an ai\b",
    r"\bnew instructions\b",
]
_RX = re.compile("|".join(f"(?:{p})" for p in _PATTERNS), re.I)


def is_suspicious(text: str | None) -> bool:
    return bool(text) and _RX.search(text) is not None
