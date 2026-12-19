"""`record-fixtures <source>` / `fixture-diff <source>` (SPEC §0 rule 5, §15 D4).

record-fixtures: run one adapter through the normal politeness layer (robots, budgets, delays,
cache) with a hard request cap (default 5), saving each response body inside the JobHound CT under
{data_dir}/recorded/<source>/. Prints only counts, status codes, bytes, domains.

fixture-diff: compares the SHAPE of the recorded responses with the synthetic test fixtures:
JSON key paths (missing / extra) for ATS APIs; for HTML sources, which parsed fields come out
non-empty. Prints only field paths and counts, never values or posting text.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from app.config import Settings
from app.fetch.fetcher import FetchResult, Fetcher

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
SYNTHETIC = {
    "greenhouse": {"list": "greenhouse/acme_jobs.json"},
    "lever": {"list": "lever/zephyr_p1.json"},
    "ashby": {"list": "ashby/kestrel_board.json"},
    "workday": {"list": "workday/list_p1.json", "detail": "workday/detail_R1001.json"},
    "indeed": {"list": "indeed/search_full.html", "detail": "indeed/viewjob.html"},
    "watchlist_html": {"list": "watchlist/careers.html"},
    "smartrecruiters": {"list": "smartrecruiters/list.json", "detail": "smartrecruiters/detail.json"},
    "workable": {"list": "workable/account.json"},
    "recruitee": {"list": "recruitee/offers.json"},
    "bamboohr": {"list": "bamboohr/list.json", "detail": "bamboohr/detail.json"},
    "adzuna": {"list": "adzuna/search.json"},
    "careeronestop": {"list": "careeronestop/search.json"},
    "usajobs": {"list": "usajobs/search.json"},
}


class RecordingCapReached(Exception):
    pass


class RecordingFetcher(Fetcher):
    """A Fetcher that saves every response and stops after `cap` network requests."""

    def __init__(self, *a, out_dir: Path, cap: int, **kw) -> None:
        super().__init__(*a, **kw)
        self.out_dir = out_dir
        self.cap = cap
        self.records: list[dict[str, Any]] = []
        out_dir.mkdir(parents=True, exist_ok=True)

    async def get(self, url: str, **kw) -> FetchResult:
        if sum(1 for r in self.records if not r["from_cache"]) >= self.cap:
            raise RecordingCapReached()
        res = await super().get(url, **kw)
        n = len(self.records) + 1
        ext = "json" if "json" in (res.content_type or "") else "html"
        name = f"{n:02d}_{hashlib.sha256(url.encode()).hexdigest()[:8]}.{ext}"
        (self.out_dir / name).write_bytes(res.body)
        self.records.append({"file": name, "status": res.status, "bytes": len(res.body), "from_cache": res.from_cache,
                             "kind": "detail" if self.records else "list", "content_type": res.content_type})
        return res


async def record(settings: Settings, sm, source_type: str, params: dict[str, Any], *, cap: int = 5,
                 transport=None, clock=None) -> dict[str, Any]:
    from app.fetch.errors import Blocked, FetchError, FetchRefused
    from app.sources import ADAPTERS

    cap = max(1, min(cap, 20))
    out = settings.data_dir / "recorded" / source_type
    for old in out.glob("*"):
        old.unlink()
    f = RecordingFetcher(settings, sm, out_dir=out, cap=cap, transport=transport, clock=clock)
    adapter = ADAPTERS[source_type](f)
    status = "ok"
    try:
        await adapter.discover(params)
    except RecordingCapReached:
        status = "cap_reached"
    except FetchRefused as e:
        status = e.reason
    except Blocked as e:
        status = f"blocked:{e.kind}"
    except FetchError as e:
        status = f"fetch_error:{e.status}"
    finally:
        await f.aclose()
    (out / "index.json").write_text(json.dumps(f.records, indent=1))
    return {"source": source_type, "status": status, "domain": adapter.domain_for(params),
            "requests": sum(1 for r in f.records if not r["from_cache"]), "cache_hits": sum(r["from_cache"] for r in f.records),
            "statuses": sorted({r["status"] for r in f.records}), "bytes": sum(r["bytes"] for r in f.records),
            "files": len(f.records)}


# ------------------------------------------------------------------ shape diff
def key_paths(obj: Any, prefix: str = "") -> set[str]:
    paths: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{prefix}.{k}" if prefix else str(k)
            paths.add(p)
            paths |= key_paths(v, p)
    elif isinstance(obj, list):
        p = f"{prefix}[]"
        for v in obj[:50]:
            paths |= key_paths(v, p)
    return paths


def _html_shape(source_type: str, kind: str, html: str) -> set[str]:
    """Which parsed fields come out non-empty (field names only)."""
    if source_type == "indeed":
        from app.sources.indeed import parse_detail, parse_search

        if kind == "detail":
            return {"description"} if parse_detail(html) else set()
        cards = parse_search(html)
        fields = {f"cards[].{k}" for c in cards for k, v in c.items() if v}
        return fields | ({"cards"} if cards else set())
    if source_type == "watchlist_html":
        from app.sources.watchlist import extract_links

        links, ats = extract_links(html, "https://example.invalid/careers")
        return ({"links[].title", "links[].url"} if links else set()) | ({"ats_links"} if ats else set())
    return set()


def diff(settings: Settings, source_type: str) -> dict[str, Any]:
    rec_dir = settings.data_dir / "recorded" / source_type
    index = json.loads((rec_dir / "index.json").read_text()) if (rec_dir / "index.json").exists() else []
    if not index:
        return {"source": source_type, "status": "nothing_recorded"}
    out: dict[str, Any] = {"source": source_type, "status": "ok", "compared": {}}
    for kind, rel in SYNTHETIC.get(source_type, {}).items():
        recs = [r for r in index if r["kind"] == kind and r["status"] == 200]
        if not recs:
            out["compared"][kind] = {"recorded": 0}
            continue
        fx = (FIXTURES / rel).read_text()
        if rel.endswith(".json"):
            want = key_paths(json.loads(fx))
            got: set[str] = set()
            for r in recs:
                try:
                    got |= key_paths(json.loads((rec_dir / r["file"]).read_bytes()))
                except ValueError:
                    out["status"] = "recorded_not_json"
        else:
            want = _html_shape(source_type, kind, fx)
            got = set()
            for r in recs:
                got |= _html_shape(source_type, kind, (rec_dir / r["file"]).read_text(errors="replace"))
        out["compared"][kind] = {"recorded": len(recs), "missing": sorted(want - got), "extra": sorted(got - want)[:200]}
    out["differs"] = any(c.get("missing") for c in out["compared"].values())
    return out
