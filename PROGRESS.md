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

## P2 Politeness layer (2026-12-19)
- `app/fetch/`: `limits.py` (§4 constants), `clock.py` (real + fake), `cache.py` (disk, 24 h, conditional), `blocks.py`, `breaker.py` (DB-persisted), `budget.py` (from fetch_log, local day), `fetcher.py` (`Fetcher.get`), `provider.py` (`ScrapeProvider` stub), `errors.py`.
- Tests (mock clock, respx), covering:
  - jittered delays (ATS/watchlist 1.5–3.5 s, aggregator 4–8 s)
  - concurrency: per domain 1, global 3
  - budgets: the 61st aggregator request and the 21st watchlist request are refused; reset on the next local day
  - breaker: 2 blocks pause the domain for 24 h; 3 pauses in 7 days disable the source and raise an alert; a success resets the count
  - cache: 24 h TTL, ETag/304 revalidation, POST cached by body
  - robots.txt: disallow is skipped and logged; fetched once a day; 5xx skips the domain
  - blocks: all captcha markers, none retried; a JSON "captcha" isn't a block
  - backoff: Retry-After honored; 60/300/1800 s then stop
  - login/challenge redirects are blocks; cross-domain redirects go through the policy
  - fixed UA, kill switch (env and UI), config can't raise limits
  - httpx-import guard
- `uv run pytest`: 53 passed.

## P3 ATS adapters (2026-12-19)
- Adapters: `app/sources/{greenhouse,lever,ashby,workday}.py` on `base.py` (`RawJob`, `SourceAdapter`, stats), `detect.py` (URL/HTML auto-detect, no guessing).
- Pipeline: `normalize.py` (HTML→text, location/remote, salary, seniority, title/company norms), `prefilter.py`, `dedupe.py` (canonical URL, fingerprint, ingest/merge, ATS precedence, inactivity), `runner.py` (`run_source` with run_log and a count-only summary).
- Fixtures: hand-written synthetic responses for all four ATSes, with pagination (Lever, Workday), missing salary, remote/hybrid/on-site variants, entity-escaped HTML, an unlisted Ashby job, hourly pay, "2 Locations" and an injection line.
- Acceptance: a cross-source duplicate merges into one job with 2 `job_source` rows and the ATS data wins, in either order.
- `uv run pytest`: 106 passed.

## P4 Aggregator + watchlist HTML (2026-12-19)
- `app/sources/indeed.py` (search cards + mosaic JSON fallback, details only for pre-filter passes, 3-page cap) and `app/sources/watchlist.py` (generic link extraction, keyword-gated details).
- Runner/ingest: partial results kept on block/budget stops; partial runs don't count toward inactivity.
- Captcha detection now ignores script/style contents.
- Fixtures: synthetic Indeed search pages (cards; mosaic-only), viewjob, a captcha page, a watchlist careers page and job pages.
- Acceptance: the captcha fixture opens the breaker (2 runs → paused, never retried, 3rd run refused); the per-run page cap holds (asked for 10, fetched 3).
- `uv run pytest`: 118 passed.

## P5 LLM + embeddings (2026-12-19)
- `app/llm/`: `gateway.py` (health, models, chat; no tools), `policy.py` (quiet hours, game mode, wake budget), `queue.py` (drain, call_json with retry-once, llm_call log, processor registry), `schemas.py`, `prompts.py` + `prompts/score_job.md`, `score.py`, `health_check.py`.
- `app/embed/`: interface, `FakeEmbedder`, fastembed `LocalEmbedder`, `check`.
- `app/pipeline/`: `filters.py` (hard filters), `matching.py` (embed, filter, match rows, top-K + threshold → queue, rank), `injection.py`.
- `app/services.py` (`run_profile`, `score_now`); CLI `run-profile`, `score-now`.
- `tests/fakes.py`: fake gateway (health/models/chat, 503, quiet, asleep + slow wake).
- Acceptance, against the fake gateway:
  - 10 jobs scored
  - game mode: queued, nothing sent
  - 503 mid-batch: one call, no retry loop, all still queued
  - quiet hours: nothing at all sent
  - asleep with the auto-wake budget spent: queued silently; a click still wakes
  - a 20 s slow wake succeeds (timeout ≥ 300)
  - the injection fixture is flagged `suspicious_text`, still scored, score clamped
- `uv run pytest`: 160 passed.

## P5 review fixes (2026-12-19)
- Fresh-subagent guardrail review of P0–P5: 15 findings (3 HIGH, 5 MEDIUM, 7 LOW), all fixed. Table in DECISIONS.md; regression tests in `tests/test_p5_review_fixes.py`.
- New: `app/fetch/locks.py` (cross-process fcntl locks), migration `0002` (`domain_state.cooldown_until`).
- `uv run pytest`: 199 passed.

## Scope change (2026-12-19)
- Claude Code only: no Hermes build, CT 109 or §16 comparison. SPEC/CLAUDE.md/README amended on `claude-build`; `COMPARE_ACTIVE_DAYS` removed.

## P6 Resume (2026-12-19)
- `app/resume/`: `schema.py` (master JSON + stable ids), `extract.py` (PDF/DOCX text, scanned detection, pdftoppm), `parse.py` (LLM parse processor, text or page images, draft + warnings), `render.py` (Markdown, DOCX with the user's template styles or built-in, PDF via LibreOffice), `service.py` (upload, confirm, edit/history/restore, toggle, renders), `form.py`, `guardrail.py` (anti-fabrication checks, used in P7).
- Web: `app/web/runtime.py` (injectable runtime), resume routes and templates (dropzone on the dashboard and the Resumes page, side-by-side review, master editor, versions, downloads, find-jobs), bell + flash in the base template. Migration `0003`.
- Acceptance:
  - round trip of a fake PDF and a fake DOCX: upload → parse (fake gateway) → review → Confirm → MD/DOCX download
  - the rendered DOCX keeps the template's paragraph styles, run fonts and margins
  - the scanned PDF goes to the image path
  - the PDF render test is `system`-marked (skipped in CT 102, runs in CT 110)
- `uv run pytest`: 220 passed, 2 skipped (system).

## P7 Tailor + cover letters (2026-12-19)
- `app/resume/tailor.py` (validate/review/apply changes, server-side accept, apply to master, keyword coverage, `tailor` processor), `app/letters/generate.py` (`cover_letter` processor with checks and a single regenerate, user edits, DOCX/PDF/MD export), prompts `tailor_resume.md` and `cover_letter.md`, schemas.
- Web: Jobs list (filters/sort/badges), job detail (score breakdown, actions, tailor, cover letter), tailor diff page (per-change accept, red blocked changes, keyword coverage, downloads, apply to master), letter page (edit, versions, export).
- Acceptance: an injected fake metric (35%) is blocked and can't be accepted even through a crafted POST; the banned-phrase test passes (one regenerate; if it persists, export is blocked until the user edits).
- `uv run pytest`: 249 passed, 2 skipped (system).

## P7 review fixes (2026-12-19)
- Fresh-subagent guardrail review of P6/P7: 13 findings (4 HIGH, 3 MEDIUM, 6 LOW), all fixed. Table in DECISIONS.md; regression tests in `tests/test_p7_review_fixes.py`.
- The guardrail is now an allowlist (master + COMMON words; letters also dictionary words and the target names); numbers keep their units, and number words count as numbers.
- SPEC §15 D3: `wamerican` added to the apt list.
- `uv run pytest`: 290 passed, 2 skipped (system).

## P8 Scheduler + notify (2026-12-19)
- `app/scheduler.py` (APScheduler with jobstore, validators, profile/indeed/llm_window/sync jobs), `app/notify/` (in-app, `Notifier`, `SMTPNotifier`, digest), `app/seed.py` (import/export, ATS sources, `detect_watchlist`), `app/stats.py`; CLI `import-seed`, `export-seed`, `stats`, `detect-ats`; `serve` starts the scheduler; `deploy/seed.yaml`.
- Web: Dashboard (kill switch, dropzone, new since last visit, top ranked, source health), Profiles (edit/toggle/run now), Companies (add by URL with ATS detect, exclude), Schedules & Sources (gateway state, queue, wakes, jobs, Indeed/LLM-window schedules, sources with budget use, last runs, fetch_log 500), Settings (LLM test, SMTP test), Notifications.
- Acceptance:
  - a 1 h Indeed schedule is rejected
  - an LLM window at 02:00 is rejected
  - toggles persist across a restart
  - the seed round trip is lossless
  - `stats` has exactly the spec fields (`active_days` dropped with the comparison)
- `serve` smoke test on 127.0.0.1: `/health`, `/` and `/profiles` 200; scheduler jobs persisted; clean shutdown.
- `uv run pytest`: 324 passed, 2 skipped (system).

## P9 Polish (2026-12-19)
- `app/fixtures_tool.py` + CLI `record-fixtures` / `fixture-diff` (for §15 D4).
- `deploy/install.sh` (full, idempotent), `deploy/jobhound-cli` (sandboxed CLI wrapper), unit gets `User=jobhound` + `HF_HOME`.
- README: architecture, config table, CLI, deploy summary, backup/restore, adding companies, layout.
- Acceptance: a fresh clone into a new folder → `uv sync` → `uv run pytest` 330 passed, 2 skipped → `jobhound serve` on 127.0.0.1 → `/health` 200, following the README alone. `bash -n` is clean on both scripts. **shellcheck not run yet** (auto mode blocked fetching it; see DECISIONS).
- `uv run pytest`: 330 passed, 2 skipped (system).

## Build status
- P0–P9 done on `claude-build`. Both subagent guardrail reviews (after P5 and after P7) are resolved; findings and fixes are in DECISIONS.md.
- Next: SPEC §15 D1/D2 for CT 110, which waits for Justin's go-ahead.
