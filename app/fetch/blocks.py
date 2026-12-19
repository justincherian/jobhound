"""Block detection (SPEC §4)."""

from __future__ import annotations

import email.utils
import re
from datetime import datetime, timezone

from app.fetch.limits import BLOCK_STATUS, CAPTCHA_MARKERS

_SCRIPT_STYLE = re.compile(rb"<(script|style)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_LOGIN_RE = re.compile(r"(log-?in|sign-?in|authwall|/(auth|sso|oauth2?)(/|\?|$)|challenge|captcha|checkpoint)", re.I)


def is_block_status(status: int) -> bool:
    return status in BLOCK_STATUS


def has_captcha_markers(body: bytes, content_type: str | None) -> bool:
    """Challenge pages are HTML. JSON API payloads aren't checked: a posting that
    mentions "captcha" must not trip the breaker on an ATS API. Script/style contents
    are ignored too (see below)."""
    ct = (content_type or "").lower()
    if "json" in ct:
        return False
    # Ignore script/style contents: normal pages often ship captcha widgets' JS.
    # Challenge pages carry the markers in visible text or element ids/classes, which stay.
    stripped = _SCRIPT_STYLE.sub(b" ", body[:500_000])
    sample = stripped.decode("utf-8", "replace").lower()
    return any(m in sample for m in CAPTCHA_MARKERS)


def is_login_or_challenge_url(url: str) -> bool:
    return bool(_LOGIN_RE.search(url))


def parse_retry_after(value: str | None, now_utc: datetime) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - now_utc.replace(tzinfo=timezone.utc)).total_seconds())
