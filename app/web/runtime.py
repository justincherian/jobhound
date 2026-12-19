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
    registry: Any = None
    _embedder: Any = None

    def __post_init__(self) -> None:
        from app.web.tasks import TaskRegistry

        if self.registry is None:
            self.registry = TaskRegistry()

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

    loop: Any = None  # the app's event loop, captured at startup

    def spawn(self, coro):
        """Background work that outlives the request. Works from async routes (same loop) and from
        sync routes, which FastAPI runs in a worker thread (handed to the app's loop thread-safely)."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and (self.loop is None or loop is self.loop):
            t = loop.create_task(coro)
            self.tasks.add(t)
            t.add_done_callback(self.tasks.discard)
            return t
        if self.loop is None:
            raise RuntimeError("no event loop to run background work on")
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    async def drain_user(self, item_ids: list[int], progress=None, *, full: bool = False):
        from app.llm.queue import drain

        gw = self.gateway()
        try:
            res = await drain(self.settings, self.sm, gw, self.clock, origin="user", item_ids=item_ids,
                              progress=progress)
        finally:
            close = getattr(gw, "aclose", None)
            if close:
                await close()
        return res if full else res.summary()

    def start_llm_task(self, *, kind: str, payload: dict[str, Any], label: str, stage: str,
                       result=None, refresh: bool = False):
        """Queue an LLM item as a user action and drain it in the background with a live task card.
        result(item_result) -> (url, label) for the "Open" button."""
        from app.db import session_scope
        from app.llm import policy
        from app.models import LlmQueue
        from app.pipeline.matching import enqueue

        reg = self.registry
        t = reg.start(kind, label, refresh=refresh)
        with session_scope(self.sm) as s:
            item = enqueue(s, kind, payload, origin="user")
            ids = [item.id] if item else [i.id for i in s.scalars(
                __import__("sqlalchemy").select(LlmQueue).where(LlmQueue.kind == kind, LlmQueue.status == "queued"))
                if i.payload == payload]

        def progress(st: str) -> None:
            reg.stage(t.id, stage if st == "running" else st)

        async def go() -> None:
            try:
                res = await self.drain_user(ids, progress, full=True)
            except Exception as e:  # never leave a card spinning
                reg.finish(t.id, ok=False, message=f"Unexpected error ({type(e).__name__})")
                return
            iid = ids[0] if ids else None
            st = res.item_status.get(iid) if iid else None
            if st == "done":
                url, lbl = (result(res.results.get(iid) or {}) if result else (None, "Open"))
                reg.finish(t.id, ok=True, result_url=url, result_label=lbl)
            elif st == "failed":
                with session_scope(self.sm) as s:
                    err = (s.get(LlmQueue, iid).last_error or "") if iid else ""
                reg.finish(t.id, ok=False, message=friendly_error(err))
            else:  # never sent or stopped: still queued for the daily window
                msg = res.message or policy.MESSAGES.get(res.status, "") or "Not sent"
                reg.finish(t.id, ok=False, stage="waiting",
                           message=f"{msg}. It stays queued and runs in the {self.settings.llm_daily_window.strftime('%H:%M')} window, or press Retry.")

        self.spawn(go())
        t.retry = lambda: self.start_llm_task(kind=kind, payload=payload, label=label, stage=stage,
                                              result=result, refresh=refresh)
        return t


async def _score_items(rt: "Runtime", tid: str, ids: list[int]) -> tuple[int, int, str]:
    """Drain score items one by one so the card can count them. Returns (scored, failed, stop_message)."""
    from app.web.tasks import STAGES  # noqa: F401

    reg = rt.registry
    scored = failed = 0
    reg.stage(tid, "scoring", done=0, total=len(ids))
    for n, iid in enumerate(ids, start=1):
        res = await rt.drain_user([iid], lambda st: reg.stage(tid, "scoring" if st == "running" else st), full=True)
        st = res.item_status.get(iid)
        if st == "done":
            scored += 1
        elif st == "failed":
            failed += 1
        else:
            return scored, failed, res.message or "LLM unavailable"
        reg.stage(tid, "scoring", done=n, total=len(ids))
    return scored, failed, ""


def _start_search_task(self: "Runtime", pids: list[int], label: str, result_url: str):
    """Run profiles (sources done/total), then score their new matches (n of m), with a live card."""
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import LlmQueue
    from app.services import run_profile

    reg = self.registry
    t = reg.start("search", label)

    async def go() -> None:
        try:
            for pid in pids:
                f = self.fetcher()
                try:
                    res = await run_profile(self.settings, self.sm, f, self.embedder(), pid, trigger="manual",
                                            progress=lambda st, d, n: reg.stage(t.id, st, done=d, total=n))
                finally:
                    await f.aclose()
                if res.get("status") == "already_running":
                    reg.finish(t.id, ok=False, message="This search is already running.", result_url=result_url,
                               result_label="See jobs")
                    return
            with session_scope(self.sm) as s:
                ids = [i.id for i in s.scalars(select(LlmQueue).where(LlmQueue.status == "queued",
                                                                      LlmQueue.kind == "score").order_by(LlmQueue.id))
                       if i.payload.get("profile_id") in pids]
                for i in s.scalars(select(LlmQueue).where(LlmQueue.id.in_(ids))):
                    i.origin = "user"
            msg = ""
            if ids:
                scored, failed, stop = await _score_items(self, t.id, ids)
                msg = f"{scored} scored" + (f", {failed} failed" if failed else "") + (
                    f"; the rest wait for the GPU PC ({stop})" if stop else "")
            reg.finish(t.id, ok=True, message=msg or "No new matches to score.", result_url=result_url,
                       result_label="See jobs")
        except Exception as e:
            reg.finish(t.id, ok=False, message=f"Unexpected error ({type(e).__name__})")

    self.spawn(go())
    t.retry = lambda: self.start_search_task(pids, label, result_url)
    return t


def _start_score_task(self: "Runtime", job_id: int, profile_ids: list[int], label: str, result_url: str):
    from app.db import session_scope
    from app.pipeline.matching import enqueue

    reg = self.registry
    t = reg.start("score", label, refresh=True)
    with session_scope(self.sm) as s:
        ids = []
        for pid in profile_ids:
            it = enqueue(s, "score", {"job_id": job_id, "profile_id": pid}, origin="user")
            if it:
                ids.append(it.id)
            else:
                from sqlalchemy import select

                from app.models import LlmQueue

                ids += [i.id for i in s.scalars(select(LlmQueue).where(LlmQueue.kind == "score",
                                                                       LlmQueue.status == "queued"))
                        if i.payload == {"job_id": job_id, "profile_id": pid}]

    async def go() -> None:
        try:
            scored, failed, stop = await _score_items(self, t.id, ids)
            if stop and not scored:
                reg.finish(t.id, ok=False, stage="waiting", message=f"{stop}. It stays queued for the "
                           f"{self.settings.llm_daily_window.strftime('%H:%M')} window, or press Retry.")
            else:
                reg.finish(t.id, ok=failed == 0, message=f"{scored} scored" + (f", {failed} failed" if failed else ""),
                           result_url=result_url, result_label="See score")
        except Exception as e:
            reg.finish(t.id, ok=False, message=f"Unexpected error ({type(e).__name__})")

    self.spawn(go())
    t.retry = lambda: self.start_score_task(job_id, profile_ids, label, result_url)
    return t


def _start_bulk_import_task(self: "Runtime", entries: list[tuple[str, str]]):
    from app.seed import import_companies

    reg = self.registry
    t = reg.start("import", f"Importing {len(entries)} companies")

    async def go() -> None:
        f = self.fetcher()
        try:
            st = await import_companies(self.sm, f, entries,
                                        progress=lambda d, n: reg.stage(t.id, "detecting", done=d, total=n))
            reg.finish(t.id, ok=True, result_url="/companies", result_label="See companies",
                       message=f"{st['resolved']} with a job board, {st['careers_page_only']} watched as careers pages"
                               + (f", {st['failed']} couldn't be checked" if st["failed"] else "")
                               + (f", {st['no_url']} without a URL" if st["no_url"] else ""))
        except Exception as e:
            reg.finish(t.id, ok=False, message=f"Unexpected error ({type(e).__name__})")
        finally:
            await f.aclose()

    self.spawn(go())
    t.retry = lambda: self.start_bulk_import_task(entries)
    return t


Runtime.start_bulk_import_task = _start_bulk_import_task  # type: ignore[attr-defined]
Runtime.start_search_task = _start_search_task  # type: ignore[attr-defined]
Runtime.start_score_task = _start_score_task  # type: ignore[attr-defined]


def friendly_error(err: str) -> str:
    if err.startswith("parse:"):
        return "The model's answer couldn't be read (twice). Press Retry."
    if err.startswith("http:"):
        return f"The LLM server returned an error ({err[5:]}). Press Retry."
    return {"no_master": "Confirm the resume first.", "missing_job": "That job no longer exists.",
            "bad_resume_version": "That tailored version belongs to another resume.",
            "no_resume": "No confirmed resume for this search."}.get(err, err or "Failed")
