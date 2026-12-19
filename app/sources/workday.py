"""Workday CXS: POST https://{host}/wday/cxs/{tenant}/{site}/jobs (paged, searchText),
then GET https://{host}/wday/cxs/{tenant}/{site}{externalPath} for postings that pass the pre-filter."""

from __future__ import annotations

from typing import Any

from app.fetch.errors import FetchError
from app.sources.base import PreFilter, RawJob, SourceAdapter, keep_all, parse_dt

PAGE = 20  # Workday's maximum page size
MAX_PAGES = 5  # <= 100 listings per search per run (DECISIONS P3)


def split_slug(params: dict[str, Any]) -> tuple[str, str, str]:
    host = params["host"]
    tenant = params.get("tenant") or host.split(".")[0]
    return host, tenant, params["site"]


class WorkdayAdapter(SourceAdapter):
    type = "workday"
    kind = "ats"

    @staticmethod
    def domain_for(params: dict[str, Any]) -> str:
        host = params["host"].lower()
        if not (host.endswith(".myworkdayjobs.com") or host == "myworkdayjobs.com"):
            raise ValueError("workday host must be *.myworkdayjobs.com")
        return host

    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]:
        self.domain_for(params)  # validates the host
        host, tenant, site = split_slug(params)
        base = f"https://{host}/wday/cxs/{tenant}/{site}"
        search = params.get("search_text", "")
        listings: list[dict[str, Any]] = []
        total = None
        for page in range(MAX_PAGES):
            body = {"appliedFacets": {}, "limit": PAGE, "offset": page * PAGE, "searchText": search}
            res = await self.fetcher.get(f"{base}/jobs", kind=self.kind, method="POST", json=body)
            self.stats.pages += 1
            data = res.json()
            if total is None:
                total = int(data.get("total") or 0)  # later pages may report total=0
            items = data.get("jobPostings") or []
            listings.extend(items)
            if not items or len(items) < PAGE or (page + 1) * PAGE >= total:
                break
        for it in listings:
            self.stats.listed += 1
            title = (it.get("title") or "").strip()
            loc = (it.get("locationsText") or "").strip()
            path = it.get("externalPath")
            if not title or not path or not prefilter(title, loc):
                self.stats.prefiltered_out += 1
                continue
            try:
                det = await self.fetcher.get(f"{base}{path}", kind=self.kind)
            except FetchError as e:
                self.stats.err(f"detail_{e.status}")
                continue
            self.stats.detail_fetches += 1
            info = (det.json() or {}).get("jobPostingInfo") or {}
            org = ((det.json() or {}).get("hiringOrganization") or {}).get("name")
            self.collected.append(
                RawJob(
                    source_type=self.type,
                    external_id=str(info.get("jobReqId") or info.get("id") or path),
                    title=(info.get("title") or title).strip(),
                    company_name=params.get("company") or org,
                    url=info.get("externalUrl") or f"https://{host}/{site}{path}",
                    location_raw=info.get("location") or loc,
                    description_html=info.get("jobDescription"),
                    posted_at=parse_dt(info.get("startDate")),
                    remote_hint=info.get("remoteType"),
                    raw={"externalPath": path, "jobReqId": info.get("jobReqId"), "timeType": info.get("timeType"),
                         "postedOn": info.get("postedOn") or it.get("postedOn")},
                )
            )
        return self.collected
