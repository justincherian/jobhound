"""Watchlist HTML: for companies with no known ATS, fetch the careers page once a day,
extract job links generically (anchor text + URL patterns), and fetch details only for
keyword matches (SPEC §5). Budget: 20/day per domain (watchlist)."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser

from app.fetch.errors import FetchError
from app.sources.base import PreFilter, RawJob, SourceAdapter, keep_all

MAX_DETAILS_PER_RUN = 10
_JOB_URL = re.compile(r"(/jobs?/|/careers?/.+|/positions?/|/openings?/|/vacanc|/requisition|/postings?/|[?&](gh_jid|jobid|job_id|jid|req)=)", re.I)
_SKIP_TEXT = re.compile(r"^(apply|apply now|learn more|read more|view all|see all|careers|jobs|open roles|all jobs|"
                        r"back|next|previous|home|login|sign in|benefits|culture|privacy|terms)$", re.I)
_ATS_HOSTS = re.compile(r"(greenhouse\.io|lever\.co|ashbyhq\.com|myworkdayjobs\.com)", re.I)


def _registrable(host: str) -> str:
    parts = host.lower().split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host.lower()


def extract_links(html: str, base_url: str) -> tuple[list[dict[str, str]], int]:
    """[(title, url)] that look like job postings on the same site; plus a count of ATS links seen."""
    tree = LexborHTMLParser(html)
    site = _registrable(urlsplit(base_url).hostname or "")
    out, seen, ats_links = [], set(), 0
    for a in tree.css("a[href]"):
        href = (a.attributes.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "javascript:", "tel:")):
            continue
        url = urljoin(base_url, href).split("#")[0]
        host = urlsplit(url).hostname or ""
        if _ATS_HOSTS.search(host):
            ats_links += 1
            continue
        if _registrable(host) != site or url.rstrip("/") == base_url.rstrip("/"):
            continue
        text = " ".join(a.text(separator=" ").split())
        if not (5 <= len(text) <= 120) or _SKIP_TEXT.match(text):
            continue
        if not _JOB_URL.search(urlsplit(url).path + ("?" + urlsplit(url).query if urlsplit(url).query else "")):
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append({"title": text, "url": url})
    return out, ats_links


def main_content(html: str) -> str:
    tree = LexborHTMLParser(html)
    for sel in ("main", "article", '[role="main"]', "#content", ".job-description", "body"):
        node = tree.css_first(sel)
        if node is not None:
            for t in node.css("script, style, nav, header, footer, form"):
                t.decompose()
            return node.html or ""
    return ""


class WatchlistAdapter(SourceAdapter):
    type = "watchlist_html"
    kind = "watchlist"

    @staticmethod
    def domain_for(params: dict[str, Any]) -> str:
        return (urlsplit(params["careers_url"]).hostname or "").lower()

    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]:
        careers = params["careers_url"]
        res = await self.fetcher.get(careers, kind=self.kind)
        self.stats.pages += 1
        links, ats_links = extract_links(res.text(), res.final_url or careers)
        if ats_links:
            self.stats.err("ats_links_seen")  # hint: re-run ATS detection for this company
        for link in links:
            self.stats.listed += 1
            if not prefilter(link["title"], ""):
                self.stats.prefiltered_out += 1
                continue
            if self.stats.detail_fetches >= MAX_DETAILS_PER_RUN:
                self.stats.err("detail_cap")
                break
            try:
                det = await self.fetcher.get(link["url"], kind=self.kind)
            except FetchError as e:
                self.stats.err(f"detail_{e.status}")
                continue
            self.stats.detail_fetches += 1
            self.collected.append(RawJob(
                source_type=self.type,
                external_id=link["url"],
                title=link["title"],
                company_name=params.get("company"),
                url=link["url"],
                location_raw=None,
                description_html=main_content(det.text()),
                raw={"careers_url": careers},
            ))
        return self.collected
