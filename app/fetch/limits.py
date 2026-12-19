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
