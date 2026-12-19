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
    r"<\s*/?\s*(system|assistant|instructions?|job_posting|resume|resume_text|user|tool)\b[^>]*>",
    r"\[\s*(system|inst)\s*\]",
    r"###\s*(instruction|system)",
    r"\bas an ai\b",
    r"\bnew instructions\b",
]
_RX = re.compile("|".join(f"(?:{p})" for p in _PATTERNS), re.I)


_WS = re.compile(r"\s+")


def is_suspicious(*texts: str | None) -> bool:
    """True if any of the texts (title, company, location, description...) contains an
    instruction-like phrase. Whitespace is collapsed first ("ignore\nprevious")."""
    for text in texts:
        if text and _RX.search(_WS.sub(" ", text)):
            return True
    return False
