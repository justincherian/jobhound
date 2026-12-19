"""Time helpers. DB stores naive UTC datetimes; local day math uses the configured tz."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def to_local(ts_utc_naive: dt.datetime, tz: ZoneInfo) -> dt.datetime:
    return ts_utc_naive.replace(tzinfo=dt.timezone.utc).astimezone(tz)


def local_day_bounds_utc(ts_utc_naive: dt.datetime, tz: ZoneInfo) -> tuple[dt.datetime, dt.datetime]:
    """UTC-naive [start, end) of the local calendar day containing ts."""
    local = to_local(ts_utc_naive, tz)
    start_local = dt.datetime.combine(local.date(), dt.time(0), tzinfo=tz)
    end_local = dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time(0), tzinfo=tz)
    return (
        start_local.astimezone(dt.timezone.utc).replace(tzinfo=None),
        end_local.astimezone(dt.timezone.utc).replace(tzinfo=None),
    )
