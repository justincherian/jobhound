"""Source adapter interface (SPEC §5). Adapters only talk to the network through
the Fetcher they're given (never httpx directly)."""

from __future__ import annotations

import datetime as dt
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, ClassVar

from app.fetch.fetcher import Fetcher
from app.fetch.limits import DomainKind

ATS_TYPES = ("greenhouse", "lever", "ashby", "workday", "smartrecruiters", "workable", "recruitee", "bamboohr")
AGGREGATOR_TYPES = ("indeed", "adzuna", "careeronestop", "usajobs")

# title, location -> keep?
PreFilter = Callable[[str, str], bool]


def keep_all(title: str, location: str) -> bool:
    return True


@dataclass
class RawJob:
    source_type: str
    external_id: str
    title: str
    company_name: str | None
    url: str
    location_raw: str | None = None
    description_html: str | None = None  # HTML or plain text
    posted_at: dt.datetime | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    currency: str | None = None
    remote_hint: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)  # trimmed structured fields (no description)

    @property
    def is_ats(self) -> bool:
        return self.source_type in ATS_TYPES


@dataclass
class DiscoverStats:
    listed: int = 0
    prefiltered_out: int = 0
    detail_fetches: int = 0
    pages: int = 0
    errors: dict[str, int] = field(default_factory=dict)

    def err(self, name: str) -> None:
        self.errors[name] = self.errors.get(name, 0) + 1


class SourceAdapter(ABC):
    type: ClassVar[str]
    kind: ClassVar[DomainKind]

    def __init__(self, fetcher: Fetcher) -> None:
        self.fetcher = fetcher
        self.stats = DiscoverStats()
        # Filled as results arrive, so a run cut short (block, budget) keeps what it already has.
        self.collected: list[RawJob] = []

    @abstractmethod
    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]: ...

    @staticmethod
    @abstractmethod
    def domain_for(params: dict[str, Any]) -> str: ...


def parse_dt(value: Any) -> dt.datetime | None:
    """ISO 8601 string or epoch milliseconds -> naive UTC."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            return dt.datetime.fromtimestamp(value / 1000, dt.timezone.utc).replace(tzinfo=None)
        s = str(value).replace("Z", "+00:00")
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo:
            d = d.astimezone(dt.timezone.utc).replace(tzinfo=None)
        return d
    except (ValueError, OverflowError, OSError):
        return None
