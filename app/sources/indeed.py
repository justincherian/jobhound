"""Indeed (aggregator): public search result pages only, under the aggregator limits (SPEC §4/§5).

GET https://www.indeed.com/jobs?q=...&l=...&start=0|10|20  (<= 3 pages per query per run)
Cards give title, company, location, snippet and job key. The full description
(GET /viewjob?jk=...) is fetched only for cards that pass the pre-filter, and each
fetch counts against the 60/day budget. If Indeed blocks, the breaker handles it;
techniques are never escalated.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlencode

from selectolax.lexbor import LexborHTMLParser

from app.fetch.errors import FetchError
from app.fetch.limits import MAX_PAGES_PER_AGGREGATOR_QUERY
from app.sources.base import PreFilter, RawJob, SourceAdapter, keep_all

BASE = "https://www.indeed.com"
PAGE_SIZE = 10
MAX_DETAILS_PER_RUN = 15

_MOSAIC = re.compile(r'window\.mosaic\.providerData\["mosaic-provider-jobcards"\]\s*=\s*(\{.*?\});\s*\n', re.S)


def _text(node) -> str:
    return " ".join(node.text(separator=" ").split()) if node is not None else ""


def parse_search(html: str) -> list[dict[str, Any]]:
    """Cards from a search page: [{jk, title, company, location, snippet, salary}]."""
    cards: list[dict[str, Any]] = []
    tree = LexborHTMLParser(html)
    for a in tree.css("a[data-jk]"):
        jk = a.attributes.get("data-jk")
        if not jk:
            continue
        card = a
        for _ in range(8):  # climb to the card container
            if card.parent is None or "job_seen_beacon" in (card.attributes.get("class") or "") or card.tag == "li":
                break
            card = card.parent
        title_el = a.css_first("span[title]") or a
        cards.append({
            "jk": jk,
            "title": (title_el.attributes.get("title") if title_el is not a else None) or _text(title_el),
            "company": _text(card.css_first('[data-testid="company-name"]')),
            "location": _text(card.css_first('[data-testid="text-location"]')),
            "snippet": _text(card.css_first('[data-testid="jobsnippet_footer"]') or card.css_first(".job-snippet")),
            "salary": _text(card.css_first('[data-testid="attribute_snippet_testid"]') or card.css_first(".salary-snippet-container")),
        })
    if cards:
        return _uniq(cards)
    # fallback: embedded JSON model
    m = _MOSAIC.search(html)
    if m:
        try:
            data = json.loads(m.group(1))
            results = data["metaData"]["mosaicProviderJobCardsModel"]["results"]
        except (ValueError, KeyError, TypeError):
            results = []
        for r in results:
            if r.get("jobkey"):
                cards.append({"jk": r["jobkey"], "title": r.get("title") or r.get("displayTitle") or "",
                              "company": r.get("company") or "", "location": r.get("formattedLocation") or "",
                              "snippet": r.get("snippet") or "",
                              "salary": ((r.get("salarySnippet") or {}).get("text") or "")})
    return _uniq(cards)


def _uniq(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen, out = set(), []
    for c in cards:
        if c["jk"] not in seen:
            seen.add(c["jk"])
            out.append(c)
    return out


def parse_detail(html: str) -> str | None:
    tree = LexborHTMLParser(html)
    node = tree.css_first("#jobDescriptionText")
    return node.html if node is not None else None


class IndeedAdapter(SourceAdapter):
    type = "indeed"
    kind = "aggregator"

    @staticmethod
    def domain_for(params: dict[str, Any]) -> str:
        return "www.indeed.com"

    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]:
        queries = params.get("queries") or []
        pages = min(int(params.get("pages", MAX_PAGES_PER_AGGREGATOR_QUERY)), MAX_PAGES_PER_AGGREGATOR_QUERY)
        loc = params.get("location", "")
        extra = {k: v for k, v in (("fromage", params.get("fromage")), ("sc", params.get("sc"))) if v}
        passing: list[dict[str, Any]] = []
        for q in queries:
            for page in range(pages):
                qs = urlencode({"q": q, "l": loc, **extra, "start": page * PAGE_SIZE})
                res = await self.fetcher.get(f"{BASE}/jobs?{qs}", kind=self.kind)
                self.stats.pages += 1
                cards = parse_search(res.text())
                for c in cards:
                    self.stats.listed += 1
                    if not c["title"] or not prefilter(c["title"], c["location"]):
                        self.stats.prefiltered_out += 1
                        continue
                    passing.append(c)
                if len(cards) < PAGE_SIZE:
                    break
        seen: set[str] = set()
        for c in passing:
            if c["jk"] in seen:
                continue
            seen.add(c["jk"])
            desc = None
            if self.stats.detail_fetches < MAX_DETAILS_PER_RUN:
                try:
                    det = await self.fetcher.get(f"{BASE}/viewjob?jk={c['jk']}", kind=self.kind)
                    self.stats.detail_fetches += 1
                    desc = parse_detail(det.text())
                except FetchError as e:
                    self.stats.err(f"detail_{e.status}")
            self.collected.append(RawJob(
                source_type=self.type,
                external_id=c["jk"],
                title=c["title"],
                company_name=c["company"] or None,
                url=f"{BASE}/viewjob?jk={c['jk']}",
                location_raw=c["location"],
                description_html=desc or " ".join(x for x in (c["snippet"], c["salary"]) if x),
                raw={"jk": c["jk"], "has_detail": bool(desc), "salary_snippet": bool(c["salary"])},
            ))
        return self.collected
