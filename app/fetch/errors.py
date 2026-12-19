"""Reasons fetch.get() refuses or fails. Messages carry domains and codes only."""

from __future__ import annotations


class FetchRefused(Exception):
    """No request was sent (policy)."""

    reason = "refused"

    def __init__(self, domain: str, detail: str = "") -> None:
        self.domain = domain
        self.detail = detail
        super().__init__(f"{self.reason}: {domain} {detail}".strip())


class ScrapingDisabled(FetchRefused):
    reason = "scraping_disabled"


class DomainForbidden(FetchRefused):
    reason = "domain_forbidden"


class DomainPaused(FetchRefused):
    reason = "domain_paused"


class DomainDisabled(FetchRefused):
    reason = "domain_disabled"


class BudgetExhausted(FetchRefused):
    reason = "budget_exhausted"


class RobotsDisallowed(FetchRefused):
    reason = "robots_disallowed"


class Blocked(Exception):
    """The site answered with a block (403/429/503, captcha, login/challenge redirect)."""

    def __init__(self, domain: str, status: int, kind: str) -> None:
        self.domain = domain
        self.status = status
        self.kind = kind  # status|captcha|login_redirect|retry_after_too_long
        super().__init__(f"blocked: {domain} status={status} kind={kind}")


class FetchError(Exception):
    """Transport failure or unexpected status (not a block)."""

    def __init__(self, domain: str, status: int, error_class: str) -> None:
        self.domain = domain
        self.status = status
        self.error_class = error_class
        super().__init__(f"fetch_error: {domain} status={status} {error_class}")
