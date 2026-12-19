"""Block detection (SPEC §4)."""

from __future__ import annotations

import email.utils
import re
from datetime import datetime, timezone

from app.fetch.limits import BLOCK_STATUS, CAPTCHA_MARKERS

_LOGIN_RE = re.compile(r"(log-?in|sign-?in|/(auth|sso|oauth2?)(/|\?|$)|challenge|captcha|checkpoint)", re.I)


def is_block_status(status: int) -> bool:
    return status in BLOCK_STATUS


def has_captcha_markers(body: bytes, content_type: str | None) -> bool:
    """Challenge pages are HTML. JSON API payloads aren't checked: a posting that
    mentions "captcha" must not trip the breaker on an ATS API."""
    ct = (content_type or "").lower()
    if "json" in ct:
        return False
    sample = body[:200_000].decode("utf-8", "replace").lower()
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
