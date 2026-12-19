"""SPEC §4 hard limits. Never raise these in code or config (CLAUDE.md).

Settings may only tighten them (app/config.py validates that).
"""

from __future__ import annotations

import datetime as dt
from typing import Final, Literal

DomainKind = Literal["ats", "aggregator", "watchlist"]

PER_DOMAIN_CONCURRENCY: Final = 1
GLOBAL_CONCURRENCY: Final = 3

# Jittered delay between requests to the same domain, seconds (min, max).
DELAY_S: Final[dict[str, tuple[float, float]]] = {
    "ats": (1.5, 3.5),
    "watchlist": (1.5, 3.5),
    "aggregator": (4.0, 8.0),
}

BUDGET_PER_DAY: Final[dict[str, int]] = {
    "ats": 300,
    "aggregator": 60,
    "watchlist": 20,
}

MAX_PAGES_PER_AGGREGATOR_QUERY: Final = 3

MIN_RUN_INTERVAL: Final[dict[str, dt.timedelta]] = {
    "ats": dt.timedelta(hours=6),
    "aggregator": dt.timedelta(hours=24),
    "watchlist": dt.timedelta(hours=24),
}

CACHE_TTL: Final = dt.timedelta(hours=24)

BACKOFF_S: Final = (60, 300, 1800)
MAX_RETRIES: Final = 3

BREAKER_CONSECUTIVE_BLOCKS: Final = 2
BREAKER_PAUSE: Final = dt.timedelta(hours=24)
BREAKER_PAUSES_TO_DISABLE: Final = 3
BREAKER_PAUSE_WINDOW: Final = dt.timedelta(days=7)

BLOCK_STATUS: Final = frozenset({403, 429, 503})
CAPTCHA_MARKERS: Final = (
    "captcha",
    "cf-challenge",
    "px-captcha",
    "unusual traffic",
    "verify you are human",
)

# Host classes. The fetcher applies the STRICTEST tier for a host, whatever the adapter claims:
# a known aggregator host is always "aggregator"; "ats" is only honored on known ATS API hosts
# (anything else claiming "ats" is treated as "watchlist").
FORBIDDEN_HOST_SUFFIXES: Final = ("linkedin.com", "lnkd.in", "licdn.com")  # §0 rule 2: never LinkedIn
AGGREGATOR_HOST_SUFFIXES: Final = ("indeed.com", "glassdoor.com", "ziprecruiter.com", "monster.com",
                                   "simplyhired.com", "careerbuilder.com", "dice.com", "builtin.com",
                                   "wellfound.com", "angel.co")
ATS_HOST_SUFFIXES: Final = ("boards-api.greenhouse.io", "api.lever.co", "api.ashbyhq.com", "myworkdayjobs.com",
                             "api.smartrecruiters.com", "apply.workable.com", "recruitee.com", "bamboohr.com")
# Official job-search APIs: aggregator tier (60/day, 4-8 s), whatever the adapter claims.
JOB_API_HOSTS: Final = ("api.adzuna.com", "api.careeronestop.org", "data.usajobs.gov")
# APIs whose terms require the registered contact email as the User-Agent.
UA_EMAIL_HOSTS: Final = ("data.usajobs.gov",)


def _host_matches(host: str, suffixes: tuple[str, ...]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == s or host.endswith("." + s) for s in suffixes)


def is_forbidden_host(host: str) -> bool:
    return _host_matches(host, FORBIDDEN_HOST_SUFFIXES)


def is_job_api_host(host: str) -> bool:
    return _host_matches(host, JOB_API_HOSTS)


def effective_kind(host: str, claimed: str) -> str:
    if _host_matches(host, AGGREGATOR_HOST_SUFFIXES) or _host_matches(host, JOB_API_HOSTS):
        return "aggregator"
    if claimed == "ats" and not _host_matches(host, ATS_HOST_SUFFIXES):
        return "watchlist"
    return claimed
