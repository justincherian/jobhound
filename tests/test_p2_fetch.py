"""SPEC §4 acceptance tests (mock clock, synthetic responses, no network)."""

from __future__ import annotations

import ast
import asyncio
import datetime as dt
import random
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import ValidationError
from sqlalchemy import func, select

from app.config import Settings
from app.db import session_scope, set_setting
from app.fetch import (
    Blocked,
    BudgetExhausted,
    DomainDisabled,
    DomainPaused,
    RobotsDisallowed,
    ScrapingDisabled,
)
from app.fetch.clock import FakeClock
from app.fetch.fetcher import KILL_SWITCH_KEY, Fetcher
from app.models import FetchLog, Notification, Source

GH = "https://boards-api.greenhouse.io"
INDEED = "https://www.indeed.com"


def _net_count(sm, domain=None):
    with session_scope(sm) as s:
        q = select(func.count(FetchLog.id)).where(FetchLog.from_cache.is_(False), FetchLog.status_code >= 0)
        if domain:
            q = q.where(FetchLog.domain == domain)
        return s.scalar(q)


# ------------------------------------------------------------------ delay
@pytest.mark.parametrize("base,kind,lo,hi", [(GH, "ats", 1.5, 3.5), (INDEED, "aggregator", 4.0, 8.0),
                                             ("https://careers.example.com", "watchlist", 1.5, 3.5)])
async def test_delay_between_requests_same_domain(fetcher, clock, mock, base, kind, lo, hi):
    times: list[float] = []

    def record(request):
        times.append(clock.monotonic())
        return httpx.Response(200, json={"ok": True})

    mock.get(url__startswith=f"{base}/p").mock(side_effect=record)
    for i in range(6):
        await fetcher.get(f"{base}/p{i}", kind=kind)
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert len(gaps) == 5
    assert all(lo <= g <= hi for g in gaps), gaps
    assert len({round(g, 3) for g in gaps}) > 1  # jittered, not fixed


async def test_concurrency_per_domain_1_global_3(fetcher, mock):
    inflight: dict[str, int] = {}
    peak_domain: dict[str, int] = {}
    state = {"global": 0, "peak": 0}

    async def slow(request):
        d = request.url.host
        inflight[d] = inflight.get(d, 0) + 1
        state["global"] += 1
        peak_domain[d] = max(peak_domain.get(d, 0), inflight[d])
        state["peak"] = max(state["peak"], state["global"])
        await asyncio.sleep(0.01)
        inflight[d] -= 1
        state["global"] -= 1
        return httpx.Response(200, json={})

    mock.get(url__regex=r"https://d\d\.example\.com/job/\d+").mock(side_effect=slow)
    urls = [f"https://d{d}.example.com/job/{j}" for d in range(6) for j in range(3)]
    await asyncio.gather(*(fetcher.get(u, kind="ats") for u in urls))
    assert max(peak_domain.values()) == 1
    assert state["peak"] == 3


# ------------------------------------------------------------------ budget
async def test_budget_stops_61st_aggregator_request(fetcher, clock, mock, sm):
    page = mock.get(url__startswith=f"{INDEED}/jobs").mock(return_value=httpx.Response(200, text="<html>ok</html>"))
    # robots.txt is a request too: 1 robots + 59 pages = 60
    for i in range(59):
        await fetcher.get(f"{INDEED}/jobs?q=x&start={i}", kind="aggregator")
    assert _net_count(sm, "www.indeed.com") == 60
    with pytest.raises(BudgetExhausted):
        await fetcher.get(f"{INDEED}/jobs?q=x&start=999", kind="aggregator")
    assert page.call_count == 59
    assert _net_count(sm, "www.indeed.com") == 60
    # next local day: allowed again
    clock.advance(24 * 3600)
    await fetcher.get(f"{INDEED}/jobs?q=x&start=1000", kind="aggregator")
    assert page.call_count == 60


async def test_budget_counts_local_day_not_utc(migrated, sm, mock):
    # 23:30 PST (07:30 UTC next day) and 00:30 PST are different local days
    clock = FakeClock(dt.datetime(2026, 12, 22, 7, 30))
    f = Fetcher(migrated, sm, clock=clock, rng=random.Random(1))
    mock.get(url__startswith=f"{GH}/").mock(return_value=httpx.Response(200, json={}))
    await f.get(f"{GH}/a", kind="ats")
    assert f.budget.used_today("boards-api.greenhouse.io") == 2  # robots + a
    clock.advance(3600)  # 00:30 PST
    assert f.budget.used_today("boards-api.greenhouse.io") == 0
    await f.aclose()


async def test_budget_watchlist_20(fetcher, mock):
    mock.get(url__startswith="https://acme.example/careers").mock(return_value=httpx.Response(200, text="<a>x</a>"))
    for i in range(19):
        await fetcher.get(f"https://acme.example/careers/{i}", kind="watchlist")
    with pytest.raises(BudgetExhausted):
        await fetcher.get("https://acme.example/careers/x", kind="watchlist")


# ------------------------------------------------------------------ breaker
async def test_breaker_opens_after_2_blocks_and_reopens_after_24h(fetcher, clock, mock):
    route = mock.get(url__startswith=f"{GH}/v1").mock(return_value=httpx.Response(403))
    with pytest.raises(Blocked):
        await fetcher.get(f"{GH}/v1/a", kind="ats")
    with pytest.raises(Blocked):
        await fetcher.get(f"{GH}/v1/b", kind="ats")
    with pytest.raises(DomainPaused):
        await fetcher.get(f"{GH}/v1/c", kind="ats")
    assert route.call_count == 2
    clock.advance(24 * 3600 + 1)
    route.mock(return_value=httpx.Response(200, json={}))
    res = await fetcher.get(f"{GH}/v1/c", kind="ats")
    assert res.status == 200


async def test_three_pauses_in_7_days_disable_source_and_alert(fetcher, clock, mock, sm):
    with session_scope(sm) as s:
        s.add(Source(type="greenhouse", name="gh-acme", domain="boards-api.greenhouse.io", config={}))
    mock.get(url__startswith=f"{GH}/v1").mock(return_value=httpx.Response(429, headers={"Retry-After": "1"}))
    for pause in range(3):
        for _ in range(2):
            with pytest.raises(Blocked):
                await fetcher.get(f"{GH}/v1/x{pause}{_}", kind="ats")
        if pause < 2:
            with pytest.raises(DomainPaused):
                await fetcher.get(f"{GH}/v1/y", kind="ats")
            clock.advance(24 * 3600 + 1)
    with pytest.raises(DomainDisabled):
        await fetcher.get(f"{GH}/v1/z", kind="ats")
    with session_scope(sm) as s:
        src = s.scalars(select(Source)).one()
        assert src.enabled is False and src.status == "disabled_blocked"
        kinds = [n.kind for n in s.scalars(select(Notification))]
    assert "source_disabled" in kinds


async def test_success_resets_consecutive_blocks(fetcher, mock):
    r = mock.get(url__startswith=f"{GH}/v1").mock(
        side_effect=[httpx.Response(403), httpx.Response(200, json={}), httpx.Response(403), httpx.Response(200, json={})])
    with pytest.raises(Blocked):
        await fetcher.get(f"{GH}/v1/1", kind="ats")
    await fetcher.get(f"{GH}/v1/2", kind="ats")
    with pytest.raises(Blocked):
        await fetcher.get(f"{GH}/v1/3", kind="ats")
    await fetcher.get(f"{GH}/v1/4", kind="ats")  # not paused: blocks weren't consecutive
    assert r.call_count == 4


# ------------------------------------------------------------------ cache
async def test_cache_prevents_second_fetch_inside_ttl(fetcher, clock, mock, sm):
    r = mock.get(f"{GH}/v1/boards/acme/jobs").mock(
        return_value=httpx.Response(200, json={"jobs": []}, headers={"ETag": '"v1"'}))
    a = await fetcher.get(f"{GH}/v1/boards/acme/jobs", kind="ats")
    clock.advance(23 * 3600)
    b = await fetcher.get(f"{GH}/v1/boards/acme/jobs", kind="ats")
    assert r.call_count == 1
    assert a.from_cache is False and b.from_cache is True
    assert b.json() == {"jobs": []}


async def test_cache_conditional_304_after_ttl(fetcher, clock, mock):
    seen = []

    def handler(request):
        seen.append(request.headers.get("if-none-match"))
        if len(seen) == 1:
            return httpx.Response(200, json={"jobs": [1]}, headers={"ETag": '"v1"'})
        return httpx.Response(304)

    mock.get(f"{GH}/v1/boards/acme/jobs").mock(side_effect=handler)
    await fetcher.get(f"{GH}/v1/boards/acme/jobs", kind="ats")
    clock.advance(25 * 3600)
    res = await fetcher.get(f"{GH}/v1/boards/acme/jobs", kind="ats")
    assert seen == [None, '"v1"']
    assert res.json() == {"jobs": [1]}
    clock.advance(3600)  # refreshed by the 304: fresh again
    await fetcher.get(f"{GH}/v1/boards/acme/jobs", kind="ats")
    assert len(seen) == 2


async def test_post_cached_by_body(fetcher, mock):
    url = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/jobs"
    r = mock.post(url).mock(return_value=httpx.Response(200, json={"total": 0, "jobPostings": []}))
    await fetcher.get(url, kind="ats", method="POST", json={"offset": 0, "searchText": "lidar"})
    await fetcher.get(url, kind="ats", method="POST", json={"searchText": "lidar", "offset": 0})
    await fetcher.get(url, kind="ats", method="POST", json={"offset": 20, "searchText": "lidar"})
    assert r.call_count == 2


# ------------------------------------------------------------------ robots
async def test_robots_disallow_respected_and_logged(fetcher, mock, sm):
    mock.routes["robots"].mock(return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private\n"))
    priv = mock.get(url__startswith="https://acme.example/private").mock(return_value=httpx.Response(200))
    pub = mock.get(url__startswith="https://acme.example/careers").mock(return_value=httpx.Response(200, text="ok"))
    with pytest.raises(RobotsDisallowed):
        await fetcher.get("https://acme.example/private/jobs", kind="watchlist")
    await fetcher.get("https://acme.example/careers", kind="watchlist")
    await fetcher.get("https://acme.example/careers?page=2", kind="watchlist")
    assert priv.call_count == 0 and pub.call_count == 2
    assert mock.routes["robots"].call_count == 1  # once per domain per day
    with session_scope(sm) as s:
        skipped = s.scalars(select(FetchLog).where(FetchLog.status_code == -1)).all()
    assert len(skipped) == 1 and skipped[0].note == "robots_disallow"


async def test_robots_fetched_again_next_day(fetcher, clock, mock):
    mock.get(url__startswith=f"{GH}/v1").mock(return_value=httpx.Response(200, json={}))
    await fetcher.get(f"{GH}/v1/a", kind="ats")
    await fetcher.get(f"{GH}/v1/b", kind="ats")
    clock.advance(24 * 3600)
    await fetcher.get(f"{GH}/v1/c", kind="ats")
    assert mock.routes["robots"].call_count == 2


async def test_robots_5xx_skips_domain(fetcher, mock):
    mock.routes["robots"].mock(return_value=httpx.Response(500))
    page = mock.get(url__startswith="https://acme.example/").mock(return_value=httpx.Response(200))
    with pytest.raises(RobotsDisallowed):
        await fetcher.get("https://acme.example/careers", kind="watchlist")
    assert page.call_count == 0


# ------------------------------------------------------------------ blocks
@pytest.mark.parametrize("marker", ["captcha", "cf-challenge", "px-captcha", "unusual traffic", "Verify you are human"])
async def test_captcha_markers_are_blocks_and_never_retried(fetcher, mock, marker):
    r = mock.get(url__startswith=f"{INDEED}/jobs").mock(
        return_value=httpx.Response(200, html=f"<html><body>Please {marker} now</body></html>"))
    with pytest.raises(Blocked) as ei:
        await fetcher.get(f"{INDEED}/jobs?q=lidar", kind="aggregator")
    assert ei.value.kind == "captcha"
    assert r.call_count == 1


async def test_captcha_word_in_json_api_is_not_a_block(fetcher, mock):
    mock.get(f"{GH}/v1/boards/acme/jobs").mock(
        return_value=httpx.Response(200, json={"jobs": [{"title": "Anti-bot engineer (captcha systems)"}]}))
    res = await fetcher.get(f"{GH}/v1/boards/acme/jobs", kind="ats")
    assert res.status == 200


async def test_two_captchas_open_breaker(fetcher, mock):
    mock.get(url__startswith=f"{INDEED}/jobs").mock(return_value=httpx.Response(200, html="<p>unusual traffic</p>"))
    for q in ("a", "b"):
        with pytest.raises(Blocked):
            await fetcher.get(f"{INDEED}/jobs?q={q}", kind="aggregator")
    with pytest.raises(DomainPaused):
        await fetcher.get(f"{INDEED}/jobs?q=c", kind="aggregator")


async def test_429_retry_after_honored(fetcher, clock, mock):
    r = mock.get(f"{GH}/v1/x").mock(side_effect=[httpx.Response(429, headers={"Retry-After": "120"}),
                                                httpx.Response(200, json={"ok": 1})])
    res = await fetcher.get(f"{GH}/v1/x", kind="ats")
    assert res.json() == {"ok": 1} and r.call_count == 2
    assert 120 in [round(s) for s in clock.sleeps]


async def test_503_backoff_60_300_1800_then_stop(fetcher, clock, mock):
    r = mock.get(f"{GH}/v1/x").mock(return_value=httpx.Response(503))
    with pytest.raises(Blocked):
        await fetcher.get(f"{GH}/v1/x", kind="ats")
    assert r.call_count == 4  # 1 + 3 retries
    backoffs = [round(s) for s in clock.sleeps if s >= 60]
    assert backoffs == [60, 300, 1800]


async def test_retry_after_longer_than_max_backoff_is_not_waited(fetcher, clock, mock):
    r = mock.get(f"{GH}/v1/x").mock(return_value=httpx.Response(429, headers={"Retry-After": "86400"}))
    with pytest.raises(Blocked) as ei:
        await fetcher.get(f"{GH}/v1/x", kind="ats")
    assert ei.value.kind == "retry_after_too_long" and r.call_count == 1
    assert max(clock.sleeps, default=0) < 60


async def test_403_not_retried(fetcher, mock):
    r = mock.get(f"{GH}/v1/x").mock(return_value=httpx.Response(403))
    with pytest.raises(Blocked):
        await fetcher.get(f"{GH}/v1/x", kind="ats")
    assert r.call_count == 1


@pytest.mark.parametrize("loc", ["/account/login?next=/jobs", "https://secure.indeed.com/auth", "/cdn-cgi/challenge-platform/x"])
async def test_login_or_challenge_redirect_is_block(fetcher, mock, loc):
    mock.get(url__startswith=f"{INDEED}/viewjob").mock(return_value=httpx.Response(302, headers={"Location": loc}))
    with pytest.raises(Blocked) as ei:
        await fetcher.get(f"{INDEED}/viewjob?jk=1", kind="aggregator")
    assert ei.value.kind == "login_redirect"


async def test_cross_domain_redirect_goes_through_policy(fetcher, mock):
    mock.get("https://old.example/careers").mock(
        return_value=httpx.Response(301, headers={"Location": "https://new.example/careers"}))
    new = mock.get("https://new.example/careers").mock(return_value=httpx.Response(200, text="ok"))
    res = await fetcher.get("https://old.example/careers", kind="watchlist")
    assert res.status == 200 and new.call_count == 1
    robots_hosts = {c.request.url.host for c in mock.routes["robots"].calls}
    assert robots_hosts == {"old.example", "new.example"}


async def test_user_agent_fixed_and_honest(fetcher, mock):
    r = mock.get(f"{GH}/v1/ua").mock(return_value=httpx.Response(200, json={}))
    await fetcher.get(f"{GH}/v1/ua", kind="ats")
    assert r.calls.last.request.headers["user-agent"] == "JobHound/1.0 (personal job search; contact: test@example.invalid)"


# ------------------------------------------------------------------ kill switch
async def test_kill_switch_env(settings, sm, clock, mock):
    s2 = settings.model_copy(update={"scraping_enabled": False})
    f = Fetcher(s2, sm, clock=clock)
    r = mock.get(f"{GH}/v1/x").mock(return_value=httpx.Response(200))
    with pytest.raises(ScrapingDisabled):
        await f.get(f"{GH}/v1/x", kind="ats")
    assert r.call_count == 0 and mock.routes["robots"].call_count == 0
    await f.aclose()


async def test_kill_switch_ui_toggle(fetcher, sm, mock):
    with session_scope(sm) as s:
        set_setting(s, KILL_SWITCH_KEY, True)
    r = mock.get(f"{GH}/v1/x").mock(return_value=httpx.Response(200))
    with pytest.raises(ScrapingDisabled):
        await fetcher.get(f"{GH}/v1/x", kind="ats")
    assert r.call_count == 0


# ------------------------------------------------------------------ config cannot raise limits
@pytest.mark.parametrize("field,value", [("budget_aggregator_per_day", 61), ("budget_ats_per_day", 301),
                                         ("budget_watchlist_per_day", 21), ("global_concurrency", 4),
                                         ("cache_ttl_hours", 12)])
def test_config_cannot_raise_hard_limits(tmp_path, field, value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, jobhound_data_dir=tmp_path, **{field: value})


def test_config_can_lower_limits(tmp_path):
    s = Settings(_env_file=None, jobhound_data_dir=tmp_path, budget_aggregator_per_day=30, global_concurrency=2,
                 cache_ttl_hours=48)
    assert s.budget_for("aggregator") == 30 and s.effective_global_concurrency == 2


# ------------------------------------------------------------------ architecture guard
FORBIDDEN = {"httpx", "aiohttp", "requests", "urllib.request", "urllib3", "http.client", "playwright", "socket",
             "ssl", "pycurl", "websockets", "smtplib", "ftplib", "telnetlib", "xmlrpc.client"}
FORBIDDEN_ATTRS = {"open_connection", "create_connection", "start_tls", "urlopen"}
ALLOWED_FILES = {
    "fetch/fetcher.py": {"httpx"},          # the politeness layer: the only scraper network path
    "llm/gateway.py": {"httpx"},            # the LLM gateway client (CT 104 only)
    "notify/smtp.py": {"smtplib", "ssl"},   # email digest (P8), off until configured
}


def _imports(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield a.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module
            for a in node.names:  # "from urllib import request" -> urllib.request
                yield f"{node.module}.{a.name}"
        elif isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
            if name in ("__import__", "import_module") and node.args and isinstance(node.args[0], ast.Constant):
                yield str(node.args[0].value)


def test_only_fetch_imports_http_clients():
    app_dir = Path(__file__).resolve().parent.parent / "app"
    offenders = []
    for py in app_dir.rglob("*.py"):
        rel = py.relative_to(app_dir).as_posix()
        allowed = ALLOWED_FILES.get(rel, set())
        tree = ast.parse(py.read_text())
        for n in _imports(tree):
            hit = next((f for f in FORBIDDEN if n == f or n.startswith(f + ".")), None)
            if hit and hit not in allowed:
                offenders.append(f"{rel}: {n}")
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ATTRS and rel not in ALLOWED_FILES:
                offenders.append(f"{rel}: .{node.attr}")
    assert offenders == []


def test_guard_catches_from_import_forms():
    tree = ast.parse("from urllib import request\nfrom http import client\nimport importlib\n"
                     "importlib.import_module('httpx')")
    names = set(_imports(tree))
    assert {"urllib.request", "http.client", "httpx"} <= names


def test_full_page_with_recaptcha_form_is_not_a_block():
    from app.fetch.blocks import has_captcha_markers

    text = " ".join(f"Open role number {i} in robotics hardware, perception and controls." for i in range(80))
    page = (f"<html><body><main>{text}</main><form><div class='g-recaptcha' data-sitekey='x'></div>"
            f"<p>This site is protected by reCAPTCHA.</p></form></body></html>").encode()
    assert not has_captcha_markers(page, "text/html")


@pytest.mark.parametrize("page", [b"<html><title>Captcha</title><p>Please solve the captcha to continue.</p></html>",
                                  b"<html><body>" + b"x " * 3000 + b"<p>Verify you are human</p></body></html>",
                                  b"<div id='px-captcha'></div>" + b"<p>lots of text</p>" * 500])
def test_challenge_pages_still_blocks(page):
    from app.fetch.blocks import has_captcha_markers

    assert has_captcha_markers(page, "text/html")
