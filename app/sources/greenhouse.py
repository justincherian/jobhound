"""Greenhouse Job Board API: GET boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"""

from __future__ import annotations

from typing import Any

from app.sources.base import PreFilter, RawJob, SourceAdapter, keep_all, parse_dt

API = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"


class GreenhouseAdapter(SourceAdapter):
    type = "greenhouse"
    kind = "ats"

    @staticmethod
    def domain_for(params: dict[str, Any]) -> str:
        return "boards-api.greenhouse.io"

    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]:
        slug = params["slug"]
        res = await self.fetcher.get(API.format(slug=slug), kind=self.kind)
        self.stats.pages += 1
        data = res.json()
        out: list[RawJob] = []
        for j in data.get("jobs", []) or []:
            self.stats.listed += 1
            title = (j.get("title") or "").strip()
            loc = ((j.get("location") or {}).get("name") or "").strip()
            if not title or not prefilter(title, loc):
                self.stats.prefiltered_out += 1
                continue
            out.append(
                RawJob(
                    source_type=self.type,
                    external_id=str(j.get("id")),
                    title=title,
                    company_name=j.get("company_name") or params.get("company"),
                    url=j.get("absolute_url") or "",
                    location_raw=loc,
                    description_html=j.get("content"),
                    posted_at=parse_dt(j.get("first_published") or j.get("updated_at")),
                    raw={
                        "id": j.get("id"),
                        "requisition_id": j.get("requisition_id"),
                        "departments": [d.get("name") for d in j.get("departments") or []],
                        "offices": [o.get("name") for o in j.get("offices") or []],
                        "updated_at": j.get("updated_at"),
                    },
                )
            )
        return out
