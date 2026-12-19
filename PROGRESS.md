# PROGRESS (claude-build)

One entry per phase (SPEC §12). Newest last.

## P0 Setup (2026-12-19)
- Branch `claude-build` from `main` @ 3efa0f3.
- uv 0.13.12 (sha256-verified, user space), Python 3.11.2, `pyproject.toml` + `uv.lock`, pytest marker `system`, asyncio auto mode.
- `tests/conftest.py`: autouse network guard (non-loopback connects raise).
- `uv run pytest`: 0 collected (exit 5, accepted for P0).

## P1 Skeleton (2026-12-19)
- `app/config.py` (pydantic-settings, quiet-hours and §4-downward validation), `app/db.py` (SQLite WAL, Alembic), `app/models.py` (§3 + operational tables), migration `0001` (18 tables).
- FastAPI app factory with `/health`, base template, dashboard placeholder, vendored HTMX, CSS.
- CLI: `serve`, `migrate`, `check` working; `run-profile`, `score-now`, `record-fixtures`, `fixture-diff` stubbed. All take `--summary-json`.
- `deploy/jobhound.service` (§2 hardening), `deploy/jobhound.env.example`, `deploy/install.sh` skeleton.
- Acceptance: `jobhound migrate` twice → `0001` both times (idempotent); `jobhound serve --host 127.0.0.1` → `/health` 200 (checked with curl, then stopped).
- `uv run pytest`: 12 passed.
