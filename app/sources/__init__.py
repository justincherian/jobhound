"""Source adapters. ADAPTERS maps source.type -> adapter class."""

from __future__ import annotations

from app.sources.ashby import AshbyAdapter
from app.sources.base import RawJob, SourceAdapter  # noqa: F401
from app.sources.greenhouse import GreenhouseAdapter
from app.sources.lever import LeverAdapter
from app.sources.indeed import IndeedAdapter
from app.sources.watchlist import WatchlistAdapter
from app.sources.workday import WorkdayAdapter
from app.sources.job_apis import AdzunaAdapter, CareerOneStopAdapter, USAJobsAdapter
from app.sources.more_ats import BambooHRAdapter, RecruiteeAdapter, SmartRecruitersAdapter, WorkableAdapter

ADAPTERS: dict[str, type[SourceAdapter]] = {
    "greenhouse": GreenhouseAdapter,
    "lever": LeverAdapter,
    "ashby": AshbyAdapter,
    "workday": WorkdayAdapter,
    "indeed": IndeedAdapter,
    "watchlist_html": WatchlistAdapter,
    "smartrecruiters": SmartRecruitersAdapter,
    "workable": WorkableAdapter,
    "recruitee": RecruiteeAdapter,
    "bamboohr": BambooHRAdapter,
    "adzuna": AdzunaAdapter,
    "careeronestop": CareerOneStopAdapter,
    "usajobs": USAJobsAdapter,
}
JOB_API_TYPES = ("adzuna", "careeronestop", "usajobs")
AGGREGATOR_SOURCE_TYPES = ("indeed",) + JOB_API_TYPES


def register(cls: type[SourceAdapter]) -> type[SourceAdapter]:
    ADAPTERS[cls.type] = cls
    return cls
