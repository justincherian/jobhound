# DECISIONS (claude-build)

Where SPEC.md was ambiguous, the simpler option was picked and written down here (SPEC preamble).

## P0
- **uv in CT 102 (user space).** CT 102 had no uv and no pip. Installed uv **0.13.12** (newest release ≥ 14 days old on 2026-12-19) from the astral-sh GitHub release tarball, sha256 `0bc2e0afabc7791518b20545e54bc5dec8c401b4063ce4b5060133a73210f8ee` verified against the release's `.sha256`, into `~/.local/bin`. Undo: `rm ~/.local/bin/uv ~/.local/bin/uvx`.
- **Python:** system `/usr/bin/python3` 3.11.2 (same minor as Debian 12 in the deploy CT); `tool.uv.python-preference = "system"`.
- **Package name** `app` (SPEC §2 layout), installed as the `jobhound` distribution with a `jobhound` console script.
- **P0 acceptance "pytest runs (0 tests)":** pytest exits 5 ("no tests collected") at P0; that counts as passing for P0 only.
- **Network guard:** `tests/conftest.py` makes every non-loopback socket connect raise, so a test that accidentally reaches the network fails rather than fetching.

## P1
- **CLI uses stdlib `argparse`** (no extra dependency). Commands register in `app/cli.py`; later phases add theirs in `app/cli_ext.py`. Unimplemented commands exit 2 with `{"status": "not_implemented"}`. On error, `--summary-json` prints only the error class.
- **`serve` runs `migrate` first** (idempotent), so a fresh install or an upgrade needs no separate step.
- **Settings names:** the time zone is `LOCAL_TZ` (not `TZ`, which would clash with the process env); bind address `BIND_HOST`/`BIND_PORT` (default `0.0.0.0:8085`).
- **Startup validation:** `LLM_DAILY_WINDOW` inside 00:00-05:30 and `LLM_TIMEOUT_S` < 300 fail at startup. Politeness overrides (`BUDGET_*_PER_DAY`, `GLOBAL_CONCURRENCY`, `CACHE_TTL_HOURS`) may only tighten §4; a looser value fails startup instead of being clamped silently.
- **Datetimes** are stored as naive UTC; "today" for budgets and active days is the local (America/Los_Angeles) calendar day.
- **Extra tables beyond §3:** `domain_state` (breaker), `app_setting` (kill switch, toggles), `run_log` (stats), `llm_queue`, `llm_call` (§13 log), `wake_event` (auto-wake budget). Extra columns: `source.domain`, `source.run_count`, `job.flags`, `job.data_source_type`, `job_source.last_seen_run`, `match.passed_filters`/`filter_notes`, `resume.enabled`/`status`, `search_profile.temporary`.
- **HTMX 2.0.4 vendored** in `app/web/static/` (LAN only, no CDN at runtime).
- **systemd unit** sets `HOME=/var/lib/jobhound/home` so LibreOffice gets a writable profile dir under the state dir (§2).
