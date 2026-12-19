"""Lever Postings API: GET api.lever.co/v0/postings/{slug}?mode=json (paged with skip/limit)."""

from __future__ import annotations

from typing import Any

from app.sources.base import PreFilter, RawJob, SourceAdapter, keep_all, parse_dt

API = "https://api.lever.co/v0/postings/{slug}?mode=json&skip={skip}&limit={limit}"
PAGE = 100
MAX_PAGES = 5


class LeverAdapter(SourceAdapter):
    type = "lever"
    kind = "ats"

    @staticmethod
    def domain_for(params: dict[str, Any]) -> str:
        return "api.lever.co"

    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]:
        slug = params["slug"]
        out: list[RawJob] = []
        for page in range(MAX_PAGES):
            res = await self.fetcher.get(API.format(slug=slug, skip=page * PAGE, limit=PAGE), kind=self.kind)
            self.stats.pages += 1
            items = res.json() or []
            for p in items:
                self.stats.listed += 1
                cats = p.get("categories") or {}
                title = (p.get("text") or "").strip()
                loc = (cats.get("location") or "").strip()
                if not title or not prefilter(title, loc):
                    self.stats.prefiltered_out += 1
                    continue
                parts = [p.get("description") or ""]
                for lst in p.get("lists") or []:
                    parts.append(f"<h3>{lst.get('text', '')}</h3><ul>{lst.get('content', '')}</ul>")
                parts.append(p.get("additional") or "")
                sal = p.get("salaryRange") or {}
                smin, smax = sal.get("min"), sal.get("max")
                if sal and (sal.get("interval") or "").lower().startswith("per-hour") and smin and smax:
                    smin, smax = smin * 2080, smax * 2080
                out.append(
                    RawJob(
                        source_type=self.type,
                        external_id=str(p.get("id")),
                        title=title,
                        company_name=params.get("company"),
                        url=p.get("hostedUrl") or "",
                        location_raw=loc,
                        description_html="\n".join(parts),
                        posted_at=parse_dt(p.get("createdAt")),
                        salary_min=float(smin) if smin else None,
                        salary_max=float(smax) if smax else None,
                        currency=sal.get("currency") if sal else None,
                        remote_hint=p.get("workplaceType"),
                        raw={"id": p.get("id"), "team": cats.get("team"), "commitment": cats.get("commitment"),
                             "department": cats.get("department"), "allLocations": cats.get("allLocations"),
                             "country": p.get("country")},
                    )
                )
            if len(items) < PAGE:
                break
        return out
