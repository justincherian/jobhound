"""CLI commands added after P1 (registered into app.cli.COMMANDS)."""

from __future__ import annotations

import argparse
import asyncio
from typing import Any

from app.cli import emit, register
from app.config import Settings


def _runtime(settings: Settings):
    from app.db import make_engine, make_sessionmaker, migrate

    migrate(settings)
    return make_sessionmaker(make_engine(settings))


# ------------------------------------------------------------------ run-profile
def _rp_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("profile_id", type=int)
    p.add_argument("--sources", default=None, help="comma-separated source types to limit the run (e.g. greenhouse)")


@register("run-profile", "scrape all enabled sources for one profile (obeys budgets and cache)", _rp_args)
def cmd_run_profile(args: argparse.Namespace, settings: Settings) -> int:
    from app.embed.local import get_embedder
    from app.fetch.fetcher import Fetcher
    from app.services import run_profile

    sm = _runtime(settings)

    async def go() -> dict[str, Any]:
        async with Fetcher(settings, sm) as f:
            types = tuple(args.sources.split(",")) if args.sources else None
            return await run_profile(settings, sm, f, get_embedder(settings), args.profile_id, trigger="manual",
                                     source_types=types)

    emit(asyncio.run(go()), args.summary_json)
    return 0


# ------------------------------------------------------------------ score-now
def _sn_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--jobs", default=None, help="comma-separated job ids (default: everything queued)")
    p.add_argument("--profile", type=int, default=None)
    p.add_argument("--limit", type=int, default=None)


@register("score-now", "score queued jobs now (a user action: may wake the GPU PC)", _sn_args)
def cmd_score_now(args: argparse.Namespace, settings: Settings) -> int:
    from app.fetch.clock import RealClock
    from app.llm.gateway import Gateway
    from app.services import score_now

    sm = _runtime(settings)

    async def go() -> dict[str, Any]:
        gw = Gateway(settings, clock=RealClock())
        try:
            jobs = [int(x) for x in args.jobs.split(",")] if args.jobs else None
            return await score_now(settings, sm, gw, RealClock(), job_ids=jobs, profile_id=args.profile,
                                   limit=args.limit)
        finally:
            await gw.aclose()

    emit(asyncio.run(go()), args.summary_json)
    return 0
