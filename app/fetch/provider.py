"""Escape hatch (SPEC §4): a paid scraping API could replace the direct fetcher for
aggregators later. Interface only; no provider is implemented."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ScrapeProvider(Protocol):
    name: str

    async def fetch(self, url: str, *, params: dict[str, Any] | None = None) -> bytes:
        """Return the response body for url. Must stay within the §4 budgets."""
        ...
