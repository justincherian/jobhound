"""Daily request budget per domain, counted from fetch_log (SPEC §4).

Counts network requests (not cache hits, not robots skips) since local midnight.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import session_scope
from app.fetch.errors import BudgetExhausted
from app.models import FetchLog
from app.timeutil import local_day_bounds_utc


class Budget:
    def __init__(self, settings: Settings, sm: sessionmaker[Session], clock) -> None:
        self.settings = settings
        self.sm = sm
        self.clock = clock

    def used_today(self, domain: str) -> int:
        start, end = local_day_bounds_utc(self.clock.now(), self.settings.tz)
        with session_scope(self.sm) as s:
            return int(
                s.scalar(
                    select(func.count(FetchLog.id)).where(
                        FetchLog.domain == domain,
                        FetchLog.from_cache.is_(False),
                        FetchLog.status_code >= 0,
                        FetchLog.ts >= start,
                        FetchLog.ts < end,
                    )
                )
                or 0
            )

    def limit(self, kind: str) -> int:
        return self.settings.budget_for(kind)

    def check(self, domain: str, kind: str) -> None:
        used = self.used_today(domain)
        if used >= self.limit(kind):
            raise BudgetExhausted(domain, f"used={used} limit={self.limit(kind)}")

    def usage_by_domain(self) -> dict[str, int]:
        start, end = local_day_bounds_utc(self.clock.now(), self.settings.tz)
        with session_scope(self.sm) as s:
            rows = s.execute(
                select(FetchLog.domain, func.count(FetchLog.id))
                .where(FetchLog.from_cache.is_(False), FetchLog.status_code >= 0, FetchLog.ts >= start, FetchLog.ts < end)
                .group_by(FetchLog.domain)
            ).all()
        return {d: int(n) for d, n in rows}
