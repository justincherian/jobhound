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

## P3 (ATS adapters, normalize, dedupe)
- **API shapes** are from each vendor's public docs: Greenhouse Job Board API, Lever Postings API, Ashby Posting API, and Workday's public CXS endpoints. Fixtures are hand-written with fictional companies. Real shapes get checked in CT 110 with `record-fixtures`/`fixture-diff` (§15 D4).
- **The pre-filter applies to every source, at ingest.** It matches the title against the active profiles' keywords plus their location rule, and only matches are stored. For Workday (and later Indeed and watchlist pages) it also gates detail fetches. Keyword syntax: `a (b|c)` expands to alternatives; a space-free `A/B` (e.g. `ESC/ABS`) means A or B. Matching is whole-phrase on `norm_title` text, so abbreviations like Sr/Eng/Mgr/ML/CV are expanded first.
- **Locations.** An unknown location ("", "2 Locations", "Multiple locations") passes the pre-filter, and the hard filters flag it later. Remote is accepted when no non-US country or region is named. "Bay Area" in a profile matches a fixed list of Bay Area cities plus region words (Bay Area, Silicon Valley, Peninsula, South/East Bay).
- **Fingerprint location key** is `city state` when a city parses. That way "San Francisco, CA" and "San Francisco, California, United States" merge. Remote jobs use `remote` (+ country if non-US).
- **Pagination caps:** Lever 5 pages of 100 per run. Workday 5 pages of 20 per search per run (≤ 100 listings), and later pages may report `total: 0`, so the first page's total is used. Workday detail GETs go only to postings that pass the pre-filter.
- **Salary:** structured ATS fields first (Lever `salaryRange`, Ashby `summaryComponents` Salary), then a range regex over the description text. Hourly ranges are annualized ×2080; implausible numbers are ignored. No salary → flag `salary_unknown`.
- **Merging.** ATS data overwrites aggregator data, and a re-run of the same ATS refreshes its own record. Aggregator data only fills gaps in an ATS record. The job's fingerprint stays stable after the first insert. Ingest never touches `match.status`, so a hidden or rejected job reposted under a new URL keeps its status (fingerprint match).
- **Inactive:** `source.run_count` increments each run and `job_source.last_seen_run` records the run a job was last seen. A job goes inactive once one of its sources has missed it for 3 runs, unless another source still lists it.
- **ATS detection never guesses.** It checks the URL first, then the careers page (one watchlist-budget request). It needs exactly one board; ambiguity or nothing → unresolved, for the user to fill in.
- **selectolax 1.0** dropped the Modest backend; the Lexbor parser is used.

## P4 (Indeed + watchlist HTML)
- **Indeed queries** come from the source's config (`queries`, `location`, optional `fromage`). Each query takes at most `MAX_PAGES_PER_AGGREGATOR_QUERY` = 3 pages, even when the config asks for more. Detail pages (`/viewjob?jk=`) are fetched only for cards that pass the pre-filter, capped at 15 per run; every fetch counts against the 60/day budget. Cards are parsed from the `a[data-jk]` markup, falling back to the embedded `mosaic-provider-jobcards` JSON. Real-page shape is checked at D4 with `record-fixtures` in CT 110.
- **Captcha detection ignores `<script>`/`<style>` contents.** Normal pages often ship captcha-widget JS, which would trip the breaker for nothing. Challenge pages carry the markers in visible text or element ids/classes (`px-captcha`, `cf-challenge…`), and those stay checked.
- **Partial runs.** Adapters collect results as they go, so a run stopped by a block or the budget keeps what it already parsed. Such a run is ingested with `complete=False`: no `run_count` bump and no deactivation, because a cut-short listing says nothing about missing jobs.
- **Watchlist:** a link counts as a job when it points to the same registrable domain as the careers page and its URL looks job-like (`/jobs/`, `/careers/<x>`, `/positions/`, `?gh_jid=`, …). Its anchor text must be 5–120 characters and not navigation ("Apply", "Learn more"…). Off-site links aren't followed. ATS-host links are counted as a hint to re-run detection. Details are fetched only for keyword matches, capped at 10 per run; the 20/day per-domain budget holds over that. Description text comes from `main`/`article`/`[role=main]`/body, with nav, header, footer, form and script removed.

## P5 (LLM + embeddings)
- **Gateway client** (`app/llm/gateway.py`). It's the only module besides `app/fetch/` allowed to import httpx (guard test), and it only talks to `LLM_BASE_URL`. Every call sends `reasoning_effort: low`. Structured calls use `response_format: json_schema` (strict). A payload carrying `tools`, `tool_choice`, `functions`, `function_call` or `parallel_tool_calls` raises before it is sent. One lock per process means one request at a time. The read timeout is `LLM_TIMEOUT_S` (≥ 300), connect 15 s.
- **Policy order:**
  1. local quiet hours (00:00–05:30): nothing at all is sent, not even `/_gw/health`
  2. gateway unreachable → queued
  3. gateway `quiet_hours` or `reported_mode == game` → "LLM unavailable (gaming / quiet hours), queued"
  4. host asleep (`host_awake` or `model_up` false): a user click may wake it ("Waking the GPU PC, ~30 s"); automatic work may wake it only while today's `wake_event` auto count < `LLM_MAX_AUTO_WAKES_PER_DAY`, and otherwise queues silently

  A wake is recorded when a batch is sent while the gateway reports the host asleep.
- **503 mid-batch:** the item goes back to `queued` and the batch stops, so the rest waits for the next window or click. 401/403 stops the batch too (bad key). Other HTTP errors fail the item. On a parse failure the call is retried once (both attempts logged), and then the item fails.
- **`llm_call` log:** prompt hash (sha256 of the exact messages), prompt name, model, latency, token counts, status, parse_ok and error class, plus origin.
- **Prompt layout:** system = the versioned prompt file (`app/llm/prompts/*.md`, first line `<!-- version: N -->`); user = `<resume>` JSON, then `<job_posting>`. The stable prefix comes first for llama-server's prompt cache. Closing tags inside untrusted text are neutralized.
- **`suspicious_text`:** the spec lists "you are", but plain "you are" is in most postings ("you are a strong communicator"). It is flagged only when it addresses a model ("you are an AI/assistant/LLM…", "you are now"). The other phrases are matched as given (ignore/disregard previous, system prompt, rate/score this candidate, score this 100, fit_score, role tags…). A flagged job is still scored, the flag is shown, and the score is clamped 0–100 by the schema.
- **Embeddings:** fastembed `BAAI/bge-small-en-v1.5` on CPU, downloaded into `{data_dir}/models` on first use (in CT 110, never in tests). Tests use `FakeEmbedder` (hashed bag of words). The job text is title + company + the text from the requirements/qualifications heading on (or from the start), cut to 350 words. The resume is embedded per section (summary, skills, each role, each project); `embed_score` = the max cosine. Job embeddings are cached by sha256(model + text).
- **Selection for the LLM:** the top `EMBED_TOP_K` (40) per profile by `embed_score` among jobs that pass the hard filters, plus any with `embed_score ≥ EMBED_THRESHOLD` (0.55). Matches already scored or with status hidden/rejected/applied are skipped. Queue items are deduplicated by (kind, payload).
- **Rank:** `RANK_LLM_WEIGHT * llm_score + RANK_EMBED_WEIGHT * embed_score` (0.7 / 30, from config). Unscored jobs use 100 × embed_score as the llm estimate so they sort among scored ones; the UI badges them "not yet scored".
- **Hard filters never reject on unknowns** (salary, location, seniority): they add notes. Must-have = any phrase in title + description; exclude = any phrase in title + description; excluded companies = `company.excluded` + `CURRENT_EMPLOYER`.
- **Profile runs** use every enabled source with that profile's pre-filter. An Indeed source without configured `queries` uses one OR query built from the profile's first 8 title keywords for that run (not persisted). After scraping, every enabled profile is re-matched (embedding cache makes that cheap); no LLM calls happen during a scrape.

## Scope change 2026-12-19: Claude Code only
- **Justin dropped the Hermes build and the comparison.** This is the only build; it deploys to **CT 110 `jobhound-c` at `192.168.8.229`**. There is no CT 109 (`.219`), no alternating days, no head-to-head, and no daily comparison CSV.
- SPEC.md is amended on `claude-build` (§1 deploy target, §2 scheduler, §12 P8, §14, §15 single container, §16 rewritten as "Metrics and seed data"). CLAUDE.md and README are amended to match. `main` is untouched.
- **Removed:** the `COMPARE_ACTIVE_DAYS` setting (code, env example, check output) and the planned `import-jobs`/`export-jobs` common format.
- **Kept, because they're useful on their own:** `import-seed`/`export-seed` (the §16 YAML format, lossless) and `jobhound stats --since … --summary-json` with the §16 field list minus `active_days`.
- `SPEC-hermes.md`: removed from `claude-build` on Justin's go-ahead (2026-12-19); still on `main` and in history. The remote `hermes-build` branch (at 3efa0f3) is left alone.

## P5 guardrail review (fresh subagent, §12) and fixes
A fresh `general-purpose` subagent reviewed commit 2ca6dcb against §0, §1, §4, §6, §7 and §8: read-only and offline (it ran the 160 tests, fetched nothing). It found 3 HIGH, 5 MEDIUM and 7 LOW issues. Each was checked against the code and all were fixed; each has a regression test in `tests/test_p5_review_fixes.py`.

| # | Sev | Finding | Fix |
|---|---|---|---|
| 1 | HIGH | Quiet hours checked only at batch start; a 23:50 click or a late window could send after 00:00 | `Gateway.chat()` refuses in local quiet hours (single choke point), `drain()` re-checks before every item, `LLM_DAILY_WINDOW` must start before 23:00. Test crosses midnight mid-batch |
| 2 | HIGH | §4 limits were per process (in-memory locks, delays, cooldowns; check-then-send budget) | `fcntl` lock file per domain held across budget check, delay and request; 3 global slot files; `last_request_at` and the new `cooldown_until` (migration 0002) live in `domain_state`. Tests use two Fetchers sharing a data dir |
| 3 | HIGH | LinkedIn not blocked in code (§0 rule 2); `authwall` redirect not detected | Hard denylist (linkedin.com, lnkd.in, licdn.com) on every hop → `DomainForbidden`; `authwall` added to the login patterns; only http(s) |
| 4 | MED | The limit tier came from the adapter, so config could loosen limits (watchlist→indeed.com, Workday host=indeed) | The fetcher applies the strictest tier per host: known aggregator hosts are always `aggregator`, and `ats` holds only on known ATS API hosts (otherwise `watchlist`). The Workday host must be `*.myworkdayjobs.com` (else `bad_config`, no request) |
| 5 | MED | Kill switch and breaker not re-checked after a backoff wait | Re-checked in `_send_once` after the cooldown/delay, right before sending |
| 6 | MED | Tag neutralization was case/whitespace-sensitive and only covered its own tag | `prompts.defang()`: case-insensitive regex over all prompt and role tags → `[tag]`; the same tags are in the injection patterns |
| 7 | MED | Non-503 gateway errors (5xx/429) failed an item and moved on: polling in effect | 429 and any 5xx → `GatewayUnavailable`, so the batch stops and the rest stays queued |
| 8 | MED | The import guard missed `from urllib import request`, dynamic imports, socket/ssl/asyncio streams, and allowed all of `fetch/` | Guard checks `module.alias`, `__import__`/`import_module` literals, socket/ssl/smtplib/etc. and connection attributes; allowance narrowed to `fetch/fetcher.py`, `llm/gateway.py` (and `notify/smtp.py` for P8) |
| 9 | LOW | robots.txt redirecting on the same host deadlocked on the robots lock | Redirect hops keep `check_robots=False` for robots fetches |
| 10 | LOW | Injection check missed company/location and was whitespace-sensitive | `is_suspicious(*fields)` collapses whitespace; title, description, location and company are all checked |
| 11 | LOW | The UA could go out as `contact: <CONTACT_EMAIL>` | The fetcher refuses to scrape (`contact_email_unset`) until a real address is set |
| 12 | LOW | Wake/call budgets unbounded; retry-once could push a window to 61 calls | `LLM_MAX_AUTO_WAKES_PER_DAY` 0–1, `LLM_MAX_CALLS_PER_WINDOW` 1–60, `LLM_MAX_CALLS_PER_CLICK` 1–200 (default 60); the cap is checked before **every** call, retries included |
| 13 | LOW | `source.domain` never set by app code, so breaker pauses didn't reach sources | `run_source` sets it from `adapter.domain_for()` |
| 14 | LOW | The test network guard covered TCP connect only | DNS (`getaddrinfo`) and UDP `sendto` blocked too |
| 15 | LOW | 3xx responses weren't cached (re-requested inside the TTL) and reset the block count | Redirects are cached for the TTL and followed from cache; a redirect no longer counts as a success |

Risks it noted for §7/§8, handled in P6/P7: stable bullet ids for `source_bullet_id`; the banned-phrase regenerate is capped at one retry, under the per-click call cap; all P6/P7 LLM work goes through queue processors, so `drain()` policy applies, and quiet hours are also enforced in `Gateway.chat()`.

## P6 (resumes)
- **Master schema** (`app/resume/schema.py`): JSON Resume-style (basics, summary, work, education, skills, projects, certifications). Every role, project and bullet gets a stable id (`w1`, `w1b2`, `p1b1`) at normalization; ids survive edits by position. This is what P7's `source_bullet_id` guardrail cites. The LLM returns bullets as plain strings (simpler schema); ids are assigned in code.
- **Parse flow:** upload → stored under `{data_dir}/uploads/` (pdf/docx checked by extension AND magic bytes, ≤ 10 MB) → text extracted (pdfplumber / python-docx incl. tables) → `parse_resume` queue item with origin `user`, drained right away like any click. If the LLM is unavailable, the parse stays queued with the policy message and a "Parse now" button. The result goes to `resume.draft`; `master` is written only by **Confirm** on the review screen. Under 200 characters of text means scanned: pdftoppm renders up to 4 pages at 150 dpi and they're sent as `image_url` data URLs.
- **Parse temperature 0.0**, prompt `parse_resume.md` v1 ("transcriber, not a writer"). The review screen flags numbers in the parse that don't appear in the extracted text.
- **Review/edit form:** flat field names (`work.0.title`, bullets one per line), plus one blank row per list for adding entries; blank rows are dropped. The same form is used for review and for the master editor. Every save or restore snapshots the previous master as a `resume_version` (`master_history`), so history and restore are lossless.
- **Your-own-DOCX rendering:** the uploaded DOCX is kept as the template. Example paragraphs for name, contact, section heading, role line, bullet and body are found by matching template text against the confirmed master (bullets: ≥ 0.8 similarity). Those paragraphs are deep-cloned per output line and their text replaced, which keeps paragraph style, numbering and run fonts. Section properties (margins, headers) stay. A section heading plus at least one bullet must be found, else the clean built-in template is used. PDF uploads always use the built-in template.
- **PDF:** `soffice --headless --convert-to pdf` with `HOME={data_dir}/home`. Tests for it are `system`-marked (CT 110).
- **"Find jobs for this resume now"** creates (or reuses) a temporary profile linked to the resume. It uses the union of the enabled profiles' title keywords (or the resume's own job titles if there are no profiles) and the first profile's filters. It runs `run_profile` in the background (budgets and cache apply), then scores that profile's queued matches as a user action.
- **No auth/CSRF on the UI:** LAN only behind the CT firewall (§0 rule 7, §15 D2). Jinja autoescape is on, so scraped and resume text is never rendered as HTML.

## P7 (tailoring + cover letters)
- **Tailor diff:** the LLM returns a flat list of changes: `reorder_bullets`, `rephrase_bullet` (with `source_bullet_id`), `drop_bullet`, `reorder_skills`, `summary_rewrite`. All fields are always present, which suits llama.cpp's JSON-schema grammar better than `anyOf`. Each change is validated in code (`app/resume/tailor.py`):
  - a rephrase must cite an existing bullet and pass the guardrail, with numbers checked against *that* bullet
  - a reorder must be a permutation of the role's bullet ids
  - a skills reorder may only contain that category's existing items
  - a summary rewrite must pass the guardrail against the whole master
  - a drop must name an existing bullet

  Blocked changes are shown red with their issues, and their checkboxes are disabled.
- **Accept is server-side and re-validates** every selected change against the *current* master and posting, so a tampered draft or crafted POST can't get a blocked change in. Accepting creates a `resume_version(status=accepted, job_id)`. The master changes only through the separate "Apply to master" action, which snapshots the old master first.
- **Guardrail rules** (`app/resume/guardrail.py`). A change is blocked if it introduces:
  - a number that isn't in the cited bullet (or, with no citation, not in the master)
  - a proper noun, acronym or tool-like token (C++, ROS2, Node.js) found nowhere in the master
  - a common tool/skill word not in the master (a lexicon, so lowercase "kubernetes" is caught too)
  - a content word lifted from the posting that the master doesn't contain (keyword stuffing)
- **Keyword coverage** is informational: lexicon skills, acronyms and tool-like terms in the posting, plus the profiles' must-haves, found vs. missing in the version. Nothing is ever added automatically.
- **Cover letters** are structured output (greeting, paragraphs with `evidence_bullet_ids`, requirements addressed, closing). Checks:
  - banned phrases (config `BANNED_PHRASES`)
  - 250–350 body words (`LETTER_MIN_WORDS`/`LETTER_MAX_WORDS`) and 3–4 paragraphs
  - unknown evidence ids
  - anti-fabrication: proper nouns and tools must appear in resume + posting + the user's notes (a letter has to name the company and its requirements); a lexicon skill must be in the **resume or notes**, even if the posting asks for it; numbers must be in the resume or notes (a posting's "5+ years" isn't the candidate's)

  If a check fails, the letter is regenerated **once**, with the failed checks as feedback (2 calls maximum, within the per-click call cap). If it still fails, it's stored with `blocked=true` and export is refused. An edit the user saves is a new version authored by the user: the checks re-run and are shown, but export is allowed, because the user is the author. Every version is stored.
- **Hidden/rejected never resurface:** a new match row for a job (e.g. under a newly created profile) inherits a hidden/rejected status from the job's other matches.
- **Jobs pages:**
  - The list ranks each job by its best match over profiles (or the selected profile), hides hidden/rejected unless that status is filtered, and badges "not yet scored" and "suspicious text".
  - Opening a job marks `new` → `seen`. Save, Hide, Mark applied and Reject apply to all of the job's matches.
  - Posting HTML is never rendered: Jinja autoescape plus `<pre>`, and outbound links use `rel=noopener noreferrer`.

## P7 guardrail review (fresh subagent, §12) and fixes
A fresh `general-purpose` subagent reviewed commit dc808bf against §0, §1, §4, §6, §7 and §8: read-only and offline (it ran the 249 tests and probed the guardrail with local snippets). It found 4 HIGH, 3 MEDIUM and 6 LOW issues. All were fixed and have regression tests (`tests/test_p7_review_fixes.py`). The guardrail was rewritten to an **allowlist**: a word must be in the master (or the user's notes) or on a curated COMMON list, instead of only screening for suspicious tokens.

| # | Sev | Finding | Fix |
|---|---|---|---|
| 1 | HIGH | A proper noun at sentence start (or after `:` `;` `.`) was never checked ("Google partnership: …", "Stanford-trained …") | Every capitalized token is checked in every position; a sentence-initial word is exempt only if it's a COMMON word. Unicode-aware tokens (Ørsted) |
| 2 | HIGH | Numbers as words or glued to units were invisible ("forty percent", "10ms", "doubling", "a decade") | Number tokens keep attached units (10ms, 3GHz, 4x, $4, 40%); number words map to digits ("forty percent" → 40%); multiplier words (double/triple/half/decade/dozen/N-fold) count as numbers and must be in the source |
| 3 | HIGH | A bare number in the source allowed any metric built on it ("4 engineers" → "4x", "$4", "4%") | Numbers are compared WITH their unit; a bare number may drop a unit ("40" from "40%") but never add one |
| 4 | HIGH | Cover letters accepted skills, degrees and titles from the posting ("I hold a Stanford PhD", "I used Bazel"), and number words | Posting words and numbers are allowed only in sentences that don't speak about the candidate (no I/me/my…). First-person sentences must use resume/notes words, lowercase dictionary words (Debian `wamerican`, added to §15 D3), or the target company/role names; claiming the target company/role as past employment is blocked (`claimed_target`). Lexicon skills are blocked in first person |
| 5 | MED | Lowercase tools outside the lexicon and non-ASCII names passed ("databricks", "Ørsted") | Allowlist: any word not in the master and not COMMON is blocked in tailoring (`unverified_word`; letters also accept dictionary words); the lexicon was extended (bazel, snowflake, databricks) |
| 6 | MED | Saving a blocked LLM letter unchanged cleared the export block | An unchanged LLM draft never clears its block; an edited letter with remaining issues stays blocked unless the user ticks "I've checked the flagged statements" (stored as `verified_by_user`) |
| 7 | MED | Stored XSS via `javascript:` job URLs (`canonical_url`, `source_url`) | `canonical_url` keeps only http(s); `job_source.source_url` is stored only when safe; templates use a `safe_href` filter (non-http(s) → `#`); digest links filtered too |
| 8 | LOW | Unexpected exceptions left queue items `running` forever (e.g. pdftoppm `CalledProcessError`) | `drain()` marks any unexpected error `failed:error:<Class>`; parse and the download/export routes catch `SubprocessError` |
| 9 | LOW | Banned-phrase match was exact | Hyphen- and whitespace-insensitive; each word may carry a suffix ("passionately") |
| 10 | LOW | A letter could take 4 calls, not 2 | The regenerate skips the parse retry: ≤ 3 calls per letter (attempt + parse retry + one regenerate) |
| 11 | LOW | A letter could use resume B's version for resume A; Apply-to-master could revert later master edits; the "2–3 requirements" rule wasn't enforced | Version must belong to the payload's resume; accepted versions record the master hash and Apply refuses if the master changed since; ≥ 2 requirements with valid evidence ids, else regenerate/flag |
| 12 | LOW | No tests for 1–6 | Added (36 tests) |

Known tradeoff: the allowlist makes tailoring stricter. A rephrase that uses a word that's neither in the master nor on the COMMON list is blocked and shown in red. That's deliberate (§0 rule 3: when in doubt, block). The COMMON list can be extended in code.

## P8 (scheduler, notifications, seed, stats)
- **APScheduler 3.11** (asyncio) with a SQLAlchemy jobstore in the app DB (table `apscheduler_jobs`, managed by APScheduler and excluded from Alembic). Jobs:
  - `profile:<id>` at the profile's cron (default 06:30): ATS + watchlist sources
  - `indeed` (default 07:00): Indeed for each enabled, non-temporary profile
  - `llm_window` (`LLM_DAILY_WINDOW`, overridable in the UI): drain the queue (auto), then the digest
  - `sync` every 5 min: DB-only reconcile, so edits from other processes (CLI `import-seed`) are picked up without a restart

  All jobs: `coalesce`, `max_instances=1`, misfire grace 1 h (a missed run fires once, never a catch-up loop).
- **Minimum intervals:** a cron is checked over a year of fire times. Profiles must be ≥ 6 h apart (their fastest sources are ATS) and Indeed ≥ 24 h. Watchlist sources in a profile run are skipped if they ran < 24 h ago (10 min slack), and ATS < 6 h. Too-frequent crons are rejected in the UI and in `import-seed`; a bad stored cron is skipped at sync and never run.
- **LLM window:** must be outside 00:00–05:30 and start before 23:00, in config, the UI and the scheduler.
- **Toggles:** profiles, sources and resumes live in the DB; jobs are rebuilt from them on start and at each sync (tested across a scheduler/engine "restart"). A disabled resume disables its profiles' jobs. Turning a source back on also resets its domain's breaker (§4: the user re-enables).
- **Notifications:** in-app `notification` rows (`new_jobs` after a run with new jobs, `domain_paused`, `source_disabled`, `digest`), a bell with an unread count, and "New since last visit" on the dashboard (`app_setting last_visit_at`).
- **Email:** a `Notifier` protocol with `SMTPNotifier` (STARTTLS, optional login), disabled until `SMTP_HOST`/`SMTP_FROM`/`SMTP_TO` are set. The digest covers matches with score ≥ 70 created since the last digest, plus a "not yet scored" section (top 20 by similarity), and is sent only if there's something new; links are http(s) only. An email failure never breaks the window. Settings has a "send test email" button.
- **Seed:** the §16 YAML format plus optional keys (`must_have`, `max_age_days`, `remote_types`, `schedule_cron`, `enabled`, and a top-level `indeed`). The round trip is lossless. `<CURRENT_EMPLOYER>` ↔ CURRENT_EMPLOYER, so the real name never lands in an export. Watchlist companies with a known ATS (given in the seed or detected) get an ATS source; others get a `watchlist_html` source. `deploy/seed.yaml` carries the §11 profiles and starter watchlist. Its careers URLs are well-known public pages **not verified from CT 102**; `jobhound detect-ats` (CT 110) resolves them, and unresolved ones are shown on Companies. Slugs are never guessed.
- **Stats:** the §16 field list minus `active_days` (comparison dropped). `test_count` = number of `test_*` functions in `tests/`.
- **Settings "Test endpoint"** calls only `/_gw/health` and `/v1/models`, neither of which wakes Ryzenous. Scoring weights are shown and set in the env file.

## P9 (polish)
- **record-fixtures** wraps the Fetcher (robots, budgets, delays and cache all still apply) with a hard request cap (default 5, max 20). Each response body is saved under `{data_dir}/recorded/<source>/` inside the CT, plus an `index.json` (file, status, bytes, kind). The summary carries counts, statuses, bytes and domain only. robots.txt is budgeted but not recorded.
- **fixture-diff** compares shapes only. For JSON APIs, it reports key paths missing from the recorded responses or extra in them, against the synthetic fixture. For HTML sources (Indeed, watchlist), it reports which parsed fields come out non-empty. Exit code 3 if anything is missing. No values are ever printed.
- **install.sh** is idempotent and run as root in CT 110:
  - it checks the D3 apt packages (it never installs them)
  - installs uv 0.13.12, sha256-pinned like in CT 102
  - runs `uv sync --frozen --no-dev` into `/opt/jobhound/.venv`, using system Python and no Python downloads
  - creates `/etc/jobhound` (700) and the env file (600, from the example) only if missing
  - installs the unit and the `/usr/local/bin/jobhound` wrapper, then enables and starts the service and waits for `/health`; `--no-start` skips that
- **CLI wrapper** (`deploy/jobhound-cli`): `systemd-run` with the same sandbox as the service, `DynamicUser=yes` with the **same `User=jobhound`** as the unit, so both share one UID (two different dynamic users would fight over `/var/lib/jobhound`). Env from the env file. This is what `pct exec 110 -- jobhound … --summary-json` runs; it never runs as root.
- **`HF_HOME=/var/lib/jobhound/hf`** in the unit and the wrapper: a writable cache for fastembed/huggingface under `ProtectSystem=strict`.
- **shellcheck:** auto mode blocked downloading a shellcheck binary in CT 102. It ran in CT 110 at D3 instead (Debian shellcheck 0.9.0): one SC2015 note (`A && B || C`) in install.sh, fixed; both scripts clean after.

## D4 findings
- **Captcha false positive (D4 step 0, 2026-12-19):** detect-ats flagged a 36 KB careers page (www.figure.ai/careers, 200) as a captcha block, most likely a reCAPTCHA-protected form on an otherwise normal page. This was diagnosed from fetch_log metadata only; the page wasn't read. Now strong challenge markers (`cf-challenge`, `px-captcha`, "verify you are human", "unusual traffic", `challenge-platform`, `captcha-delivery`, "are you a robot", "access denied") always count, while the bare word "captcha" counts only on a page with < 2500 visible characters (real challenge pages are tiny). Tests cover both.

- **Quiet hours and clicks (Justin, 2026-12-19, chosen over moving Fri/Sat quiet hours to 02:00):** actions the user clicks (`origin=user`: parse, score now, tailor, cover letter) may wake Ryzenous during 00:00–05:30. Automatic work (`origin=auto`, the daily window) still never runs then: blocked in `drain()`, `policy.decide()` and `Gateway.chat()`, whose `origin` defaults to `auto`. The setting `LLM_USER_ACTIONS_IN_QUIET_HOURS` (default true) turns the click override off. The gateway (CT 104) got `192.168.8.229` added to `NIGHT_WAKE_ALLOWED`, which is safe because JobHound never sends automatic work at night.

## UI redesign (Justin, 2026-12-19: "way nicer and appealing to the eye, Apple level quality")
- **New design system** in `static/style.css`, no build step:
  - system San Francisco font stack and type scale (34/21/15 px, tight tracking)
  - neutral surfaces (`#f5f5f7` / white), one accent blue, soft shadows, 16–22 px radii
  - frosted sticky top bar with a pill-shaped active tab, pill buttons, iOS-style switches and grouped forms
  - automatic dark mode (`prefers-color-scheme`); responsive down to phone width
- **Shared macros** (`templates/_ui.html`): inline stroke icons, a conic-gradient score ring (green ≥ 80, blue ≥ 65, amber below; "new" when unscored), switch, salary formatting.
- **Every page reworked:**
  - Dashboard: status banner with the kill switch, 4 stat tiles, dropzone, list cards
  - Jobs: search-first toolbar, list rows with score rings, badges and a salary column
  - Job detail: hero with facts and actions; readable description; sticky side column with score breakdown (matched/gaps/dealbreakers), tailor, cover letter and sources
  - Resumes: list rows with switches; side-by-side review; grouped form sections with "Add another" rows
  - Tailor: change cards with green/red edges, strike-through/added diffs, a sticky keyword-coverage card
  - Letter editor, Profiles (collapsible edit), Companies, Schedules & Sources (stat tiles, sources with budget meters, runs, fetch log), Settings, Notifications

  Behavior, routes and form fields are unchanged; all tests pass.
- **Not visually verified from CT 102:** a headless Chromium assembled in scratch (Playwright + `apt-get download`ed libraries, no system install) rendered the dashboard once, then crashed or hung on other pages. That's an environment limitation; Justin reviews in his own browser on CT 110.

## D4 feedback fixes (Justin, 2026-12-20)
- **Jobs page crash:** empty filter boxes are sent as `""`, and FastAPI rejected `min_score=""` and `profile=""`. All query params are now parsed leniently: empty or invalid values are ignored.
- **Profiles now separate jobs.** Title keywords used to gate only scraping, so after ingest every profile matched every job on location/seniority alone. Every profile's Jobs view was the same list, and scoring was queued for every (job, profile) pair (36 items for 12 jobs). Now the hard filters include the title rule (`title` reason): a job belongs to a profile only if its title matches one of the profile's keywords. Queued scoring for pairs that no longer pass is cancelled (`cancelled`, `no_longer_matches_profile`). `jobhound rematch` re-applies filters to stored jobs.
- **Searches over time:** the Jobs page has a "Searches" panel with the last 8 profile runs (scheduled, Run now, and resume "Find jobs" quick searches): time, found and new counts. Each links to `/jobs?profile=<id>&since=<run start>`, which shows the matches that profile first got at or after that run. The page header says which profile and time window are shown.
- **No duplicate runs:** a profile run is refused (`already_running`) while another run of the same profile started within the hour is still running. The resume "Find jobs" search had been started twice, 43 s apart.

## Searches for other people and disciplines (Justin, 2026-12-20: options A + D)
- **A: a search profile per person, suggested from their own resume.** On a person's first Confirm, a `suggest_profile` item (origin user, prompt `suggest_profile.md` v1, schema `ProfileSuggestion`) proposes titles, must-have and exclude words, seniority, location and remote_ok from that resume, for any field. It's validated in code: titles deduped and capped at 15 × 60 chars, seniority limited to the known levels. If the LLM is unavailable, a fallback uses the resume's own job titles with and without level words, plus a seniority range around the latest title. The suggestion is stored in `app_setting profile_suggestion:<resume_id>`. The person's search page (`/resumes/<id>/profile`) pre-fills it; the user edits and saves it as a normal (scheduled) profile linked to that resume, and stored jobs are re-matched into it at once. "Find jobs for this resume" now runs the person's own profile(s); the old temporary profile that borrowed Justin's keywords is gone. Titles and locations split on new lines only, since they contain commas ("Sacramento, CA").
- **D: people picker.** A person is a confirmed resume. Their profiles are the ones linked to their resume, plus unlinked profiles if they're the default resume (Justin's seed profiles). A segmented control (Everyone · each person) on Dashboard and Jobs filters matches, searches and the search dropdown, and is remembered in an `httponly` cookie `jh_person`. Job detail pre-selects that person's resume for tailoring and letters. Resumes can be renamed (e.g. to the person's name).
- **Not chosen (B, C):** no new broad sources (Adzuna/The Muse) and no looser title matching. So searches still only cover watchlist companies, and the person's search page says to add employers from their field on Companies.

## Live task status (Justin, 2026-12-20: "need some status / progress bars and animations for ongoing tasks")
- **What prompted it:** Justin's first cover letter failed with no visible trace. The first draft parsed but failed a check; the one allowed rewrite came back as invalid JSON; the item failed and the first draft was discarded. The page then flashed "LLM available", reusing the drain's OK message as an error, after blocking silently for the whole LLM round trip.
- **Fix in the letter:** if the rewrite can't be parsed, the first draft is kept and saved with its issues plus `rewrite_failed`, blocked like any draft with issues, so it's visible and editable.
- **Background tasks with live cards.** Cover letter, tailoring, resume parse (upload and "Parse now"), profile suggestion, Score now, "Find jobs" and profile "Run now" all start an in-memory task (`app/web/tasks.py`) and redirect at once with `?task=<id>`. The page shows a card that polls `/tasks/<id>/card` every 1.5 s (HTMX) and shows the stages: queued → checking the GPU PC → waking it (~30 s) → writing/parsing/tailoring/scoring → checking for invented facts → done, plus elapsed seconds.
  - Searches show a determinate bar (sources done / total), then "N of M scored".
  - LLM steps show a sliding indeterminate bar.
  - Done: a check pops in and an "Open …" button appears; pages that need new content (review, profile suggestion, job score) reload themselves (`HX-Refresh`).
  - Waiting (LLM unavailable): amber, with when it will run and a Retry button. Failed: red, with a plain-language reason and Retry.
  - Animations respect `prefers-reduced-motion`.
- **Activity:** a pill in the top bar ("N running" with a spinner, or "Idle"), polled every 4 s, links to `/tasks`, which lists running and recent tasks (last 40). Tasks are in memory only; after a service restart, cards say they're no longer tracked, while the DB (queue, letters, versions, runs) stays the record.
- **Plumbing:** `drain(progress=…)` and `LlmContext.stage()` report stages. `run_profile(progress=…)` reports sources done/total. `Runtime.spawn` hands work to the app's event loop (captured at startup), so sync routes, which FastAPI runs in a worker thread, can start tasks too. Score tasks drain one item at a time so the count is live.

## Aggregator of aggregators (Justin, 2026-12-20: options 1 + 2 + 3; any resume, any field, any place)
- **Declined:** anything that evades a site's restrictions (headless browsers, UA/fingerprint spoofing, proxies, captcha handling), and using CT 106's browser for it. SearXNG for discovery was offered as a later option (it scrapes search engines itself, and would need a CT 110 → CT 106 firewall rule); not built.
- **New ATS adapters:** SmartRecruiters (paged list; detail per pre-filtered posting, ≤ 40/run), Workable (widget API with details), Recruitee (`/api/offers/`), BambooHR (`/careers/list`; detail per pre-filtered posting, ≤ 30/run). All are ATS tier. ATS detection recognizes their board URLs. Shapes are from the public docs, verified live with `record-fixtures`/`fixture-diff` in CT 110.
- **Official job-search APIs:** Adzuna, CareerOneStop and USAJobs, aggregator tier, whatever the adapter claims (`JOB_API_HOSTS`).
  - Each profile run searches with the person's own titles near each of their locations: (title, place) pairs, at most 5 per API per run, one page of 50. "Bay Area" means 50 miles around San Francisco; no location or "US remote" means nationwide.
  - Descriptions are the APIs' snippets: the employer's page isn't fetched.
  - Because the API applied the radius, the location filter trusts it for those jobs (`raw.near`): Roseville passes a "Sacramento, CA" profile.
- **Secrets in requests:** API keys go in `secret_params`. They're appended to the query, or fill `{secret:name}` path placeholders, only when sending, so they're never in `fetch_log`, the cache key, cached metadata or messages, and never carried across a redirect. Bearer tokens go in headers, which aren't logged. Bug found by the tests: httpx's `params=` replaces the URL's query, so the fetcher appends instead.
- **User-Agent:** still one fixed honest UA. Adapters can't change it, except that USAJobs's terms require the registered contact email as the UA, so for `data.usajobs.gov` only, exactly `CONTACT_EMAIL` is allowed.
- **Missing keys:** a job-API source without its key sends nothing and reports `missing_key`. The Schedules page has a "Job search APIs" card with key status (yes/no), the free sign-up link and an on/off switch. `jobhound check` reports which keys are set.
- **Discovery loop:** after each job-API run, results whose link points at a supported ATS board (e.g. CareerOneStop → `boards.greenhouse.io/<slug>`) add that employer to the watchlist (`origin=discovered`) with that board as a source. No extra requests; at most `DISCOVERY_MAX_NEW_PER_DAY` (25) per local day. Excluded companies are never re-added. Adzuna links are Adzuna redirects, so they don't feed discovery.
- **Bulk import:** the Companies page textarea and `jobhound import-companies FILE`; one per line, `Company | URL`, a bare URL, or a bare name; up to 500 per run, run as a live task. Job-board URLs name the company from their slug and need no request; other URLs cost one careers-page request (watchlist budget).
- **Schedule:** the former Indeed job now runs every enabled aggregator source (Indeed + job APIs) per profile, daily (≥ 24 h), default 07:00.
- **robots.txt and keyed official APIs (Justin, 2026-12-20).** The first live check found `api.adzuna.com` and `data.usajobs.gov` both serve `User-agent: * / Disallow: /`. JobHound obeyed it, so no API request was sent and no key used. Justin chose to exempt keyed official APIs: for `JOB_API_HOSTS` only (fixed in code) and only when the request carries the key (secret params or an Authorization/Authorization-Key header), the provider's API terms govern instead of robots.txt. Budgets, delays, cache, block detection and the breaker still apply, and robots.txt remains mandatory for every website and board, keyed or not. Tests cover both sides.

## Delete and reorder (Justin, 2026-12-20)
- **Reorder:** `position` on `resume` and `search_profile` (migration 0005; existing rows start at 0 and tie-break by id). Up/down buttons renumber 0..n-1 and swap. The order drives the people picker, the Resumes and Profiles pages and the search dropdown; temporary profiles stay last.
- **Delete a search profile:** removes the profile and its matches, and cancels its queued/running LLM items (`cancelled`, `deleted_by_user`). Jobs stay, because other searches may share them; the scheduler re-syncs.
- **Delete a resume (person):** removes the resume, its versions, its cover letters (by `meta.resume_id` or version), its linked profiles and their matches, its stored profile suggestion, its queued LLM items, its uploaded file and its renders. If it was the default, the next resume in order becomes the default. Jobs stay.
- Both ask for confirmation in the browser, naming what will be removed (counts and search names); the flash message reports what was deleted. Run logs keep their profile ids, for history.

## LLM model pinned (another ops session, Justin-approved, 2026-12-19 ~19:25 PST)
- Ryzenous :8080 moved from llama-server to llama-swap (several models, listed alphabetically), so `LLM_MODEL=auto` would have picked the first id (Gemma). CT 110's env file now names the model: `LLM_MODEL='E:\models\qwen4-uncensored\OpenUncensored_Qwen4-35B-A3B-Uncensored-Q3_K_M.gguf'`, quoted because systemd strips unquoted backslashes (srt3-docs doc 17, change 11; backup `jobhound.env.bak-20261219-prellamaswap`). Verified 2026-12-20: the value survived every redeploy (`install.sh` never rewrites an existing env file), and the gateway's `/v1/models` offers exactly that id.
- The env example now defaults to `LLM_MODEL=qwen4-uncensored` with a note, instead of `auto`.
