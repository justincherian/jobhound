"""More public ATS job APIs (Justin, 2026-12-20: capture many more Bay Area companies, sanctioned APIs only).

SmartRecruiters  GET api.smartrecruiters.com/v1/companies/{id}/postings (paged), detail per pre-filtered posting
Workable         GET apply.workable.com/api/v1/widget/accounts/{slug}?details=true
Recruitee        GET {slug}.recruitee.com/api/offers/
BambooHR         GET {slug}.bamboohr.com/careers/list, detail /careers/{id}/detail for pre-filtered postings
Shapes from the public docs; verified live with record-fixtures / fixture-diff in CT 110.
"""

from __future__ import annotations

from typing import Any

from app.fetch.errors import FetchError
from app.sources.base import PreFilter, RawJob, SourceAdapter, keep_all, parse_dt


def _loc(*parts: Any) -> str:
    return ", ".join(str(p) for p in parts if p)


class SmartRecruitersAdapter(SourceAdapter):
    type = "smartrecruiters"
    kind = "ats"
    PAGE = 100
    MAX_PAGES = 5
    MAX_DETAILS = 40

    @staticmethod
    def domain_for(params: dict[str, Any]) -> str:
        return "api.smartrecruiters.com"

    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]:
        cid = params["slug"]
        base = f"https://api.smartrecruiters.com/v1/companies/{cid}/postings"
        items: list[dict[str, Any]] = []
        for page in range(self.MAX_PAGES):
            res = await self.fetcher.get(f"{base}?limit={self.PAGE}&offset={page * self.PAGE}", kind=self.kind)
            self.stats.pages += 1
            data = res.json() or {}
            content = data.get("content") or []
            items += content
            if len(content) < self.PAGE or len(items) >= int(data.get("totalFound") or 0):
                break
        for it in items:
            self.stats.listed += 1
            title = (it.get("name") or "").strip()
            l = it.get("location") or {}
            loc = "Remote" if l.get("remote") and not l.get("city") else _loc(l.get("city"), l.get("region"), l.get("country"))
            if not title or not prefilter(title, loc):
                self.stats.prefiltered_out += 1
                continue
            desc, url = "", f"https://jobs.smartrecruiters.com/{cid}/{it.get('id')}"
            if self.stats.detail_fetches < self.MAX_DETAILS:
                try:
                    det = (await self.fetcher.get(f"{base}/{it.get('id')}", kind=self.kind)).json() or {}
                    self.stats.detail_fetches += 1
                    secs = ((det.get("jobAd") or {}).get("sections") or {})
                    desc = "\n".join((secs.get(k) or {}).get("text") or "" for k in
                                     ("jobDescription", "qualifications", "additionalInformation"))
                    url = det.get("postingUrl") or url
                except FetchError as e:
                    self.stats.err(f"detail_{e.status}")
            self.collected.append(RawJob(
                source_type=self.type, external_id=str(it.get("id")), title=title,
                company_name=(it.get("company") or {}).get("name") or params.get("company"), url=url,
                location_raw=loc, description_html=desc, posted_at=parse_dt(it.get("releasedDate")),
                remote_hint="remote" if l.get("remote") else None,
                raw={"id": it.get("id"), "refNumber": it.get("refNumber")}))
        return self.collected


class WorkableAdapter(SourceAdapter):
    type = "workable"
    kind = "ats"

    @staticmethod
    def domain_for(params: dict[str, Any]) -> str:
        return "apply.workable.com"

    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]:
        slug = params["slug"]
        res = await self.fetcher.get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true",
                                     kind=self.kind)
        self.stats.pages += 1
        data = res.json() or {}
        for j in data.get("jobs") or []:
            self.stats.listed += 1
            title = (j.get("title") or "").strip()
            loc = "Remote" if j.get("telecommuting") and not j.get("city") else _loc(j.get("city"), j.get("state"), j.get("country"))
            if not title or not prefilter(title, loc):
                self.stats.prefiltered_out += 1
                continue
            self.collected.append(RawJob(
                source_type=self.type, external_id=str(j.get("shortcode") or j.get("id")), title=title,
                company_name=data.get("name") or params.get("company"), url=j.get("url") or j.get("application_url") or "",
                location_raw=loc, description_html=j.get("description"),
                posted_at=parse_dt(j.get("published_on") or j.get("created_at")),
                remote_hint="remote" if j.get("telecommuting") else None,
                raw={"shortcode": j.get("shortcode"), "department": j.get("department"),
                     "employment_type": j.get("employment_type")}))
        return self.collected


class RecruiteeAdapter(SourceAdapter):
    type = "recruitee"
    kind = "ats"

    @staticmethod
    def domain_for(params: dict[str, Any]) -> str:
        return f"{params['slug'].lower()}.recruitee.com"

    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]:
        slug = params["slug"]
        res = await self.fetcher.get(f"https://{slug}.recruitee.com/api/offers/", kind=self.kind)
        self.stats.pages += 1
        for o in (res.json() or {}).get("offers") or []:
            self.stats.listed += 1
            title = (o.get("title") or "").strip()
            loc = "Remote" if o.get("remote") and not o.get("city") else (o.get("location") or _loc(o.get("city"), o.get("country")))
            if not title or not prefilter(title, loc):
                self.stats.prefiltered_out += 1
                continue
            sal = o.get("salary") or {}
            self.collected.append(RawJob(
                source_type=self.type, external_id=str(o.get("id")), title=title,
                company_name=o.get("company_name") or params.get("company"), url=o.get("careers_url") or "",
                location_raw=loc, description_html=(o.get("description") or "") + "\n" + (o.get("requirements") or ""),
                posted_at=parse_dt(o.get("published_at") or o.get("created_at")),
                salary_min=float(sal["min"]) if sal.get("min") else None,
                salary_max=float(sal["max"]) if sal.get("max") else None,
                currency=sal.get("currency"), remote_hint="remote" if o.get("remote") else None,
                raw={"id": o.get("id"), "department": o.get("department")}))
        return self.collected


class BambooHRAdapter(SourceAdapter):
    type = "bamboohr"
    kind = "ats"
    MAX_DETAILS = 30

    @staticmethod
    def domain_for(params: dict[str, Any]) -> str:
        return f"{params['slug'].lower()}.bamboohr.com"

    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]:
        slug = params["slug"]
        base = f"https://{slug}.bamboohr.com/careers"
        res = await self.fetcher.get(f"{base}/list", kind=self.kind)
        self.stats.pages += 1
        for j in (res.json() or {}).get("result") or []:
            self.stats.listed += 1
            title = (j.get("jobOpeningName") or "").strip()
            l = j.get("location") or {}
            loc = "Remote" if j.get("isRemote") and not l.get("city") else _loc(l.get("city"), l.get("state"))
            if not title or not prefilter(title, loc):
                self.stats.prefiltered_out += 1
                continue
            desc, url, posted = "", f"{base}/{j.get('id')}", None
            if self.stats.detail_fetches < self.MAX_DETAILS:
                try:
                    det = ((await self.fetcher.get(f"{base}/{j.get('id')}/detail", kind=self.kind)).json() or {})
                    self.stats.detail_fetches += 1
                    op = (det.get("result") or {}).get("jobOpening") or {}
                    desc, url, posted = op.get("description") or "", op.get("jobOpeningShareUrl") or url, op.get("datePosted")
                except FetchError as e:
                    self.stats.err(f"detail_{e.status}")
            self.collected.append(RawJob(
                source_type=self.type, external_id=str(j.get("id")), title=title, company_name=params.get("company"),
                url=url, location_raw=loc, description_html=desc, posted_at=parse_dt(posted),
                remote_hint="remote" if j.get("isRemote") else None,
                raw={"id": j.get("id"), "department": j.get("departmentLabel")}))
        return self.collected
