# jobhound: rules for Claude Code

- Spec: SPEC.md (source of truth). Progress: PROGRESS.md. Decisions: DECISIONS.md. Read all three at the start of every session.
- Never fetch job sites, careers pages or ATS APIs from CT 102. Live runs only in CT 110 via `pct exec <id> -- jobhound … --summary-json`. Never read posting text, resumes or generated documents into context.
- Tests: `uv run pytest` (no network, no LLM; `system`-marked tests run in CT 110, this build's container). Don't start a phase with failing tests.
- One commit per phase on branch `claude-build`; push after every phase; never push to `main`. Remote: git@github-jobhound:justincherian/jobhound.git
- Hard limits in SPEC.md §4 are never raised in code or config.
- LLM: only through http://192.168.8.214:8080/v1; automatic work never in quiet hours (00:00-05:30), clicks may (Justin, 2026-12-19); no tools in JobHound's own LLM calls.
- No secrets in git. `.env` and `/etc/jobhound/jobhound.env` hold them; keys are entered by Justin.
- Cluster changes (create CT, firewall, anything on Ryzenous) need Justin's go-ahead first; record them in srt3-docs doc 16.
