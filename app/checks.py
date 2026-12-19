"""`jobhound check`: config, DB, gateway health, embedder, soffice.

Gateway and embedder checks are filled in by later phases via CHECKS.
"""

from __future__ import annotations

import shutil
import tempfile
from typing import Any, Callable

from app.config import Settings

CheckFn = Callable[[Settings], dict[str, Any]]
CHECKS: dict[str, CheckFn] = {}


def check(name: str):
    def deco(fn: CheckFn) -> CheckFn:
        CHECKS[name] = fn
        return fn

    return deco


@check("config")
def _config(s: Settings) -> dict[str, Any]:
    placeholders = [n for n, v in (("CONTACT_EMAIL", s.contact_email), ("CURRENT_EMPLOYER", s.current_employer)) if v.startswith("<")]
    return {
        "ok": not placeholders,
        "placeholders_unset": placeholders,
        "llm_api_key_set": bool(s.llm_api_key.get_secret_value()),
        "scraping_enabled": s.scraping_enabled,
        "smtp_configured": s.smtp_configured,
        "job_api_keys": {"adzuna": bool(s.adzuna_app_id and s.adzuna_app_key.get_secret_value()),
                         "careeronestop": bool(s.careeronestop_user_id.get_secret_value()
                                               and s.careeronestop_token.get_secret_value()),
                         "usajobs": bool(s.usajobs_api_key.get_secret_value())},
    }


@check("data_dir")
def _data_dir(s: Settings) -> dict[str, Any]:
    try:
        s.ensure_dirs()
        with tempfile.NamedTemporaryFile(dir=s.data_dir):
            pass
        return {"ok": True}
    except OSError as e:
        return {"ok": False, "error_class": type(e).__name__}


@check("db")
def _db(s: Settings) -> dict[str, Any]:
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    from app.db import alembic_config, make_engine

    try:
        engine = make_engine(s)
        with engine.connect() as c:
            cur = MigrationContext.configure(c).get_current_revision()
        head = ScriptDirectory.from_config(alembic_config(s)).get_current_head()
        engine.dispose()
        return {"ok": cur == head, "revision": cur, "head": head}
    except Exception as e:
        return {"ok": False, "error_class": type(e).__name__}


@check("soffice")
def _soffice(s: Settings) -> dict[str, Any]:
    found = shutil.which("soffice") or shutil.which("libreoffice")
    return {"ok": bool(found), "pdftoppm": bool(shutil.which("pdftoppm"))}


def run_checks(settings: Settings, only: list[str] | None = None) -> dict[str, Any]:
    # Late-registered checks (gateway, embedder) live in their own modules.
    for mod in ("app.llm.health_check", "app.embed.check"):
        try:
            __import__(mod)
        except ModuleNotFoundError as e:
            if e.name != mod:
                raise
    results: dict[str, Any] = {}
    for name, fn in CHECKS.items():
        if only and name not in only:
            continue
        try:
            results[name] = fn(settings)
        except Exception as e:  # never leak details
            results[name] = {"ok": False, "error_class": type(e).__name__}
    results["ok"] = all(r.get("ok") for r in results.values() if isinstance(r, dict))
    return results
