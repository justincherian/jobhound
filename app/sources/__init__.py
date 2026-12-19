"""Source adapters. ADAPTERS maps source.type -> adapter class."""

from __future__ import annotations

from app.sources.ashby import AshbyAdapter
from app.sources.base import RawJob, SourceAdapter  # noqa: F401
from app.sources.greenhouse import GreenhouseAdapter
from app.sources.lever import LeverAdapter
from app.sources.indeed import IndeedAdapter
from app.sources.watchlist import WatchlistAdapter
from app.sources.workday import WorkdayAdapter

ADAPTERS: dict[str, type[SourceAdapter]] = {
    "greenhouse": GreenhouseAdapter,
    "lever": LeverAdapter,
    "ashby": AshbyAdapter,
    "workday": WorkdayAdapter,
    "indeed": IndeedAdapter,
    "watchlist_html": WatchlistAdapter,
}


def register(cls: type[SourceAdapter]) -> type[SourceAdapter]:
    ADAPTERS[cls.type] = cls
    return cls
