"""Official job-search APIs (Justin, 2026-12-20): keyword + location search across all employers.

Adzuna         GET api.adzuna.com/v1/api/jobs/us/search/1  (app_id/app_key as secret query params)
CareerOneStop  GET api.careeronestop.org/v1/jobsearch/{userId}/{kw}/{loc}/{radius}/0/0/0/{size}/{days}
               (US Dept. of Labor; Bearer token; userId as a secret path segment)
USAJobs        GET data.usajobs.gov/api/search  (Authorization-Key; User-Agent = the registered contact email)

All three run in the aggregator tier (60 requests/day per API, 4-8 s apart), one page per query, at most
MAX_QUERIES title queries per run. Keys come from the env file; a source without its key is skipped.
Descriptions are the APIs' snippets: the employer's own page is never fetched from here.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlencode

from app.sources.base import PreFilter, RawJob, SourceAdapter, keep_all, parse_dt

MAX_QUERIES = 5  # (title, location) pairs per API per run
RADIUS_MI = 50


def area(location: str) -> str:
    """A place the APIs geocode. 'Bay Area' -> 50 miles around San Francisco (SF, Peninsula, East Bay,
    San Jose). '' -> nationwide. Anything else (e.g. 'Sacramento, CA', 'Austin, TX') as given."""
    l = (location or "").strip()
    if "bay area" in l.lower():
        return "San Francisco, CA"
    if l.lower() in ("remote", "us remote", "remote us", "united states", "us", "usa", "anywhere"):
        return ""
    return l


def plan(params: dict[str, Any]) -> list[tuple[str, str]]:
    """(title, place) pairs: each of the person's locations (nationwide if none), titles first."""
    titles = [t for t in (params.get("queries") or []) if t]
    locs = params.get("locations") or ([params["location"]] if params.get("location") is not None else [""])
    places = list(dict.fromkeys(area(l) for l in locs)) or [""]
    pairs = [(t, p) for t in titles for p in places]
    return pairs[:MAX_QUERIES]


class MissingKey(ValueError):
    pass


class AdzunaAdapter(SourceAdapter):
    type = "adzuna"
    kind = "aggregator"

    @staticmethod
    def domain_for(params: dict[str, Any]) -> str:
        return "api.adzuna.com"

    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]:
        st = self.fetcher.settings
        if not (st.adzuna_app_id and st.adzuna_app_key.get_secret_value()):
            raise MissingKey("ADZUNA_APP_ID / ADZUNA_APP_KEY not set")
        secrets = {"app_id": st.adzuna_app_id, "app_key": st.adzuna_app_key.get_secret_value()}
        for q, place in plan(params):
            args = {"what_phrase": q, "results_per_page": 50, "max_days_old": 21, "sort_by": "date",
                    "content-type": "application/json"}
            if place:  # else nationwide
                args.update(where=place.split(",")[0], distance=RADIUS_MI)
            qs = urlencode(args)
            res = await self.fetcher.get(f"https://api.adzuna.com/v1/api/jobs/us/search/1?{qs}", kind=self.kind,
                                         secret_params=secrets)
            self.stats.pages += 1
            for j in (res.json() or {}).get("results") or []:
                self.stats.listed += 1
                title = (j.get("title") or "").strip()
                loc = (j.get("location") or {}).get("display_name") or ""
                if not title or not prefilter(title, ""):  # the API already applied the radius
                    self.stats.prefiltered_out += 1
                    continue
                predicted = str(j.get("salary_is_predicted", "0")) == "1"
                self.collected.append(RawJob(
                    source_type=self.type, external_id=str(j.get("id")), title=title,
                    company_name=(j.get("company") or {}).get("display_name"), url=j.get("redirect_url") or "",
                    location_raw=loc, description_html=j.get("description"), posted_at=parse_dt(j.get("created")),
                    salary_min=None if predicted else j.get("salary_min"),
                    salary_max=None if predicted else j.get("salary_max"), currency="USD" if not predicted else None,
                    raw={"id": j.get("id"), "contract_time": j.get("contract_time"), "via": "adzuna", "near": place}))
        return self.collected


class CareerOneStopAdapter(SourceAdapter):
    type = "careeronestop"
    kind = "aggregator"

    @staticmethod
    def domain_for(params: dict[str, Any]) -> str:
        return "api.careeronestop.org"

    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]:
        st = self.fetcher.settings
        uid, tok = st.careeronestop_user_id.get_secret_value(), st.careeronestop_token.get_secret_value()
        if not (uid and tok):
            raise MissingKey("CAREERONESTOP_USER_ID / CAREERONESTOP_TOKEN not set")
        for q, place in plan(params):
            loc = quote(place or "US", safe="")
            url = (f"https://api.careeronestop.org/v1/jobsearch/{{secret:uid}}/{quote(q, safe='')}/{loc}/{RADIUS_MI}"
                   f"/0/0/0/50/21")
            res = await self.fetcher.get(url, kind=self.kind, headers={"Authorization": f"Bearer {tok}"},
                                         secret_params={"{secret:uid}": uid})
            self.stats.pages += 1
            for j in (res.json() or {}).get("Jobs") or []:
                self.stats.listed += 1
                title = (j.get("JobTitle") or "").strip()
                where = j.get("Location") or ""
                if not title or not prefilter(title, ""):
                    self.stats.prefiltered_out += 1
                    continue
                self.collected.append(RawJob(
                    source_type=self.type, external_id=str(j.get("JvId")), title=title, company_name=j.get("Company"),
                    url=j.get("URL") or "", location_raw=where, description_html=None,
                    posted_at=parse_dt(_us_date(j.get("DatePosted"))), raw={"JvId": j.get("JvId"), "via": "careeronestop", "near": place}))
        return self.collected


def _us_date(v: Any) -> str | None:
    """CareerOneStop dates look like '12/18/2026' or ISO; return ISO or None."""
    if not v:
        return None
    s = str(v).strip()
    if "/" in s:
        try:
            m, d, y = s.split()[0].split("/")
            return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
        except ValueError:
            return None
    return s


class USAJobsAdapter(SourceAdapter):
    type = "usajobs"
    kind = "aggregator"

    @staticmethod
    def domain_for(params: dict[str, Any]) -> str:
        return "data.usajobs.gov"

    async def discover(self, params: dict[str, Any], prefilter: PreFilter = keep_all) -> list[RawJob]:
        st = self.fetcher.settings
        key = st.usajobs_api_key.get_secret_value()
        if not key:
            raise MissingKey("USAJOBS_API_KEY not set")
        headers = {"Authorization-Key": key, "User-Agent": st.contact_email, "Host": "data.usajobs.gov"}
        for q, place in plan(params):
            args = {"Keyword": q, "ResultsPerPage": 50, "DatePosted": 21}
            if place:
                args.update(LocationName=place, Radius=RADIUS_MI)
            qs = urlencode(args)
            res = await self.fetcher.get(f"https://data.usajobs.gov/api/search?{qs}", kind=self.kind, headers=headers)
            self.stats.pages += 1
            items = (((res.json() or {}).get("SearchResult") or {}).get("SearchResultItems")) or []
            for it in items:
                self.stats.listed += 1
                d = it.get("MatchedObjectDescriptor") or {}
                title = (d.get("PositionTitle") or "").strip()
                where = d.get("PositionLocationDisplay") or ""
                if not title or not prefilter(title, ""):
                    self.stats.prefiltered_out += 1
                    continue
                pay = (d.get("PositionRemuneration") or [{}])[0]
                yearly = pay.get("RateIntervalCode") in ("PA", "Per Year")
                details = ((d.get("UserArea") or {}).get("Details") or {})
                self.collected.append(RawJob(
                    source_type=self.type, external_id=str(d.get("PositionID") or it.get("MatchedObjectId")),
                    title=title, company_name=d.get("OrganizationName"), url=d.get("PositionURI") or "",
                    location_raw=where,
                    description_html="\n\n".join(x for x in (details.get("JobSummary"), d.get("QualificationSummary")) if x),
                    posted_at=parse_dt(d.get("PublicationStartDate")),
                    salary_min=float(pay["MinimumRange"]) if yearly and pay.get("MinimumRange") else None,
                    salary_max=float(pay["MaximumRange"]) if yearly and pay.get("MaximumRange") else None,
                    currency="USD" if yearly else None, raw={"via": "usajobs", "near": place}))
        return self.collected
