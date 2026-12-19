"""Long-lived objects the web app needs. Tests inject fakes (clock, embedder, gateway)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Callable

from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.fetch.clock import RealClock


@dataclass
class Runtime:
    settings: Settings
    sm: sessionmaker[Session]
    clock: Any = field(default_factory=RealClock)
    embedder_factory: Callable[[], Any] | None = None
    gateway_factory: Callable[[], Any] | None = None
    fetcher_factory: Callable[[], Any] | None = None
    tasks: set[asyncio.Task] = field(default_factory=set)
    _embedder: Any = None

    def embedder(self):
        if self._embedder is None:
            if self.embedder_factory:
                self._embedder = self.embedder_factory()
            else:
                from app.embed.local import get_embedder

                self._embedder = get_embedder(self.settings)
        return self._embedder

    def gateway(self):
        if self.gateway_factory:
            return self.gateway_factory()
        from app.llm.gateway import Gateway

        return Gateway(self.settings, clock=self.clock)

    def fetcher(self):
        if self.fetcher_factory:
            return self.fetcher_factory()
        from app.fetch.fetcher import Fetcher

        return Fetcher(self.settings, self.sm, clock=self.clock)

    def spawn(self, coro) -> asyncio.Task:
        """Background work (a scrape) that outlives the request; kept referenced until done."""
        t = asyncio.get_running_loop().create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        return t

    async def drain_user(self, item_ids: list[int]) -> dict[str, Any]:
        from app.llm.queue import drain

        gw = self.gateway()
        try:
            res = await drain(self.settings, self.sm, gw, self.clock, origin="user", item_ids=item_ids)
        finally:
            close = getattr(gw, "aclose", None)
            if close:
                await close()
        return res.summary()
