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


STRONG_MARKERS = ("cf-challenge", "px-captcha", "unusual traffic", "verify you are human", "challenge-platform",
                  "captcha-delivery", "are you a robot", "access denied")
WEAK_MARKERS = ("captcha",)  # also appears in normal pages that embed a reCAPTCHA/hCaptcha form widget
CHALLENGE_MAX_VISIBLE_CHARS = 2500
_TAGS = re.compile(rb"<[^>]+>")


def has_captcha_markers(body: bytes, content_type: str | None) -> bool:
    """Challenge pages are HTML. JSON API payloads aren't checked: a posting that
    mentions "captcha" must not trip the breaker on an ATS API.

    Script/style contents are ignored (normal pages ship captcha-widget JS). Strong challenge
    markers always count. The bare word "captcha" counts only on a page with little visible
    text, which is what real challenge pages look like; a full careers page with a reCAPTCHA-
    protected form is not a block (found at D4: a 36 KB careers page was flagged)."""
    ct = (content_type or "").lower()
    if "json" in ct:
        return False
    stripped = _SCRIPT_STYLE.sub(b" ", body[:500_000])
    sample = stripped.decode("utf-8", "replace").lower()
    if any(m in sample for m in CAPTCHA_MARKERS if m not in WEAK_MARKERS):
        return True
    if any(m in sample for m in STRONG_MARKERS):
        return True
    if any(m in sample for m in WEAK_MARKERS):
        visible = b" ".join(_TAGS.sub(b" ", stripped).split())
        return len(visible) < CHALLENGE_MAX_VISIBLE_CHARS
    return False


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
