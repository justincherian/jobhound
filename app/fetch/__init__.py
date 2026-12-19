"""Politeness layer. Adapters get a Fetcher and call `await fetcher.get(url, kind=...)`."""

from app.fetch.errors import (  # noqa: F401
    Blocked,
    BudgetExhausted,
    DomainDisabled,
    DomainForbidden,
    DomainPaused,
    FetchError,
    FetchRefused,
    RobotsDisallowed,
    ScrapingDisabled,
)
