"""When may JobHound send LLM work? (SPEC §1 "Offline/deferred handling")

- Local quiet hours 00:00-05:30: never (nothing is sent, not even a click).
- Gateway says game mode or quiet hours: never; show "LLM unavailable (gaming / quiet hours), queued".
- Gateway unreachable: no.
- Host asleep: automatic work may wake it at most LLM_MAX_AUTO_WAKES_PER_DAY times per local day,
  otherwise it queues silently; clicked actions always may ("waking the GPU PC, ~30 s").
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, in_quiet_hours
from app.db import session_scope
from app.llm.gateway import GatewayHealth
from app.models import WakeEvent
from app.timeutil import local_day_bounds_utc, to_local


@dataclass
class Decision:
    allowed: bool
    reason: str  # ok|ok_wake|quiet_hours|gaming|gateway_unreachable|wake_budget_spent
    message: str
    will_wake: bool = False


MESSAGES = {
    "ok": "LLM available",
    "ok_wake": "Waking the GPU PC, ~30 s",
    "quiet_hours": "LLM unavailable (gaming / quiet hours), queued",
    "gaming": "LLM unavailable (gaming / quiet hours), queued",
    "gateway_unreachable": "LLM gateway unreachable, queued",
    "wake_budget_spent": "",  # queue silently
}


def local_quiet_now(settings: Settings, now_utc) -> bool:
    return in_quiet_hours(to_local(now_utc, settings.tz).time())


def auto_wakes_today(sm: sessionmaker[Session], settings: Settings, now_utc) -> int:
    start, end = local_day_bounds_utc(now_utc, settings.tz)
    with session_scope(sm) as s:
        return int(s.scalar(select(func.count(WakeEvent.id)).where(
            WakeEvent.origin == "auto", WakeEvent.ts >= start, WakeEvent.ts < end)) or 0)


def decide(settings: Settings, sm: sessionmaker[Session], health: GatewayHealth | None, *, origin: str,
           now_utc) -> Decision:
    def d(allowed: bool, reason: str, wake: bool = False) -> Decision:
        return Decision(allowed, reason, MESSAGES[reason], wake)

    if local_quiet_now(settings, now_utc):
        return d(False, "quiet_hours")
    if health is None or not health.reachable:
        return d(False, "gateway_unreachable")
    if health.quiet_hours:
        return d(False, "quiet_hours")
    if health.gaming:
        return d(False, "gaming")
    asleep = not (health.host_awake and health.model_up)
    if not asleep:
        return d(True, "ok")
    if origin == "user":
        return d(True, "ok_wake", True)
    if auto_wakes_today(sm, settings, now_utc) >= settings.llm_max_auto_wakes_per_day:
        return d(False, "wake_budget_spent")
    return d(True, "ok_wake", True)


def record_wake(sm: sessionmaker[Session], origin: str, now_utc) -> None:
    with session_scope(sm) as s:
        s.add(WakeEvent(origin=origin, ts=now_utc))
