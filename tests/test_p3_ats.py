"""P3: ATS adapters, auto-detect, normalize, dedupe (synthetic fixtures only)."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select

from app.db import session_scope
from app.models import Job, JobSource, Match, RunLog, SearchProfile, Source
from app.pipeline import normalize as N
from app.pipeline.dedupe import canonical_url, fingerprint, ingest
from app.pipeline.prefilter import build_prefilter, expand_keyword
from app.pipeline.runner import run_source
from app.sources import ashby, lever, workday
from app.sources.ashby import AshbyAdapter
from app.sources.base import RawJob
from app.sources.detect import detect, detect_from_text
from app.sources.greenhouse import GreenhouseAdapter
from app.sources.lever import LeverAdapter
from app.sources.workday import WorkdayAdapter
from tests.conftest import fixture_json

PROFILES = [
    SimpleNamespace(
        keywords={"titles": ["perception engineer", "sensor fusion", "calibration engineer", "lidar",
                             "ML engineer (autonomy|robotics)"]},
        filters={"locations": ["Bay Area"], "remote_ok": True},
    ),
    SimpleNamespace(
        keywords={"titles": ["brake systems", "vehicle dynamics", "thermal systems", "vehicle integration",
                             "brake controls", "ESC/ABS"]},
        filters={"locations": ["Bay Area"], "remote_ok": True},
    ),
    SimpleNamespace(
        keywords={"titles": ["hardware integration", "systems integration engineer", "validation engineer",
                             "test platform"]},
        filters={"locations": ["Bay Area"], "remote_ok": True},
    ),
]
PRE = build_prefilter(PROFILES)


# ------------------------------------------------------------------ normalize
def test_html_to_text_entity_escaped():
    t = N.html_to_text("&lt;p&gt;Hello &lt;strong&gt;world&lt;/strong&gt;&lt;/p&gt;&lt;ul&gt;&lt;li&gt;a&lt;/li&gt;&lt;/ul&gt;")
    assert "Hello world" in t and "• a" in t and "<" not in t


def test_html_to_text_drops_scripts():
    assert "alert" not in N.html_to_text("<p>x</p><script>alert(1)</script>")


@pytest.mark.parametrize("raw,city,state,remote,hybrid,bay", [
    ("San Francisco, California, United States", "san francisco", "ca", False, False, True),
    ("San Francisco, CA", "san francisco", "ca", False, False, True),
    ("Remote - US", None, None, True, False, False),
    ("Hybrid - Palo Alto, CA", "palo alto", "ca", False, True, True),
    ("Oakland, CA; New York, NY", "oakland", "ca", False, False, True),
    ("SF Bay Area", None, "ca", False, False, True),
    ("Austin, TX", "austin", "tx", False, False, False),
])
def test_parse_location(raw, city, state, remote, hybrid, bay):
    loc = N.parse_location(raw)
    assert (loc.city, loc.state, loc.remote, loc.hybrid, loc.bay_area) == (city, state, remote, hybrid, bay)


def test_remote_type_hint_wins():
    loc = N.parse_location("Oakland, CA")
    assert N.remote_type(loc, "hybrid") == "hybrid"
    assert N.remote_type(loc, "on-site") == "onsite"
    assert N.remote_type(loc, None) == "onsite"
    assert N.remote_type(N.parse_location(""), None) == "unknown"


@pytest.mark.parametrize("text,lo,hi", [
    ("The base salary range is $180,000 - $240,000 per year.", 180000, 240000),
    ("Pay: $170K – $220K", 170000, 220000),
    ("USD 150000 to 195000", 150000, 195000),
    ("$60 - $80 per hour", 60 * 2080, 80 * 2080),
    ("We have 401k and 5 - 10 days PTO", None, None),
])
def test_parse_salary(text, lo, hi):
    a, b, _ = N.parse_salary(text)
    assert (a, b) == (lo, hi)


@pytest.mark.parametrize("title,level", [
    ("Senior Perception Engineer", "senior"), ("Sr. Calibration Engineer", "senior"), ("Staff Engineer", "staff"),
    ("Principal Engineer", "principal"), ("Engineering Manager", "manager"), ("Tech Lead, Chassis", "lead"),
    ("Director of Autonomy", "director"), ("Software Engineering Intern", "intern"), ("Engineer II", "mid"),
    ("Junior Test Engineer", "junior"), ("Perception Engineer", None),
])
def test_infer_seniority(title, level):
    assert N.infer_seniority(title) == level


def test_canonical_url_strips_tracking():
    u = "HTTPS://Job-Boards.Greenhouse.io/acme/jobs/1?gh_src=x&utm_source=li&utm_medium=y&b=2&a=1#apply"
    assert canonical_url(u) == "https://job-boards.greenhouse.io/acme/jobs/1?a=1&b=2"
    assert canonical_url("https://www.indeed.com/viewjob?jk=abc&from=serp&vjs=3&tk=1x") == \
        "https://www.indeed.com/viewjob?jk=abc"


def test_fingerprint_normalization():
    a = fingerprint("Acme Robotics, Inc.", "Sr. Perception Eng.", N.parse_location("San Francisco, California, United States").key())
    b = fingerprint("acme robotics", "Senior Perception Engineer", N.parse_location("San Francisco, CA").key())
    c = fingerprint("acme robotics", "Senior Perception Engineer", N.parse_location("Oakland, CA").key())
    assert a == b != c


def test_expand_keyword():
    assert expand_keyword("ML engineer (autonomy|robotics)") == ["machine learning engineer autonomy",
                                                                 "machine learning engineer robotics"]
    assert expand_keyword("ESC/ABS") == ["esc", "abs"]


def test_prefilter_title_and_location():
    assert PRE("Senior Perception Engineer", "San Francisco, CA")
    assert PRE("Staff Sensor Fusion Engineer", "Remote - US")
    assert not PRE("Office Manager", "Oakland, CA")
    assert not PRE("Senior Perception Engineer", "Austin, TX")
    assert not PRE("Senior Perception Engineer", "Remote - Germany")
    assert PRE("Senior Perception Engineer", "")  # unknown location is kept


# ------------------------------------------------------------------ adapters
async def test_greenhouse(fetcher, mock):
    mock.get("https://boards-api.greenhouse.io/v1/boards/acmerobotics/jobs?content=true").mock(
        return_value=httpx.Response(200, json=fixture_json("greenhouse/acme_jobs.json")))
    a = GreenhouseAdapter(fetcher)
    jobs = await a.discover({"slug": "acmerobotics"}, PRE)
    assert [j.external_id for j in jobs] == ["4001001", "4001002", "4001004"]
    assert a.stats.listed == 4 and a.stats.prefiltered_out == 1
    assert jobs[0].company_name == "Acme Robotics, Inc."


async def test_greenhouse_empty_board(fetcher, mock):
    mock.get(url__startswith="https://boards-api.greenhouse.io/v1/boards/nobody/").mock(
        return_value=httpx.Response(200, json=fixture_json("greenhouse/empty.json")))
    assert await GreenhouseAdapter(fetcher).discover({"slug": "nobody"}) == []


async def test_lever_pagination_and_salary(fetcher, mock, monkeypatch):
    monkeypatch.setattr(lever, "PAGE", 2)
    r = mock.get(url__startswith="https://api.lever.co/v0/postings/zephyrmotors").mock(side_effect=[
        httpx.Response(200, json=fixture_json("lever/zephyr_p1.json")),
        httpx.Response(200, json=fixture_json("lever/zephyr_p2.json")),
    ])
    a = LeverAdapter(fetcher)
    jobs = await a.discover({"slug": "zephyrmotors", "company": "Zephyr Motors"}, PRE)
    assert r.call_count == 2 and a.stats.pages == 2
    assert "skip=2" in str(r.calls[1].request.url)
    by = {j.external_id: j for j in jobs}
    assert by["a1b2c3d4-0001"].salary_min == 165000 and by["a1b2c3d4-0001"].remote_hint == "on-site"
    assert by["a1b2c3d4-0003"].salary_min == 80 * 2080  # hourly annualized
    assert "Brake systems experience" in N.html_to_text(by["a1b2c3d4-0001"].description_html)


async def test_ashby(fetcher, mock):
    mock.get(url__startswith="https://api.ashbyhq.com/posting-api/job-board/kestrel").mock(
        return_value=httpx.Response(200, json=fixture_json("ashby/kestrel_board.json")))
    a = AshbyAdapter(fetcher)
    jobs = await a.discover({"slug": "kestrel", "company": "Kestrel Humanoids"}, PRE)
    assert len(jobs) == 2  # unlisted dropped
    hw = jobs[0]
    assert (hw.salary_min, hw.salary_max, hw.currency) == (170000, 220000, "USD")
    assert hw.remote_hint == "Hybrid" and jobs[1].remote_hint == "Remote"
    assert jobs[1].salary_min is None


async def test_workday_pagination_and_detail_only_for_prefilter_pass(fetcher, mock, monkeypatch):
    monkeypatch.setattr(workday, "PAGE", 2)
    base = "https://voltaro.wd1.myworkdayjobs.com/wday/cxs/voltaro/External"
    lst = mock.post(f"{base}/jobs").mock(side_effect=[
        httpx.Response(200, json=fixture_json("workday/list_p1.json")),
        httpx.Response(200, json=fixture_json("workday/list_p2.json")),
    ])
    d1 = mock.get(f"{base}/job/Fremont-CA/Senior-Systems-Integration-Engineer_R1001").mock(
        return_value=httpx.Response(200, json=fixture_json("workday/detail_R1001.json")))
    d2 = mock.get(f"{base}/job/Fremont-CA/Accountant_R1002").mock(return_value=httpx.Response(200, json={}))
    d3 = mock.get(f"{base}/job/US-Remote/Principal-Vehicle-Integration-Engineer_R1003").mock(
        return_value=httpx.Response(200, json=fixture_json("workday/detail_R1003.json")))
    a = WorkdayAdapter(fetcher)
    jobs = await a.discover({"host": "voltaro.wd1.myworkdayjobs.com", "site": "External", "search_text": "integration"}, PRE)
    assert lst.call_count == 2
    bodies = [c.request.content for c in lst.calls]
    assert b'"offset": 2' in bodies[1] or b'"offset":2' in bodies[1]
    assert d2.call_count == 0 and d1.call_count == 1 and d3.call_count == 1
    assert {j.external_id for j in jobs} == {"R1001", "R1003"}
    assert jobs[0].company_name == "Voltaro Inc."
    assert a.stats.detail_fetches == 2


# ------------------------------------------------------------------ detection
@pytest.mark.parametrize("text,ats,slug", [
    ("https://boards.greenhouse.io/acmerobotics", "greenhouse", "acmerobotics"),
    ("https://job-boards.greenhouse.io/acmerobotics/jobs/123", "greenhouse", "acmerobotics"),
    ('<script src="https://boards.greenhouse.io/embed/job_board/js?for=acmerobotics"></script>', "greenhouse", "acmerobotics"),
    ('<a href="https://jobs.lever.co/zephyrmotors/abc">Apply</a>', "lever", "zephyrmotors"),
    ('<iframe src="https://jobs.ashbyhq.com/kestrel/embed"></iframe>', "ashby", "kestrel"),
    ("https://voltaro.wd1.myworkdayjobs.com/en-US/External", "workday", "voltaro.wd1.myworkdayjobs.com/External"),
])
def test_detect_from_text(text, ats, slug):
    d = detect_from_text(text)
    assert d is not None and (d.ats_type, d.slug) == (ats, slug)


def test_detect_workday_params():
    d = detect_from_text("https://voltaro.wd1.myworkdayjobs.com/External/job/Fremont-CA/X_R1")
    assert d.params == {"host": "voltaro.wd1.myworkdayjobs.com", "tenant": "voltaro", "site": "External"}


def test_detect_ambiguous_or_none_does_not_guess():
    both = '<a href="https://jobs.lever.co/a">x</a><a href="https://boards.greenhouse.io/b">y</a>'
    assert detect_from_text(both) is None
    assert detect_from_text("<html><a href='/careers/123'>Jobs</a></html>") is None


async def test_detect_fetches_careers_page(fetcher, mock):
    mock.get("https://www.kestrel.example/careers").mock(return_value=httpx.Response(
        200, html='<html><body><a href="https://jobs.ashbyhq.com/kestrel">Open roles</a></body></html>'))
    d, how = await detect(fetcher, "https://www.kestrel.example/careers")
    assert how == "html" and d.ats_type == "ashby" and d.slug == "kestrel"


async def test_detect_unresolved(fetcher, mock):
    mock.get("https://www.nobody.example/careers").mock(return_value=httpx.Response(200, html="<p>Email us</p>"))
    d, how = await detect(fetcher, "https://www.nobody.example/careers")
    assert d is None and how == "not_found"


# ------------------------------------------------------------------ dedupe
def _src(s, type_="greenhouse", name="gh", domain="boards-api.greenhouse.io"):
    src = Source(type=type_, name=name, domain=domain, config={})
    s.add(src)
    s.flush()
    return src


def _gh_raw(**kw):
    base = dict(source_type="greenhouse", external_id="4001001", title="Senior Perception Engineer",
                company_name="Acme Robotics, Inc.", url="https://job-boards.greenhouse.io/acmerobotics/jobs/4001001?gh_src=x",
                location_raw="San Francisco, California, United States",
                description_html="<p>ATS full description. $180,000 - $240,000</p>")
    base.update(kw)
    return RawJob(**base)


def _indeed_raw(**kw):
    base = dict(source_type="indeed", external_id="jk1", title="Sr. Perception Engineer", company_name="Acme Robotics",
                url="https://www.indeed.com/viewjob?jk=abc&from=serp", location_raw="San Francisco, CA",
                description_html="Aggregator snippet only")
    base.update(kw)
    return RawJob(**base)


@pytest.mark.parametrize("order", ["aggregator_first", "ats_first"])
def test_cross_source_duplicate_merges_and_ats_wins(sm, order):
    with session_scope(sm) as s:
        gh, ind = _src(s), _src(s, "indeed", "indeed", "www.indeed.com")
        steps = [(ind, _indeed_raw()), (gh, _gh_raw())]
        if order == "ats_first":
            steps.reverse()
        results = [ingest(s, src, [raw]) for src, raw in steps]
        assert results[0].new == 1 and results[1].merged == 1 and results[1].new == 0
        jobs = s.scalars(select(Job)).all()
        assert len(jobs) == 1
        job = jobs[0]
        assert s.scalar(select(func.count(JobSource.id)).where(JobSource.job_id == job.id)) == 2
        assert job.data_source_type == "greenhouse"
        assert job.description_text.startswith("ATS full description")
        assert job.title == "Senior Perception Engineer"
        assert job.canonical_url == "https://job-boards.greenhouse.io/acmerobotics/jobs/4001001"
        assert (job.salary_min, job.salary_max) == (180000, 240000)


def test_same_canonical_url_merges_even_if_title_changed(sm):
    with session_scope(sm) as s:
        gh = _src(s)
        ingest(s, gh, [_gh_raw()])
        st = ingest(s, gh, [_gh_raw(title="Senior Perception Engineer, Lidar")])
        assert st.new == 0 and st.merged == 1
        assert s.scalar(select(func.count(Job.id))) == 1


def test_inactive_after_3_missed_runs(sm):
    with session_scope(sm) as s:
        gh = _src(s)
        ingest(s, gh, [_gh_raw()])
        for _ in range(2):
            ingest(s, gh, [])
        assert s.scalars(select(Job)).one().is_active is True
        st = ingest(s, gh, [])
        assert st.deactivated == 1 and s.scalars(select(Job)).one().is_active is False
        ingest(s, gh, [_gh_raw()])  # back again
        assert s.scalars(select(Job)).one().is_active is True


def test_hidden_job_stays_hidden_when_reposted_with_new_url(sm):
    with session_scope(sm) as s:
        gh = _src(s)
        ingest(s, gh, [_gh_raw()])
        job = s.scalars(select(Job)).one()
        p = SearchProfile(name="p", keywords={}, filters={})
        s.add(p)
        s.flush()
        s.add(Match(job_id=job.id, profile_id=p.id, status="hidden"))
        s.flush()
        st = ingest(s, gh, [_gh_raw(external_id="999", url="https://job-boards.greenhouse.io/acmerobotics/jobs/999")])
        assert st.new == 0
        assert s.scalars(select(Match)).one().status == "hidden"


def test_salary_unknown_flag(sm):
    with session_scope(sm) as s:
        gh = _src(s)
        ingest(s, gh, [_gh_raw(description_html="<p>No pay listed</p>")])
        assert "salary_unknown" in s.scalars(select(Job)).one().flags


# ------------------------------------------------------------------ runner
async def test_run_source_end_to_end(fetcher, mock, sm):
    mock.get(url__startswith="https://boards-api.greenhouse.io/v1/boards/acmerobotics/").mock(
        return_value=httpx.Response(200, json=fixture_json("greenhouse/acme_jobs.json")))
    with session_scope(sm) as s:
        src = Source(type="greenhouse", name="Acme", domain="boards-api.greenhouse.io", config={"slug": "acmerobotics"})
        s.add(src)
        s.flush()
        sid = src.id
    summary = await run_source(sm, fetcher, sid, prefilter=PRE)
    assert summary["status"] == "ok" and summary["new"] == 3 and summary["fetched"] == 3
    # second run inside the cache TTL: no network, all merged
    summary2 = await run_source(sm, fetcher, sid, prefilter=PRE)
    assert summary2["new"] == 0 and summary2["merged"] == 3
    with session_scope(sm) as s:
        runs = s.scalars(select(RunLog)).all()
        assert len(runs) == 2 and all(r.status == "ok" for r in runs)
    # summary carries no posting text
    flat = repr(summary)
    assert "autonomous" not in flat and "Requirements" not in flat


async def test_run_source_blocked_is_summarized(fetcher, mock, sm):
    mock.get(url__startswith="https://api.lever.co/").mock(return_value=httpx.Response(403))
    with session_scope(sm) as s:
        src = Source(type="lever", name="Z", domain="api.lever.co", config={"slug": "zephyrmotors"})
        s.add(src)
        s.flush()
        sid = src.id
    summary = await run_source(sm, fetcher, sid, prefilter=PRE)
    assert summary["status"] == "blocked" and summary["blocked_domains"] == ["api.lever.co"]
