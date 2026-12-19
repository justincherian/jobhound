"""Notifier interface (SPEC §9): in-app always; email pluggable."""

from __future__ import annotations

from typing import Any, Protocol

from sqlalchemy.orm import Session

from app.models import Notification
from app.timeutil import utcnow


class Notifier(Protocol):
    name: str

    @property
    def enabled(self) -> bool: ...

    def send(self, subject: str, text: str, html: str | None = None) -> None: ...


def notify(s: Session, kind: str, payload: dict[str, Any] | None = None, now=None) -> Notification:
    n = Notification(kind=kind, payload=payload or {}, read=False, created_at=now or utcnow())
    s.add(n)
    s.flush()
    return n
