import datetime as dt
import json

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import inspect

from app.config import Settings


def test_health_200(migrated):
    from app.main import create_app

    with TestClient(create_app(migrated)) as c:
        r = c.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["db"] is True


def test_dashboard_renders(migrated):
    from app.main import create_app

    with TestClient(create_app(migrated)) as c:
        r = c.get("/")
        assert r.status_code == 200
        assert "JobHound" in r.text
        assert c.get("/static/htmx.min.js").status_code == 200


def test_migrate_idempotent(settings):
    from app.db import make_engine, migrate

    first = migrate(settings)
    eng = make_engine(settings)
    schema1 = {t: [c["name"] for c in inspect(eng).get_columns(t)] for t in inspect(eng).get_table_names()}
    eng.dispose()
    second = migrate(settings)
    eng = make_engine(settings)
    schema2 = {t: [c["name"] for c in inspect(eng).get_columns(t)] for t in inspect(eng).get_table_names()}
    eng.dispose()
    assert first["revision_before"] is None
    assert first["revision_after"] == second["revision_before"] == second["revision_after"]
    assert schema1 == schema2
    for t in ("job", "source", "match", "fetch_log", "llm_queue", "domain_state"):
        assert t in schema1


def test_models_match_migrations(migrated):
    """Autogenerate against the migrated DB finds no differences."""
    from alembic.autogenerate import compare_metadata
    from alembic.runtime.migration import MigrationContext

    from app.db import make_engine
    from app.models import Base

    eng = make_engine(migrated)
    with eng.connect() as c:
        diff = compare_metadata(MigrationContext.configure(c), Base.metadata)
    eng.dispose()
    assert diff == []


@pytest.mark.parametrize("window", ["00:00", "02:00", "05:29"])
def test_llm_window_in_quiet_hours_rejected(window, tmp_path):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, jobhound_data_dir=tmp_path, llm_daily_window=window)


def test_llm_window_default_ok(tmp_path):
    s = Settings(_env_file=None, jobhound_data_dir=tmp_path)
    assert s.llm_daily_window == dt.time(7, 20)


def test_llm_timeout_floor(tmp_path):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, jobhound_data_dir=tmp_path, llm_timeout_s=30)


def test_secret_not_in_repr(tmp_path):
    s = Settings(_env_file=None, jobhound_data_dir=tmp_path, llm_api_key="sk-supersecret")
    assert "supersecret" not in repr(s)


def test_cli_migrate_and_check_summary_json(settings, monkeypatch, capsys):
    from app import cli, config

    monkeypatch.setenv("JOBHOUND_CHECK_SKIP_EMBED", "1")
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    assert cli.main(["migrate", "--summary-json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["tables"] >= 15
    cli.main(["check", "--summary-json"])
    chk = json.loads(capsys.readouterr().out)
    assert chk["db"]["ok"] is True
    assert chk["config"]["ok"] is True


def test_cli_stub_commands_exist(capsys):
    from app import cli

    p = cli.build_parser()
    names = set(p._subparsers._group_actions[0].choices)
    assert {"serve", "migrate", "check", "run-profile", "score-now", "record-fixtures", "fixture-diff"} <= names
