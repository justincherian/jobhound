"""More ATS adapters, official job-search APIs, secret handling, discovery, bulk import (2026-12-20)."""

from __future__ import annotations

import random

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.db import session_scope
from app.fetch.fetcher import Fetcher
from app.fetch.limits import effective_kind
from app.models import Company, FetchLog, Job, SearchProfile, Source
from app.pipeline.dedupe import ingest
from app.pipeline.filters import apply_filters
from app.pipeline.runner import run_source
from app.seed import import_companies, parse_bulk
from app.sources.job_apis import AdzunaAdapter, CareerOneStopAdapter, USAJobsAdapter, plan
from app.sources.more_ats import BambooHRAdapter, RecruiteeAdapter, SmartRecruitersAdapter, WorkableAdapter
from tests.conftest import fixture_json

ALL = lambda t, l: True  # noqa: E731
NET = lambda t, l: "network" in t.lower() or "systems admin" in t.lower() or "help desk" in t.lower() or "mechanical" in t.lower()  # noqa: E731


@pytest.fixture
async def keyed(migrated, sm, clock, mock):
    s = migrated.model_copy(update={"adzuna_app_id": "id123", "adzuna_app_key": SecretStr("SECRETKEY"),
                                    "careeronestop_user_id": SecretStr("UIDSECRET"),
                                    "careeronestop_token": SecretStr("TOKSECRET"), "usajobs_api_key": SecretStr("USAKEY")})
    f = Fetcher(s, sm, clock=clock, rng=random.Random(1))
    yield f
    await f.aclose()


# ------------------------------------------------------------------ new ATS adapters
async def test_smartrecruiters(fetcher, mock):
    base = "https://api.smartrecruiters.com/v1/companies/BoltNetworks/postings"
    mock.get(url__startswith=f"{base}?").mock(return_value=httpx.Response(200, json=fixture_json("smartrecruiters/list.json")))
    det = mock.get(f"{base}/744000011111111").mock(return_value=httpx.Response(200, json=fixture_json("smartrecruiters/detail.json")))
    a = SmartRecruitersAdapter(fetcher)
    jobs = await a.discover({"slug": "BoltNetworks"}, NET)
    assert [j.title for j in jobs] == ["Senior Network Engineer"] and det.call_count == 1
    assert "BGP" in jobs[0].description_html and jobs[0].company_name == "Bolt Networks"
    assert jobs[0].url.startswith("https://jobs.smartrecruiters.com/BoltNetworks/")


async def test_workable(fetcher, mock):
    mock.get(url__startswith="https://apply.workable.com/api/v1/widget/accounts/kestrel").mock(
        return_value=httpx.Response(200, json=fixture_json("workable/account.json")))
    jobs = await WorkableAdapter(fetcher).discover({"slug": "kestrel"}, NET)
    assert {j.title for j in jobs} == {"Systems Administrator", "Help Desk Analyst"}
    remote = [j for j in jobs if j.title == "Help Desk Analyst"][0]
    assert remote.location_raw == "Remote" and remote.remote_hint == "remote"


async def test_recruitee(fetcher, mock):
    mock.get("https://voltcraft.recruitee.com/api/offers/").mock(
        return_value=httpx.Response(200, json=fixture_json("recruitee/offers.json")))
    jobs = await RecruiteeAdapter(fetcher).discover({"slug": "voltcraft"}, NET)
    assert jobs[0].salary_min == 120000 and "GD&amp;T" in jobs[0].description_html


async def test_bamboohr_details_only_for_matches(fetcher, mock):
    mock.get("https://riverside.bamboohr.com/careers/list").mock(return_value=httpx.Response(200, json=fixture_json("bamboohr/list.json")))
    d31 = mock.get("https://riverside.bamboohr.com/careers/31/detail").mock(return_value=httpx.Response(200, json=fixture_json("bamboohr/detail.json")))
    d32 = mock.get("https://riverside.bamboohr.com/careers/32/detail").mock(return_value=httpx.Response(200, json={}))
    jobs = await BambooHRAdapter(fetcher).discover({"slug": "riverside"}, NET)
    assert [j.title for j in jobs] == ["Network Administrator"] and d31.call_count == 1 and d32.call_count == 0
    assert jobs[0].url == "https://riverside.bamboohr.com/careers/31"


@pytest.mark.parametrize("host,claimed,kind", [("api.smartrecruiters.com", "ats", "ats"), ("riverside.bamboohr.com", "ats", "ats"),
                                               ("api.adzuna.com", "ats", "aggregator"), ("data.usajobs.gov", "watchlist", "aggregator")])
def test_host_tiers(host, claimed, kind):
    assert effective_kind(host, claimed) == kind


# ------------------------------------------------------------------ job APIs
def test_plan_locations():
    assert plan({"queries": ["A", "B"], "locations": ["Bay Area", "Sacramento, CA"]}) == [
        ("A", "San Francisco, CA"), ("A", "Sacramento, CA"), ("B", "San Francisco, CA"), ("B", "Sacramento, CA")]
    assert plan({"queries": ["A"], "locations": []}) == [("A", "")]
    assert plan({"queries": ["A"], "locations": ["US remote"]}) == [("A", "")]
    assert len(plan({"queries": list("ABCDEFG"), "locations": ["X, CA"]})) == 5


async def test_adzuna_key_never_logged_or_cached(keyed, mock, sm):
    route = mock.get(url__startswith="https://api.adzuna.com/v1/api/jobs/us/search/1").mock(
        return_value=httpx.Response(200, json=fixture_json("adzuna/search.json")))
    jobs = await AdzunaAdapter(keyed).discover({"queries": ["Network Engineer"], "locations": ["Sacramento, CA"]}, NET)
    sent = str(route.calls[0].request.url)
    assert "app_key=SECRETKEY" in sent and "app_id=id123" in sent and "where=Sacramento" in sent
    with session_scope(sm) as s:
        urls = [r.url for r in s.scalars(select(FetchLog))]
    assert urls and all("SECRET" not in u and "id123" not in u for u in urls)
    cache_files = list((keyed.settings.data_dir / "http_cache").rglob("*.json"))
    assert cache_files and all("SECRETKEY" not in p.read_text() for p in cache_files)
    assert len(jobs) == 2 and jobs[1].salary_min is None  # predicted salary ignored
    assert jobs[0].raw["near"] == "Sacramento, CA"


async def test_adzuna_nationwide_without_location(keyed, mock):
    route = mock.get(url__startswith="https://api.adzuna.com/").mock(return_value=httpx.Response(200, json={"results": []}))
    await AdzunaAdapter(keyed).discover({"queries": ["Mechanical Engineer"], "locations": []}, NET)
    assert "where=" not in str(route.calls[0].request.url)


async def test_careeronestop_secret_path_and_bearer(keyed, mock, sm):
    route = mock.get(url__startswith="https://api.careeronestop.org/v1/jobsearch/UIDSECRET/").mock(
        return_value=httpx.Response(200, json=fixture_json("careeronestop/search.json")))
    jobs = await CareerOneStopAdapter(keyed).discover({"queries": ["Network Engineer"], "locations": ["Sacramento, CA"]}, NET)
    req = route.calls[0].request
    assert req.headers["authorization"] == "Bearer TOKSECRET"
    with session_scope(sm) as s:
        assert all("UIDSECRET" not in r.url for r in s.scalars(select(FetchLog)))
    assert [j.title for j in jobs] == ["Network Engineer II"] and jobs[0].posted_at.isoformat().startswith("2026-12-16")


async def test_usajobs_user_agent_is_the_contact_email(keyed, mock):
    route = mock.get(url__startswith="https://data.usajobs.gov/api/search").mock(
        return_value=httpx.Response(200, json=fixture_json("usajobs/search.json")))
    jobs = await USAJobsAdapter(keyed).discover({"queries": ["IT Specialist"], "locations": ["Sacramento, CA"]}, ALL)
    h = route.calls[0].request.headers
    assert h["user-agent"] == "test@example.invalid" and h["authorization-key"] == "USAKEY"
    assert jobs[0].salary_min == 98000 and "medical center network" in jobs[0].description_html


async def test_other_hosts_cannot_change_the_user_agent(fetcher, mock):
    r = mock.get("https://boards-api.greenhouse.io/v1/x").mock(return_value=httpx.Response(200, json={}))
    await fetcher.get("https://boards-api.greenhouse.io/v1/x", kind="ats", headers={"User-Agent": "Mozilla/5.0 Chrome"})
    assert r.calls[0].request.headers["user-agent"].startswith("JobHound/1.0")


async def test_missing_key_sends_nothing(fetcher, mock, sm):
    with session_scope(sm) as s:
        src = Source(type="adzuna", name="Adzuna", config={"queries": ["x"]})
        s.add(src)
        s.flush()
        sid = src.id
    res = await run_source(sm, fetcher, sid)
    assert res["status"] == "missing_key"
    assert not [c for c in mock.calls if "adzuna" in str(c.request.url)]


# ------------------------------------------------------------------ near-filter + discovery
def test_api_radius_trusted_for_location(migrated):
    job = Job(fingerprint="x", title="Network Engineer", location_raw="Roseville, Placer County", raw={"near": "Sacramento, CA"})
    ok = apply_filters(job, None, {"locations": ["Sacramento, CA"]}, {}, excluded_names=set(), now=__import__("datetime").datetime(2026, 12, 20))
    assert ok.passed
    other = apply_filters(job, None, {"locations": ["Bay Area"]}, {}, excluded_names=set(), now=__import__("datetime").datetime(2026, 12, 20))
    assert "location" in other.reasons


async def test_discovery_adds_ats_employers_from_api_results(keyed, mock, sm):
    mock.get(url__startswith="https://api.careeronestop.org/").mock(
        return_value=httpx.Response(200, json=fixture_json("careeronestop/search.json")))
    mock.get(url__startswith="https://api.adzuna.com/").mock(
        return_value=httpx.Response(200, json=fixture_json("adzuna/search.json")))
    with session_scope(sm) as s:
        a = Source(type="careeronestop", name="COS", config={"queries": ["Network Engineer"], "locations": ["Sacramento, CA"]})
        b = Source(type="adzuna", name="Adzuna", config={"queries": ["Network Engineer"], "locations": ["Sacramento, CA"]})
        s.add_all([a, b])
        s.flush()
        ids = (a.id, b.id)
    r1 = await run_source(sm, keyed, ids[0], prefilter=NET)
    r2 = await run_source(sm, keyed, ids[1], prefilter=NET)
    assert r1["discovery"]["added"] == 1 and r2["discovery"]["added"] == 1
    with session_scope(sm) as s:
        found = {c.name: (c.ats_type, c.ats_slug, c.origin) for c in s.scalars(select(Company).where(Company.origin == "discovered"))}
        types = {x.type for x in s.scalars(select(Source))}
    assert found == {"Valley Transit": ("greenhouse", "valleytransit", "discovered"), "AcmeNet": ("lever", "acmenet", "discovered")}
    assert {"greenhouse", "lever"} <= types


async def test_discovery_daily_cap(keyed, mock, sm):
    s2 = keyed.settings.model_copy(update={"discovery_max_new_per_day": 0})
    keyed.settings = s2
    mock.get(url__startswith="https://api.careeronestop.org/").mock(
        return_value=httpx.Response(200, json=fixture_json("careeronestop/search.json")))
    with session_scope(sm) as s:
        a = Source(type="careeronestop", name="COS", config={"queries": ["Network Engineer"], "locations": []})
        s.add(a)
        s.flush()
        sid = a.id
    res = await run_source(sm, keyed, sid, prefilter=NET)
    assert res["discovery"] == {"seen_ats_links": 1, "added": 0, "known": 0, "capped": 1, "excluded": 0}


async def test_run_profile_passes_person_titles_and_locations(keyed, mock, sm):
    from app.embed.fake import FakeEmbedder
    from app.services import run_profile

    route = mock.get(url__startswith="https://api.adzuna.com/").mock(return_value=httpx.Response(200, json={"results": []}))
    with session_scope(sm) as s:
        s.add(Source(type="adzuna", name="Adzuna", config={}))
        p = SearchProfile(name="Sam", keywords={"titles": ["Network Engineer"]}, filters={"locations": ["Sacramento, CA"]})
        s.add(p)
        s.flush()
        pid = p.id
    await run_profile(keyed.settings, sm, keyed, FakeEmbedder(), pid)
    u = str(route.calls[0].request.url)
    assert "what_phrase=Network+Engineer" in u and "where=Sacramento" in u
    with session_scope(sm) as s:
        assert s.scalars(select(Source)).one().config == {}  # runtime params not persisted


# ------------------------------------------------------------------ bulk import
def test_parse_bulk():
    got = parse_bulk("Acme | acme.example/careers\nhttps://jobs.lever.co/zephyr-motors\n# skip\nRiverside Health\n")
    assert got == [("Acme", "https://acme.example/careers"), ("Zephyr Motors", "https://jobs.lever.co/zephyr-motors"),
                   ("Riverside Health", "")]


async def test_import_companies(fetcher, mock, sm):
    mock.get("https://acme.example/careers").mock(return_value=httpx.Response(200, html='<a href="https://apply.workable.com/acme/">Jobs</a>'))
    mock.get("https://plain.example/jobs").mock(return_value=httpx.Response(200, html="<p>Email us</p>"))
    entries = parse_bulk("Acme | https://acme.example/careers\nhttps://jobs.lever.co/zephyr\nPlain | https://plain.example/jobs\nNo Url Co")
    seen = []
    st = await import_companies(sm, fetcher, entries, progress=lambda d, n: seen.append((d, n)))
    assert st == {"added": 4, "resolved": 2, "careers_page_only": 1, "no_url": 1, "failed": 0}
    assert seen[-1] == (4, 4)
    with session_scope(sm) as s:
        types = sorted(x.type for x in s.scalars(select(Source)))
    assert types == ["lever", "watchlist_html", "workable"]




# ------------------------------------------------------------------ robots exemption for keyed official APIs (Justin, 2026-12-20)
async def test_keyed_official_api_follows_api_terms_not_robots(keyed, mock, sm):
    mock.routes["robots"].mock(return_value=httpx.Response(200, text="User-agent: *\nDisallow: /\n"))
    api = mock.get(url__startswith="https://api.adzuna.com/v1/").mock(return_value=httpx.Response(200, json={"results": []}))
    await AdzunaAdapter(keyed).discover({"queries": ["Mechanical Engineer"], "locations": []}, ALL)
    assert api.call_count == 1
    assert not [c for c in mock.routes["robots"].calls if c.request.url.host == "api.adzuna.com"]
    with session_scope(sm) as s:
        row = s.scalars(select(FetchLog).where(FetchLog.domain == "api.adzuna.com")).one()
        assert row.kind == "aggregator"  # still the strict tier and budget


async def test_robots_still_applies_without_a_key_or_on_other_hosts(fetcher, mock):
    from app.fetch import RobotsDisallowed

    mock.routes["robots"].mock(return_value=httpx.Response(200, text="User-agent: *\nDisallow: /\n"))
    api = mock.get(url__startswith="https://api.adzuna.com/").mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(RobotsDisallowed):  # no key: robots.txt applies
        await fetcher.get("https://api.adzuna.com/v1/api/jobs/us/search/1?what=x", kind="aggregator")
    site = mock.get(url__startswith="https://careers.example.com/").mock(return_value=httpx.Response(200))
    with pytest.raises(RobotsDisallowed):  # any website: robots.txt applies even with an auth header
        await fetcher.get("https://careers.example.com/jobs", kind="watchlist", headers={"Authorization": "Bearer x"})
    with pytest.raises(RobotsDisallowed):
        await fetcher.get("https://careers.example.com/jobs", kind="watchlist", secret_params={"k": "v"})
    assert api.call_count == 0 and site.call_count == 0
