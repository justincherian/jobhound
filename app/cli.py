"""`jobhound` CLI (SPEC §2).

Every command takes --summary-json. Summaries contain only counts, status
codes, domains, durations, error classes and field paths: never posting
text, resume content or secrets (§0 rule 5).
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from typing import Any, Callable

from app.config import Settings, get_settings


def emit(summary: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(summary, sort_keys=True, default=str))
    else:
        for k, v in summary.items():
            print(f"{k}: {v}")


# ----------------------------------------------------------------- commands
def cmd_migrate(args: argparse.Namespace, settings: Settings) -> int:
    from app.db import migrate

    t0 = time.monotonic()
    res = migrate(settings)
    res["duration_s"] = round(time.monotonic() - t0, 3)
    emit(res, args.summary_json)
    return 0


def cmd_serve(args: argparse.Namespace, settings: Settings) -> int:
    import uvicorn

    from app.db import migrate
    from app.main import create_app

    migrate(settings)
    app = create_app(settings, start_scheduler=True)
    uvicorn.run(app, host=args.host or settings.bind_host, port=args.port or settings.bind_port, log_level="info")
    return 0


def cmd_check(args: argparse.Namespace, settings: Settings) -> int:
    from app.checks import run_checks

    summary = run_checks(settings)
    emit(summary, args.summary_json)
    return 0 if summary["ok"] else 1


def _not_yet(name: str) -> Callable[[argparse.Namespace, Settings], int]:
    def _f(args: argparse.Namespace, settings: Settings) -> int:
        emit({"command": name, "status": "not_implemented"}, args.summary_json)
        return 2

    return _f


COMMANDS: dict[str, tuple[Callable[[argparse.Namespace, Settings], int], Callable[[argparse.ArgumentParser], None] | None, str]] = {}


def register(name: str, help_: str, configure: Callable[[argparse.ArgumentParser], None] | None = None):
    def deco(fn):
        COMMANDS[name] = (fn, configure, help_)
        return fn

    return deco


def _serve_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)


register("serve", "run the web app and scheduler", _serve_args)(cmd_serve)
register("migrate", "upgrade the database to the latest schema (idempotent)")(cmd_migrate)
register("check", "check config, DB, gateway, embedder, soffice")(cmd_check)


def _load_extensions() -> None:
    """Import modules that register further commands (added phase by phase)."""
    import importlib

    for mod in ("app.cli_ext",):
        try:
            importlib.import_module(mod)
        except ModuleNotFoundError as e:
            if e.name != mod:
                raise


def build_parser() -> argparse.ArgumentParser:
    _load_extensions()
    for name in ("run-profile", "score-now", "record-fixtures", "fixture-diff"):
        COMMANDS.setdefault(name, (_not_yet(name), None, "(not implemented yet)"))
    parser = argparse.ArgumentParser(prog="jobhound", description="Local job scraper, matcher and application assistant")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, (fn, configure, help_) in sorted(COMMANDS.items()):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--summary-json", action="store_true", help="print only a JSON summary (counts, codes, domains)")
        if configure:
            configure(p)
        p.set_defaults(_fn=fn)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = get_settings()
    try:
        return int(args._fn(args, settings) or 0)
    except KeyboardInterrupt:  # pragma: no cover
        return 130
    except Exception as e:  # summary only: error class, never content
        emit({"command": args.command, "status": "error", "error_class": type(e).__name__}, args.summary_json)
        if not args.summary_json:
            raise
        return 1


def which(binary: str) -> bool:
    return shutil.which(binary) is not None


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
