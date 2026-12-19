"""ATS auto-detection from a careers URL and its page HTML (SPEC §5).

Never guesses slugs: returns None when nothing unambiguous is found, and the
company stays "unresolved" for the user to fill in.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from app.fetch.errors import Blocked, FetchError, FetchRefused
from app.fetch.fetcher import Fetcher


@dataclass
class Detection:
    ats_type: str
    slug: str
    params: dict[str, Any] = field(default_factory=dict)


_SLUG = r"([A-Za-z0-9][A-Za-z0-9_.-]*)"
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/" + _SLUG, re.I)),
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/embed/job_board(?:/js)?\?for=" + _SLUG, re.I)),
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?!embed\b)" + _SLUG, re.I)),
    ("lever", re.compile(r"api\.lever\.co/v0/postings/" + _SLUG, re.I)),
    ("lever", re.compile(r"jobs\.lever\.co/" + _SLUG, re.I)),
    ("ashby", re.compile(r"api\.ashbyhq\.com/posting-api/job-board/" + _SLUG, re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/" + _SLUG, re.I)),
    ("smartrecruiters", re.compile(r"api\.smartrecruiters\.com/v1/companies/" + _SLUG, re.I)),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/" + _SLUG, re.I)),
    ("workable", re.compile(r"apply\.workable\.com/(?:api/v\d/widget/accounts/)?" + _SLUG, re.I)),
    ("recruitee", re.compile(r"(?<![\w.-])([a-z0-9][a-z0-9-]*)\.recruitee\.com", re.I)),
    ("bamboohr", re.compile(r"(?<![\w.-])([a-z0-9][a-z0-9-]*)\.bamboohr\.com/(?:careers|jobs)", re.I)),
]
_WORKDAY = re.compile(
    r"(?P<host>(?P<tenant>[a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com)/(?:wday/cxs/[a-z0-9-]+/)?(?:[a-z]{2}-[A-Z]{2}/)?(?P<site>[A-Za-z0-9_-]+)",
    re.I,
)
_IGNORED_SLUGS = {"embed", "js", "jobs", "v1", "api", "careers", "static", "assets", "favicon.ico", "www", "app",
                  "help", "support", "blog", "login", "signin", "j", "o"}


def detect_from_text(text: str) -> Detection | None:
    """Look for exactly one ATS board in a URL or HTML. Ambiguous -> None."""
    found: dict[tuple[str, str], Detection] = {}
    for ats, rx in _PATTERNS:
        for m in rx.finditer(text):
            slug = m.group(1).rstrip(".").split("/")[0]
            if slug.lower() in _IGNORED_SLUGS:
                continue
            found.setdefault((ats, slug.lower()), Detection(ats, slug, {"slug": slug}))
    for m in _WORKDAY.finditer(text):
        site = m["site"]
        if site.lower() in ("wday", "en-us"):
            continue
        host = m["host"].lower()
        key = ("workday", f"{host}/{site}".lower())
        found.setdefault(key, Detection("workday", f"{host}/{site}", {"host": host, "tenant": m["tenant"].lower(), "site": site}))
    if len(found) == 1:
        return next(iter(found.values()))
    if len(found) > 1:
        # one ATS type with several slugs, or several ATSes: ambiguous, don't guess
        return None
    return None


async def detect(fetcher: Fetcher, careers_url: str) -> tuple[Detection | None, str]:
    """Returns (detection, how): how = url|html|not_found|fetch_<reason>."""
    d = detect_from_text(careers_url)
    if d:
        return d, "url"
    if not urlsplit(careers_url).hostname:
        return None, "bad_url"
    try:
        res = await fetcher.get(careers_url, kind="watchlist")
    except FetchRefused as e:
        return None, f"fetch_{e.reason}"
    except Blocked:
        return None, "fetch_blocked"
    except FetchError as e:
        return None, f"fetch_status_{e.status}"
    d = detect_from_text(res.final_url) or detect_from_text(res.text())
    return (d, "html") if d else (None, "not_found")
