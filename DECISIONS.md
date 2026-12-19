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
- **`alembic.ini`** (fixed in P2): `alembic init` had left one pointing at a scratch path. It's now a repo-relative dev convenience (`script_location = %(here)s/migrations`, URL from `ALEMBIC_URL`); the app never reads it.

## P2 (politeness layer, §4)
- **Block episodes.** 403, a captcha/challenge body or a login/challenge redirect is a block with no retry. 429/503 are retried after `Retry-After`, or 60 s → 5 min → 30 min when it's missing, up to 3 retries. If the episode still ends blocked, it counts as **one** block for the breaker. This makes the §4 backoff reachable; counting every 429 separately would open the breaker before the 5-min step. Every retry is a real request and counts against the daily budget.
- **Retry-After longer than 30 min** (the longest backoff) isn't waited out: the episode ends as a block (`retry_after_too_long`), so one run never parks for hours.
- **Backoff is a per-domain cooldown** enforced under the domain lock, so no other request to that domain goes out during it.
- **Captcha markers are checked in non-JSON bodies only.** Challenge pages are HTML; a JSON ATS payload whose posting mentions "captcha" must not trip the breaker.
- **Redirects are followed by hand** (max 5): a target that looks like login/sign-in/auth/SSO/challenge/captcha/checkpoint is a block. Every hop is a budgeted, delayed request, and a hop to another host goes through that host's own breaker, robots, budget and delay.
- **Cache key = method + URL + JSON body**, so Workday POST listings are cached too (24 h), and "Run now" can't refetch them. Only 200s are stored. A stale entry is revalidated with ETag/If-Modified-Since; a 304 refreshes it.
- **robots.txt** counts against the domain's budget and goes through the same delay. It's fetched once per local day per domain (in memory, plus the 24 h cache across restarts). A 4xx means no robots.txt, so everything is allowed (RFC 9309). A 5xx or transport error skips the domain for that day ("fetch less"). 403/429/503 on robots.txt are blocks like any other.
- **fetch_log rows:** every network response (including 304 and transport errors, status 0), every cache hit (`from_cache=1`) and every robots skip (status -1). The budget counts rows with `from_cache=0 AND status_code >= 0` since local midnight.
- **Pauses** also mark the domain's sources `paused` with `paused_until` and leave a `domain_paused` notification. A disable leaves `source_disabled` (the in-app alert). `Breaker.reset()` is how the UI turns a domain back on.
- **Architecture guard:** a test fails if any module under `app/` outside `app/fetch/` (and `app/llm/`, for the gateway client, P5) imports httpx, aiohttp, requests, urllib.request, urllib3, http.client or playwright.
