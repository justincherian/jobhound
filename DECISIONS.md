# DECISIONS (claude-build)

Where SPEC.md was ambiguous, the simpler option was picked and written down here (SPEC preamble).

## P0
- **uv in CT 102 (user space).** CT 102 had no uv and no pip. Installed uv **0.13.12** (newest release ≥ 14 days old on 2026-12-19) from the astral-sh GitHub release tarball, sha256 `0bc2e0afabc7791518b20545e54bc5dec8c401b4063ce4b5060133a73210f8ee` verified against the release's `.sha256`, into `~/.local/bin`. Undo: `rm ~/.local/bin/uv ~/.local/bin/uvx`.
- **Python:** system `/usr/bin/python3` 3.11.2 (same minor as Debian 12 in the deploy CT); `tool.uv.python-preference = "system"`.
- **Package name** `app` (SPEC §2 layout), installed as the `jobhound` distribution with a `jobhound` console script.
- **P0 acceptance "pytest runs (0 tests)":** pytest exits 5 ("no tests collected") at P0; that counts as passing for P0 only.
- **Network guard:** `tests/conftest.py` makes every non-loopback socket connect raise, so a test that accidentally reaches the network fails rather than fetching.
