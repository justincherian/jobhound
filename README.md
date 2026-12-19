# JobHound

Local job scraper, matcher and application assistant for the SRT3 homelab. One build (Claude Code), deployed to **CT 110 `jobhound-c`** at `http://192.168.8.229:8085` (LAN only).

It scrapes public job listings politely, dedupes them, filters and ranks them against your resume (local CPU embeddings, then the LLM on Ryzenous through the wake gateway), and helps you tailor your resume and write cover letters, **without ever inventing facts**.

- Spec (source of truth): [SPEC.md](SPEC.md). Decisions and review findings: [DECISIONS.md](DECISIONS.md). Phase log: [PROGRESS.md](PROGRESS.md). Rules for Claude Code: [CLAUDE.md](CLAUDE.md).

## Quick start (development, no network needed for tests)

Requirements: Linux, Python ≥ 3.11, [uv](https://docs.astral.sh/uv/) (`uv --version`).

```bash
git clone -b claude-build git@github-jobhound:justincherian/jobhound.git jobhound
cd jobhound
uv sync                       # creates .venv from uv.lock
uv run pytest -q              # all offline; `system` tests skip without LibreOffice/poppler
JOBHOUND_DATA_DIR=.data uv run jobhound serve --host 127.0.0.1 --port 8085
curl -s 127.0.0.1:8085/health # in another shell: {"status":"ok",...}
```

`serve` runs the DB migrations first. For local settings, `cp .env.example .env` and edit it. Scraping refuses to start until `CONTACT_EMAIL` is set (it goes into the honest User-Agent). Don't scrape from CT 102: live runs only happen in CT 110 (CLAUDE.md).

## Architecture

```
            ┌────────────── jobhound serve (one process, systemd) ───────────────┐
 browser ──►│ FastAPI + Jinja2/HTMX UI     APScheduler (jobs in SQLite)            │
            │        │                          │                                 │
            │        ▼                          ▼                                 │
            │  services.run_profile ──► sources/* adapters ──► fetch/Fetcher ─────┼──► public job APIs/pages
            │        │                  (Greenhouse, Lever,     politeness layer:  │   (never LinkedIn)
            │        │                   Ashby, Workday,        robots, budgets,   │
            │        │                   Indeed, watchlist)     delays, cache,     │
            │        ▼                                          breaker, kill sw.  │
            │  pipeline: normalize → dedupe → hard filters → embed (fastembed CPU) │
            │        │                                                            │
            │        ▼                                                            │
            │  llm_queue ──► llm/queue.drain (daily window or click) ──► Gateway ─┼──► wake gateway CT 104
            │   score / parse_resume / tailor / cover_letter                      │   192.168.8.214:8080/v1
            │        │        (no tools; untrusted text wrapped + defanged)       │   → Ryzenous llama-server
            │        ▼                                                            │
            │  resume/guardrail (anti-fabrication, in code) → versions, renders   │
            └──────────────────── SQLite (WAL) + files in JOBHOUND_DATA_DIR ──────┘
```

| Package | What it does |
|---|---|
| `app/fetch/` | **Every** network request from adapters: robots.txt, per-domain budgets, jittered delays, concurrency 1/3 (also across processes, via file locks), 24 h cache, block detection, backoff, circuit breaker, kill switch, LinkedIn denylist. Hard limits in `limits.py` can only be tightened |
| `app/sources/` | One adapter per source + ATS auto-detection (never guesses slugs) |
| `app/pipeline/` | Normalize, dedupe (canonical URL + fingerprint, ATS data wins), hard filters, embedding match, injection flagging |
| `app/llm/` | Gateway client (quiet hours enforced in the client), policy (game mode, wake budget), queue, prompts (`prompts/*.md`, versioned), schemas |
| `app/resume/` | Upload/extract, LLM parse → review → Confirm, master JSON with bullet ids, guardrail, tailoring diff, renders (DOCX with your own template's styles, PDF via LibreOffice, Markdown) |
| `app/letters/` | Cover letters with banned-phrase, length and anti-fabrication checks |
| `app/notify/` | In-app notifications, SMTP digest (off until configured) |
| `app/scheduler.py` | Schedules with minimum intervals and quiet-hours rules |

**Guardrails worth knowing:** JobHound's LLM calls never carry tools. Scraped text is wrapped as data and checked for injection (`suspicious_text`). LLM work happens only in the daily window or when you click; automatic work never runs 00:00–05:30 (clicks may), with at most one automatic GPU wake a day. Tailored bullets must cite their source bullet. Any number, name, tool or word that isn't in your master resume is shown red and can't be accepted.

## Configuration

All settings come from the environment: `/etc/jobhound/jobhound.env` in the CT (root `600`), or `.env` for development. Copy [deploy/jobhound.env.example](deploy/jobhound.env.example).

| Variable | Default | Notes |
|---|---|---|
| `JOBHOUND_DATA_DIR` | `.data` (service: `/var/lib/jobhound`) | DB, uploads, HTTP cache, model, renders |
| `CONTACT_EMAIL` | `<CONTACT_EMAIL>` | required before any scraping (User-Agent) |
| `CURRENT_EMPLOYER` | `<CURRENT_EMPLOYER>` | always excluded |
| `LLM_BASE_URL` | `http://192.168.8.214:8080/v1` | the wake gateway, never Ryzenous directly |
| `LLM_API_KEY` | empty | entered by Justin, never committed |
| `LLM_MODEL` | `auto` | first id from `/v1/models` |
| `LLM_TIMEOUT_S` | `300` | ≥ 300 (wake takes ~30 s) |
| `LLM_DAILY_WINDOW` | `07:20` | 05:30–23:00 only |
| `LLM_MAX_CALLS_PER_WINDOW` / `LLM_MAX_CALLS_PER_CLICK` | `60` / `60` | hard caps (1–60 / 1–200) |
| `LLM_MAX_AUTO_WAKES_PER_DAY` | `1` | 0 or 1 |
| `LLM_USER_ACTIONS_IN_QUIET_HOURS` | `true` | clicks may wake the GPU PC 00:00–05:30; automatic work never does |
| `SCRAPING_ENABLED` | `true` | global kill switch (the UI has one too) |
| `BUDGET_ATS_PER_DAY`, `BUDGET_AGGREGATOR_PER_DAY`, `BUDGET_WATCHLIST_PER_DAY`, `GLOBAL_CONCURRENCY`, `CACHE_TTL_HOURS` | §4 limits | may only be **lowered** (a higher value fails startup) |
| `EMBED_MODEL`, `EMBED_TOP_K`, `EMBED_THRESHOLD` | bge-small, 40, 0.55 | |
| `RANK_LLM_WEIGHT`, `RANK_EMBED_WEIGHT` | 0.7, 30 | final rank = w·llm + w·similarity |
| `BANNED_PHRASES`, `LETTER_MIN_WORDS`, `LETTER_MAX_WORDS` | §8 list, 250, 350 | phrases as a JSON list |
| `SMTP_HOST/PORT/USER/PASS/FROM/TO`, `SMTP_STARTTLS` | empty | email digest off until host/from/to are set |
| `LOCAL_TZ`, `BIND_HOST`, `BIND_PORT` | America/Los_Angeles, 0.0.0.0, 8085 | |

## CLI

Every command takes `--summary-json`, which prints only counts, status codes, domains, durations, error classes and field paths, never posting text. In the CT, the wrapper `/usr/local/bin/jobhound` runs commands as the service's own sandboxed user.

| Command | |
|---|---|
| `jobhound serve [--host --port]` | web app + scheduler (runs migrations first) |
| `jobhound migrate` | upgrade the DB (idempotent) |
| `jobhound check` | config, data dir, DB, gateway health (doesn't wake the GPU PC), embedder, soffice |
| `jobhound import-seed FILE` / `export-seed` | profiles, exclusions, watchlist ([deploy/seed.yaml](deploy/seed.yaml)) |
| `jobhound detect-ats [--all]` | resolve watchlist companies' ATS from their careers pages |
| `jobhound run-profile ID [--sources greenhouse,...]` | scrape now (cache and budgets apply) |
| `jobhound score-now [--jobs 1,2] [--profile ID] [--limit N]` | score queued jobs now (a click: may wake the GPU PC) |
| `jobhound stats --since YYYY-MM-DD` | counts/timings (requests per domain, cache hits, blocks, LLM latency/tokens, wakes, ...) |
| `jobhound record-fixtures SOURCE --param k=v [--max-requests 5]` | save live responses **inside the CT** for adapter checks |
| `jobhound fixture-diff SOURCE` | compare recorded vs synthetic response shapes (missing/extra field paths) |

## Deploying (CT 110)

The full runbook is SPEC.md §15. Every cluster step needs Justin's go-ahead first. In short:
1. D1/D2: create CT 110 and its firewall.
2. D3: in the CT, `apt-get install --no-install-recommends python3 python3-venv git ca-certificates curl libreoffice-writer-nogui poppler-utils fonts-liberation fonts-dejavu-core wamerican`. From CT 102, push `git archive` of the tested commit and unpack it to `/opt/jobhound`, with the hash in `/opt/jobhound/VERSION`.
3. `bash /opt/jobhound/deploy/install.sh` installs the pinned uv, syncs `.venv` from `uv.lock`, creates `/etc/jobhound/jobhound.env` if missing, and installs and starts `jobhound.service` and the CLI wrapper.
4. Justin fills in the env file (the key via `read -rs`). Then `systemctl restart jobhound`, `jobhound check --summary-json`, and `jobhound import-seed /opt/jobhound/deploy/seed.yaml && jobhound detect-ats`.

Updates work the same way: push a new tarball, unpack it over `/opt/jobhound`, and re-run `install.sh`.

## Backup and restore

All state lives in `/var/lib/jobhound` (the service's `StateDirectory`, really `/var/lib/private/jobhound`). Proxmox `srt3-nightly` backs up the whole CT. For a manual copy that's consistent while the service runs:

```bash
sqlite3 /var/lib/private/jobhound/jobhound.db ".backup '/root/jobhound-$(date +%F).db'"
tar czf /root/jobhound-files-$(date +%F).tgz -C /var/lib/private/jobhound uploads renders
```

To restore: stop the service, copy the DB and files back, then start it (systemd re-owns the state dir for the service's user). The HTTP cache and model directory are disposable.

## Adding companies

- **UI:** Companies → paste the careers-page URL → Add. JobHound fetches that one page (watchlist budget) and looks for a Greenhouse, Lever, Ashby or Workday board. If it finds exactly one, it adds that ATS as a source. If it doesn't, the company is watched as a careers page (`watchlist_html`, daily, keyword-matched links only). You can set the ATS and slug by hand: Workday slugs are `host/site`, e.g. `acme.wd1.myworkdayjobs.com/External`.
- **Seed file:** add `{company, careers_url}` (and optionally `ats_type`, `ats_slug`) under `watchlist:`, then run `jobhound import-seed FILE` and `jobhound detect-ats`.
- **Exclude a company:** Companies → Exclude. The current employer is always excluded.

## Repo layout

```
app/        main.py config.py db.py models.py cli.py cli_ext.py services.py scheduler.py seed.py stats.py
            fetch/ sources/ pipeline/ resume/ letters/ notify/ llm/ (prompts/) embed/ web/ (templates/, static/)
migrations/ Alembic (0001 schema, 0002 domain cooldown, 0003 resume parse draft)
tests/      offline tests + synthetic fixtures (tests/fixtures), fake gateway (tests/fakes.py), fake docs (tests/docgen.py)
deploy/     jobhound.service, install.sh, jobhound-cli (wrapper), jobhound.env.example, seed.yaml
```
