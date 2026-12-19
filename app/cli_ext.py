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


# ------------------------------------------------------------------ seed / stats / detect (P8)
def _seed_in(p: argparse.ArgumentParser) -> None:
    p.add_argument("path")


@register("import-seed", "load profiles, excluded companies and the watchlist from a YAML seed file", _seed_in)
def cmd_import_seed(args: argparse.Namespace, settings: Settings) -> int:
    from pathlib import Path

    from app.seed import import_seed

    sm = _runtime(settings)
    emit(import_seed(settings, sm, Path(args.path).read_text()), args.summary_json)
    return 0


@register("export-seed", "print the current profiles, exclusions and watchlist as a YAML seed")
def cmd_export_seed(args: argparse.Namespace, settings: Settings) -> int:
    import json

    from app.seed import dump, export_seed

    data = export_seed(settings, _runtime(settings))
    print(json.dumps(data, sort_keys=True) if args.summary_json else dump(data), end="" if not args.summary_json else "\n")
    return 0


def _stats_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--since", required=True, help="YYYY-MM-DD (local date)")


@register("stats", "counts and timings since a date (SPEC §16 fields)", _stats_args)
def cmd_stats(args: argparse.Namespace, settings: Settings) -> int:
    import datetime as dt

    from app.stats import stats

    local = dt.datetime.combine(dt.date.fromisoformat(args.since), dt.time(0), tzinfo=settings.tz)
    since = local.astimezone(dt.timezone.utc).replace(tzinfo=None)
    emit(stats(_runtime(settings), since), args.summary_json)
    return 0


def _detect_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--all", action="store_true", help="re-detect companies that already have an ATS")


@register("detect-ats", "auto-detect the ATS of watchlist companies (fetches careers pages: CT 110 only)", _detect_args)
def cmd_detect(args: argparse.Namespace, settings: Settings) -> int:
    from app.fetch.fetcher import Fetcher
    from app.seed import detect_watchlist

    sm = _runtime(settings)

    async def go():
        async with Fetcher(settings, sm) as f:
            return await detect_watchlist(sm, f, only_unresolved=not args.all)

    emit(asyncio.run(go()), args.summary_json)
    return 0


# ------------------------------------------------------------------ fixtures (P9, used in §15 D4)
def _rec_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("source", choices=sorted(__import__("app.sources", fromlist=["x"]).ADAPTERS))
    p.add_argument("--param", action="append", default=[], metavar="KEY=VALUE",
                   help="adapter params, e.g. slug=acme, host=x.wd1.myworkdayjobs.com, site=External, "
                        "careers_url=https://..., queries=lidar")
    p.add_argument("--max-requests", type=int, default=5)


@register("record-fixtures", "save live responses for one source inside this CT (<= 5 requests by default)", _rec_args)
def cmd_record(args: argparse.Namespace, settings: Settings) -> int:
    from app.fixtures_tool import record

    params: dict[str, Any] = {}
    for kv in args.param:
        k, _, v = kv.partition("=")
        params[k] = [x for x in v.split(";") if x] if k in ("queries", "locations") else v
    sm = _runtime(settings)
    emit(asyncio.run(record(settings, sm, args.source, params, cap=args.max_requests)), args.summary_json)
    return 0


def _diff_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("source", choices=sorted(__import__("app.sources", fromlist=["x"]).ADAPTERS))


@register("fixture-diff", "compare recorded response shapes with the synthetic fixtures (field paths only)", _diff_args)
def cmd_diff(args: argparse.Namespace, settings: Settings) -> int:
    from app.fixtures_tool import diff

    res = diff(settings, args.source)
    emit(res, args.summary_json)
    return 0 if not res.get("differs") else 3


# ------------------------------------------------------------------ rematch
@register("rematch", "re-apply every profile's filters to the stored jobs (no network, no LLM)")
def cmd_rematch(args: argparse.Namespace, settings: Settings) -> int:
    from sqlalchemy import select

    from app.db import session_scope
    from app.embed.local import get_embedder
    from app.fetch.clock import RealClock
    from app.models import SearchProfile
    from app.pipeline.matching import match_profile

    sm = _runtime(settings)
    with session_scope(sm) as s:
        pids = [p.id for p in s.scalars(select(SearchProfile))]
    out = {}
    for pid in pids:
        st = match_profile(sm, settings, get_embedder(settings), pid, now=RealClock().now())
        out[pid] = {"passed_filters": st.passed_filters, "queued_for_llm": st.queued_for_llm, "cancelled": st.cancelled}
    emit({"profiles": out}, args.summary_json)
    return 0


# ------------------------------------------------------------------ bulk company import
def _ic_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("path", help="text file: one per line, 'Company | https://careers-url' or just a URL")


@register("import-companies", "add many companies to the watchlist and detect their job boards", _ic_args)
def cmd_import_companies(args: argparse.Namespace, settings: Settings) -> int:
    from pathlib import Path

    from app.fetch.fetcher import Fetcher
    from app.seed import import_companies, parse_bulk

    sm = _runtime(settings)
    entries = parse_bulk(Path(args.path).read_text())

    async def go():
        async with Fetcher(settings, sm) as f:
            return await import_companies(sm, f, entries)

    emit({"entries": len(entries), **asyncio.run(go())}, args.summary_json)
    return 0
