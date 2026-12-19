"""Per-domain circuit breaker, persisted in domain_state (SPEC §4).

2 consecutive blocks -> pause the domain 24 h.
3 pauses within 7 days -> disable the domain and every source on it, and alert.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.db import session_scope
from app.fetch import limits as L
from app.fetch.errors import DomainDisabled, DomainPaused
from app.models import DomainState, Notification, Source


class Breaker:
    def __init__(self, sm: sessionmaker[Session], clock) -> None:
        self.sm = sm
        self.clock = clock

    def _state(self, s: Session, domain: str) -> DomainState:
        st = s.get(DomainState, domain)
        if st is None:
            st = DomainState(domain=domain, consecutive_blocks=0, pause_history=[], disabled=False)
            s.add(st)
            s.flush()
        return st

    def check(self, domain: str) -> None:
        with session_scope(self.sm) as s:
            st = s.get(DomainState, domain)
            if st is None:
                return
            if st.disabled:
                raise DomainDisabled(domain)
            if st.paused_until and st.paused_until > self.clock.now():
                raise DomainPaused(domain, f"until={st.paused_until.isoformat()}")

    def record_success(self, domain: str) -> None:
        with session_scope(self.sm) as s:
            st = s.get(DomainState, domain)
            if st and st.consecutive_blocks:
                st.consecutive_blocks = 0

    def record_block(self, domain: str) -> str:
        """Returns 'counted', 'paused' or 'disabled'."""
        now = self.clock.now()
        with session_scope(self.sm) as s:
            st = self._state(s, domain)
            st.consecutive_blocks = (st.consecutive_blocks or 0) + 1
            if st.consecutive_blocks < L.BREAKER_CONSECUTIVE_BLOCKS:
                return "counted"
            st.consecutive_blocks = 0
            st.paused_until = now + L.BREAKER_PAUSE
            cutoff = now - L.BREAKER_PAUSE_WINDOW
            history = [h for h in (st.pause_history or []) if dt.datetime.fromisoformat(h) > cutoff]
            history.append(now.isoformat())
            st.pause_history = history
            sources = s.scalars(select(Source).where(Source.domain == domain)).all()
            if len(history) >= L.BREAKER_PAUSES_TO_DISABLE:
                st.disabled = True
                for src in sources:
                    src.enabled = False
                    src.status = "disabled_blocked"
                s.add(
                    Notification(
                        kind="source_disabled",
                        payload={"domain": domain, "pauses_7d": len(history), "sources": [x.id for x in sources]},
                        created_at=now,
                    )
                )
                return "disabled"
            for src in sources:
                src.paused_until = st.paused_until
                src.status = "paused"
            s.add(Notification(kind="domain_paused", payload={"domain": domain, "until": st.paused_until.isoformat()}, created_at=now))
            return "paused"

    def reset(self, domain: str) -> None:
        """User turned the domain back on (UI)."""
        with session_scope(self.sm) as s:
            st = s.get(DomainState, domain)
            if st:
                st.disabled = False
                st.paused_until = None
                st.consecutive_blocks = 0
                st.pause_history = []
