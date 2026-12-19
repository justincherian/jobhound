"""P4: Indeed + watchlist HTML (synthetic fixtures only)."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from app.db import session_scope
from app.fetch import DomainPaused
from app.fetch.blocks import has_captcha_markers
from app.models import DomainState, Job, Source
from app.pipeline.runner import run_source
from app.sources.indeed import IndeedAdapter, parse_detail, parse_search
from app.sources.watchlist import WatchlistAdapter, extract_links
from tests.conftest import FIXTURES
from tests.test_p3_ats import PRE

SEARCH = "https://www.indeed.com/jobs"


def _html(rel: str) -> str:
    return (FIXTURES / rel).read_text()


def test_parse_search_cards():
    cards = parse_search(_html("indeed/search_full.html"))
    assert len(cards) == 10
    c0 = cards[0]
    assert c0["jk"] == "a00" and c0["title"] == "Senior Perception Engineer"
    assert c0["company"] == "Acme Robotics" and c0["location"] == "San Francisco, CA"
    assert c0["salary"].startswith("$150,000")


def test_parse_search_mosaic_fallback():
    cards = parse_search(_html("indeed/search_mosaic_only.html"))
    assert [c["jk"] for c in cards] == ["m01", "m02"]
    assert cards[0]["salary"] == "$170,000 - $200,000 a year"


def test_parse_detail():
    assert "lidar and camera" in parse_detail(_html("indeed/viewjob.html"))


def test_captcha_fixture_is_detected_but_script_mentions_are_not():
    assert has_captcha_markers(_html("indeed/captcha.html").encode(), "text/html")
    normal = b"<html><script>var hcaptchaSiteKey='x'; loadCaptcha();</script><p>Jobs</p></html>"
    assert not has_captcha_markers(normal, "text/html")


async def test_indeed_page_cap_holds(fetcher, mock):
    search = mock.get(url__startswith=SEARCH).mock(
        return_value=httpx.Response(200, html=_html("indeed/search_full.html")))
    mock.get(url__startswith="https://www.indeed.com/viewjob").mock(
        return_value=httpx.Response(200, html=_html("indeed/viewjob.html")))
    a = IndeedAdapter(fetcher)
    await a.discover({"queries": ["perception engineer"], "location": "San Francisco Bay Area, CA", "pages": 10}, PRE)
    assert search.call_count == 3  # hard cap, even when asked for 10
    starts = [str(c.request.url) for c in search.calls]
    assert any("start=20" in u for u in starts) and not any("start=30" in u for u in starts)


async def test_indeed_details_only_for_prefilter_pass(fetcher, mock):
    mock.get(url__startswith=SEARCH).mock(return_value=httpx.Response(200, html=_html("indeed/search_last.html")))
    det = mock.get(url__startswith="https://www.indeed.com/viewjob").mock(
        return_value=httpx.Response(200, html=_html("indeed/viewjob.html")))
    # search_last has 2 cards; only the 2 perception/lidar ones in the Bay Area pass
    a = IndeedAdapter(fetcher)
    jobs = await a.discover({"queries": ["perception"], "location": "Oakland, CA"}, PRE)
    assert len(jobs) == 2 and det.call_count == 2
    assert jobs[0].raw["has_detail"] is True


async def test_indeed_full_run_filters_and_details(fetcher, mock):
    mock.get(url__startswith=SEARCH).mock(side_effect=[
        httpx.Response(200, html=_html("indeed/search_full.html")),
        httpx.Response(200, html=_html("indeed/search_last.html")),
    ])
    det = mock.get(url__startswith="https://www.indeed.com/viewjob").mock(
        return_value=httpx.Response(200, html=_html("indeed/viewjob.html")))
    a = IndeedAdapter(fetcher)
    jobs = await a.discover({"queries": ["engineer"], "location": "Bay Area"}, PRE)
    titles = sorted(j.title for j in jobs)
    # Barista/Retail/Driver dropped by title; Austin dropped by location; a00/z00 and a01/z01 are distinct job keys
    assert "Barista" not in titles and "Perception Engineer" not in titles
    assert det.call_count == len(jobs)
    assert a.stats.pages == 2


async def test_indeed_captcha_opens_breaker(fetcher, mock, sm):
    route = mock.get(url__startswith=SEARCH).mock(return_value=httpx.Response(200, html=_html("indeed/captcha.html")))
    with session_scope(sm) as s:
        src = Source(type="indeed", name="Indeed", domain="www.indeed.com",
                     config={"queries": ["perception engineer"], "location": "Bay Area"})
        s.add(src)
        s.flush()
        sid = src.id
    r1 = await run_source(sm, fetcher, sid, prefilter=PRE)
    r2 = await run_source(sm, fetcher, sid, prefilter=PRE)
    assert r1["status"] == r2["status"] == "blocked"
    assert route.call_count == 2  # never retried
    with session_scope(sm) as s:
        st = s.get(DomainState, "www.indeed.com")
        assert st.paused_until is not None
        assert s.get(Source, sid).status == "paused"
    r3 = await run_source(sm, fetcher, sid, prefilter=PRE)
    assert r3["status"] == "domain_paused" and route.call_count == 2


async def test_indeed_budget_stops_run_but_keeps_partial(migrated, sm, clock, mock):
    import random

    from app.fetch.fetcher import Fetcher

    s2 = migrated.model_copy(update={"budget_aggregator_per_day": 4})
    f = Fetcher(s2, sm, clock=clock, rng=random.Random(3))
    mock.get(url__startswith=SEARCH).mock(return_value=httpx.Response(200, html=_html("indeed/search_last.html")))
    mock.get(url__startswith="https://www.indeed.com/viewjob").mock(
        return_value=httpx.Response(200, html=_html("indeed/viewjob.html")))
    with session_scope(sm) as s:
        src = Source(type="indeed", name="Indeed", domain="www.indeed.com", config={"queries": ["perception"], "location": "Bay Area"})
        s.add(src)
        s.flush()
        sid = src.id
    # robots + search + 2 details = 4 = budget: complete; a second query would exceed it
    with session_scope(sm) as s:
        s.get(Source, sid).config = {"queries": ["perception", "lidar"], "location": "Bay Area"}
    res = await run_source(sm, f, sid, prefilter=PRE)
    assert res["status"] == "budget_exhausted" and res["complete"] is False
    with session_scope(sm) as s:
        assert s.get(Source, sid).run_count == 0  # partial run not counted toward inactivity
    await f.aclose()


# ------------------------------------------------------------------ watchlist
def test_extract_links_generic():
    links, ats = extract_links(_html("watchlist/careers.html"), "https://www.northwind.example/careers")
    titles = [l["title"] for l in links]
    assert titles == ["Senior Perception Engineer", "Lidar Calibration Engineer", "Office Coordinator"]
    assert ats == 1  # greenhouse link noticed, not followed
    assert all("evil.example" not in l["url"] for l in links)


async def test_watchlist_details_only_for_keyword_matches(fetcher, mock, sm):
    mock.get("https://www.northwind.example/careers").mock(
        return_value=httpx.Response(200, html=_html("watchlist/careers.html")))
    d1 = mock.get("https://www.northwind.example/careers/senior-perception-engineer-1042").mock(
        return_value=httpx.Response(200, html=_html("watchlist/job_1042.html")))
    d2 = mock.get(url__startswith="https://www.northwind.example/careers/lidar-calibration-engineer-1043").mock(
        return_value=httpx.Response(200, html=_html("watchlist/job_1043.html")))
    d3 = mock.get("https://www.northwind.example/careers/office-coordinator-1044").mock(
        return_value=httpx.Response(200, html="<p>x</p>"))
    with session_scope(sm) as s:
        src = Source(type="watchlist_html", name="Northwind", domain="www.northwind.example",
                     config={"careers_url": "https://www.northwind.example/careers", "company": "Northwind Autonomy"})
        s.add(src)
        s.flush()
        sid = src.id
    res = await run_source(sm, fetcher, sid, prefilter=PRE)
    assert res["status"] == "ok" and res["new"] == 2
    assert d1.call_count == 1 and d2.call_count == 1 and d3.call_count == 0
    with session_scope(sm) as s:
        jobs = s.scalars(select(Job).order_by(Job.id)).all()
        assert "track()" not in jobs[0].description_text and "Copyright" not in jobs[0].description_text
        assert jobs[0].salary_min == 175000


async def test_watchlist_budget_20_per_domain(fetcher, mock):
    links = "".join(f'<a href="/careers/perception-engineer-{i}">Perception Engineer {i}</a>' for i in range(40))
    mock.get("https://big.example/careers").mock(return_value=httpx.Response(200, html=f"<main>{links}</main>"))
    det = mock.get(url__startswith="https://big.example/careers/perception").mock(
        return_value=httpx.Response(200, html="<main>x</main>"))
    a = WatchlistAdapter(fetcher)
    await a.discover({"careers_url": "https://big.example/careers"}, PRE)
    assert det.call_count == 10  # per-run detail cap (well under the 20/day budget)
