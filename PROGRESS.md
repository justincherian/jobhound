# PROGRESS (claude-build)

One entry per phase (SPEC §12). Newest last.

## P0 Setup (2026-12-19)
- Branch `claude-build` from `main` @ 3efa0f3.
- uv 0.13.12 (sha256-verified, user space), Python 3.11.2, `pyproject.toml` + `uv.lock`, pytest marker `system`, asyncio auto mode.
- `tests/conftest.py`: autouse network guard (non-loopback connects raise).
- `uv run pytest`: 0 collected (exit 5, accepted for P0).
