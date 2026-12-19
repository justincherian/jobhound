"""Ashby Posting API: GET api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"""

from __future__ import annotations

from typing import Any

from app.sources.base import PreFilter, RawJob, SourceAdapter, keep_all, parse_dt

API = "https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"


def _salary(comp: dict[str, Any] | None) -> tuple[float | None, float | None, str | None]:
    for c in (comp or {}).get("summaryComponents") or []:
        if (c.get("compensationType") or "").lower() == "salary":
            mn, mx = c.get("minValue"), c.get("maxValue")
            interval = (c.get("interval") or "").upper()
            mult = 2080 if "HOUR" in interval else 1
            return (float(mn) * mult if mn else None, float(mx) * mult if mx else None, c.get("currencyCode"))
    return None, None, None


class AshbyAdapter(SourceAdapter):
    type = "ashby"
    kind = "ats"

    @staticmethod
    def domain_for(params: dict[str, Any]) -> str:
        return "api.ashbyhq.com"

    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]:
        slug = params["slug"]
        res = await self.fetcher.get(API.format(slug=slug), kind=self.kind)
        self.stats.pages += 1
        out: list[RawJob] = []
        for j in res.json().get("jobs", []) or []:
            self.stats.listed += 1
            if j.get("isListed") is False:
                self.stats.prefiltered_out += 1
                continue
            title = (j.get("title") or "").strip()
            loc = (j.get("location") or "").strip()
            if not title or not prefilter(title, loc):
                self.stats.prefiltered_out += 1
                continue
            smin, smax, cur = _salary(j.get("compensation"))
            hint = j.get("workplaceType") or ("Remote" if j.get("isRemote") else None)
            out.append(
                RawJob(
                    source_type=self.type,
                    external_id=str(j.get("id")),
                    title=title,
                    company_name=params.get("company"),
                    url=j.get("jobUrl") or "",
                    location_raw=loc,
                    description_html=j.get("descriptionHtml") or j.get("descriptionPlain"),
                    posted_at=parse_dt(j.get("publishedAt")),
                    salary_min=smin,
                    salary_max=smax,
                    currency=cur,
                    remote_hint=hint,
                    raw={"id": j.get("id"), "department": j.get("department"), "team": j.get("team"),
                         "employmentType": j.get("employmentType"),
                         "secondaryLocations": [s.get("location") for s in j.get("secondaryLocations") or []]},
                )
            )
        return out
