"""P8: scheduler rules, toggles across restart, notifications/digest, SMTP stub, seed round trip, stats."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from app import scheduler as S
from app.db import make_engine, make_sessionmaker, session_scope
from app.embed.fake import FakeEmbedder
from app.llm.gateway import Gateway
from app.models import Company, Job, Match, Notification, Resume, SearchProfile, Source
from app.notify import digest
from app.seed import export_seed, import_seed
from app.stats import FIELDS, stats
from app.web.runtime import Runtime
from tests.fakes import SAMPLE_MASTER, FakeGateway

SEED = Path(__file__).resolve().parent.parent / "deploy" / "seed.yaml"


# ------------------------------------------------------------------ schedule rules
@pytest.mark.parametrize("expr", ["0 * * * *", "0 */12 * * *", "0 7,19 * * *"])
def test_indeed_more_often_than_24h_rejected(migrated, sm, expr):
    with pytest.raises(S.ScheduleRejected):
        S.set_indeed_cron(migrated, sm, expr)


def test_indeed_daily_accepted(migrated, sm):
    S.set_indeed_cron(migrated, sm, "0 7 * * *")
    assert S.indeed_cron(sm) == "0 7 * * *"


@pytest.mark.parametrize("expr,ok", [("0 */2 * * *", False), ("*/30 * * * *", False), ("0 */6 * * *", True),
                                     ("30 6 * * *", True), ("0 6,18 * * 1-5", True)])
def test_profile_cron_min_6h(migrated, sm, expr, ok):
    with session_scope(sm) as s:
        p = SearchProfile(name="p", keywords={}, filters={})
        s.add(p)
        s.flush()
        pid = p.id
    if ok:
        S.set_profile_cron(migrated, sm, pid, expr)
    else:
        with pytest.raises(S.ScheduleRejected):
            S.set_profile_cron(migrated, sm, pid, expr)


@pytest.mark.parametrize("t", ["02:00", "00:00", "05:29", "23:15"])
def test_llm_window_in_quiet_hours_rejected(migrated, sm, t):
    with pytest.raises(S.ScheduleRejected):
        S.set_llm_window(migrated, sm, t)


def test_llm_window_ok(migrated, sm):
    S.set_llm_window(migrated, sm, "07:20")
    assert S.llm_window_time(migrated, sm) == dt.time(7, 20)


def test_watchlist_source_not_due_within_24h():
    now = dt.datetime(2026, 12, 21, 14, 30)
    src = Source(type="watchlist_html", name="w", last_run_at=now - dt.timedelta(hours=12))
    ats = Source(type="greenhouse", name="g", last_run_at=now - dt.timedelta(hours=7))
    assert not S._source_due(src, now) and S._source_due(ats, now)
    assert not S._source_due(Source(type="indeed", name="i", last_run_at=now - dt.timedelta(hours=20)), now)


# ------------------------------------------------------------------ scheduler + restart
def _runtime(settings, sm, clock):
    return Runtime(settings=settings, sm=sm, clock=clock, embedder_factory=FakeEmbedder,
                   gateway_factory=lambda: Gateway(settings, clock=clock))


async def test_jobs_follow_toggles_and_survive_restart(migrated, sm, clock):
    with session_scope(sm) as s:
        a = SearchProfile(name="A", keywords={}, filters={}, enabled=True)
        b = SearchProfile(name="B", keywords={}, filters={}, enabled=True, schedule_cron="0 */6 * * *")
        s.add_all([a, b, Source(type="indeed", name="Indeed", domain="www.indeed.com", config={})])
        s.flush()
        aid, bid = a.id, b.id
    sch = S.build(_runtime(migrated, sm, clock))
    assert {j["id"] for j in sch.jobs()} == {f"profile:{aid}", f"profile:{bid}", "indeed", "llm_window", "sync"}
    with session_scope(sm) as s:
        s.get(SearchProfile, aid).enabled = False
    sch.sync()
    sch.shutdown()
    # "restart": new engine/sessionmaker/scheduler on the same DB
    eng = make_engine(migrated)
    sm2 = make_sessionmaker(eng)
    sch2 = S.build(_runtime(migrated, sm2, clock), start=False)
    sch2.sched.start(paused=True)
    ids = {j.id for j in sch2.sched.get_jobs()}
    assert f"profile:{aid}" not in ids and f"profile:{bid}" in ids and "llm_window" in ids
    with session_scope(sm2) as s:
        assert s.get(SearchProfile, aid).enabled is False and s.get(SearchProfile, bid).enabled is True
    sch2.shutdown()
    eng.dispose()


async def test_invalid_stored_cron_is_skipped_not_run(migrated, sm, clock):
    with session_scope(sm) as s:
        s.add(SearchProfile(name="bad", keywords={}, filters={}, schedule_cron="*/5 * * * *"))
    sch = S.build(_runtime(migrated, sm, clock))
    res = sch.sync()
    assert res["skipped"] == ["profile:1"] and "profile:1" not in {j["id"] for j in sch.jobs()}
    sch.shutdown()


async def test_disabled_resume_disables_profile_job(migrated, sm, clock):
    with session_scope(sm) as s:
        r = Resume(label="r", master=SAMPLE_MASTER, enabled=False)
        s.add(r)
        s.flush()
        s.add(SearchProfile(name="p", keywords={}, filters={}, resume_id=r.id))
    sch = S.build(_runtime(migrated, sm, clock))
    assert {j["id"] for j in sch.jobs()} == {"llm_window", "sync"}
    sch.shutdown()


async def test_llm_window_job_drains_then_digests(migrated, sm, clock, mock, monkeypatch):
    from app.pipeline.matching import match_profile
    from tests.test_p5_llm import _seed

    gw = FakeGateway(clock).install(mock)
    s2 = migrated.model_copy(update={"llm_api_key": SecretStr("k")})
    S._RUNTIME = _runtime(s2, sm, clock)
    pid = _seed(sm, 3)
    match_profile(sm, s2, FakeEmbedder(), pid, now=clock.now())
    sent = []
    monkeypatch.setattr(digest.SMTPNotifier, "enabled", property(lambda self: True))
    monkeypatch.setattr(digest.SMTPNotifier, "send", lambda self, subj, text, html=None: sent.append((subj, text)))
    out = await S.llm_window_job()
    assert out["drain"]["processed"] == 3 and gw.chat_calls == 3
    assert out["digest"]["status"] == "sent" and out["digest"]["matches_ge_70"] == 3
    assert "Senior Perception Engineer" in sent[0][1]


# ------------------------------------------------------------------ digest / notifications
def _scored_match(sm, score, *, created):
    with session_scope(sm) as s:
        c = Company(name=f"C{score}", normalized_name=f"c{score}")
        p = s.scalars(select(SearchProfile)).first() or SearchProfile(name="p", keywords={}, filters={})
        s.add_all([c, p])
        s.flush()
        j = Job(fingerprint=f"f{score}{created}", title=f"Job {score}", company_id=c.id,
                canonical_url="javascript:alert(1)" if score == 71 else f"https://x.example/{score}")
        s.add(j)
        s.flush()
        s.add(Match(job_id=j.id, profile_id=p.id, llm_score=score, embed_score=0.5, created_at=created,
                    rationale={"one_line_pitch": "pitch"}))


class FakeNotifier:
    name = "fake"
    enabled = True

    def __init__(self):
        self.sent = []

    def send(self, subject, text, html=None):
        self.sent.append((subject, text, html))


def test_digest_only_new_ge_70_and_unscored(migrated, sm, clock):
    now = clock.now()
    _scored_match(sm, 85, created=now - dt.timedelta(hours=2))
    _scored_match(sm, 71, created=now - dt.timedelta(hours=2))
    _scored_match(sm, 50, created=now - dt.timedelta(hours=2))
    _scored_match(sm, 90, created=now - dt.timedelta(days=3))  # before the last digest window
    n = FakeNotifier()
    res = digest.send_digest(migrated, sm, now=now, notifier=n)
    assert res == {"status": "sent", "matches_ge_70": 2, "unscored": 0}
    subj, text, html = n.sent[0]
    assert "Job 85" in text and "Job 71" in text and "Job 50" not in text and "Job 90" not in text
    assert "javascript:" not in text and "javascript:" not in html
    # nothing new since: no second email
    assert digest.send_digest(migrated, sm, now=now + dt.timedelta(hours=1), notifier=n)["status"] == "nothing_new"
    assert len(n.sent) == 1
    with session_scope(sm) as s:
        assert [x.kind for x in s.scalars(select(Notification))] == ["digest"]


def test_smtp_disabled_until_configured(migrated):
    from app.notify.smtp import SMTPNotifier

    assert SMTPNotifier(migrated).enabled is False
    assert digest.send_test_email(migrated)["status"] == "not_configured"


def test_smtp_stub_sends(migrated, monkeypatch):
    from app.notify import smtp as smtpmod

    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, context=None):
            sent.append(("starttls",))

        def login(self, u, p):
            sent.append(("login", u))

        def send_message(self, msg):
            sent.append(("send", msg["To"], msg["Subject"]))

    monkeypatch.setattr(smtpmod.smtplib, "SMTP", FakeSMTP)
    s2 = migrated.model_copy(update={"smtp_host": "smtp.example.invalid", "smtp_from": "jh@example.invalid",
                                     "smtp_to": "me@example.invalid", "smtp_user": "u", "smtp_pass": SecretStr("p")})
    assert digest.send_test_email(s2)["status"] == "sent"
    assert sent[0] == ("connect", "smtp.example.invalid", 587) and ("starttls",) in sent
    assert sent[-1] == ("send", "me@example.invalid", "JobHound test email")


# ------------------------------------------------------------------ seed + stats
def test_seed_round_trip_is_lossless(migrated, sm):
    src = yaml.safe_load(SEED.read_text())
    res = import_seed(migrated, sm, SEED.read_text())
    assert res["profiles"] == 3 and res["watchlist"] == 14 and res["excluded"] == 1
    out = export_seed(migrated, sm)
    assert out == src
    with session_scope(sm) as s:  # the placeholder became the real (configured) employer, which is excluded
        assert s.scalars(select(Company).where(Company.normalized_name == "examplecorp")).one().excluded
        assert len(s.scalars(select(Source).where(Source.type == "watchlist_html")).all()) == 14
        assert s.scalars(select(Source).where(Source.type == "indeed")).one().enabled


def test_seed_with_known_ats_creates_ats_source_and_round_trips(migrated, sm):
    data = {"excluded_companies": ["Some Corp"], "profiles": [
        {"name": "P", "keywords": ["lidar"], "exclude_keywords": ["intern"], "locations": ["Bay Area"], "remote_ok": False,
         "seniority": ["senior"], "salary_floor": 150000, "must_have": ["c++"], "max_age_days": 30,
         "remote_types": ["remote"], "schedule_cron": "0 */6 * * *", "enabled": False}],
        "watchlist": [{"company": "Acme Robotics", "careers_url": "https://acme.example/careers",
                       "ats_type": "greenhouse", "ats_slug": "acmerobotics"},
                      {"company": "Volt", "careers_url": None, "ats_type": "workday",
                       "ats_slug": "volt.wd1.myworkdayjobs.com/External"}]}
    import_seed(migrated, sm, data)
    assert export_seed(migrated, sm) == data
    with session_scope(sm) as s:
        types = {x.type: x for x in s.scalars(select(Source))}
        assert types["greenhouse"].config["slug"] == "acmerobotics"
        assert types["workday"].domain == "volt.wd1.myworkdayjobs.com"


def test_seed_rejects_too_frequent_profile_cron(migrated, sm):
    with pytest.raises(S.ScheduleRejected):
        import_seed(migrated, sm, {"profiles": [{"name": "x", "keywords": [], "schedule_cron": "0 * * * *"}]})


def test_stats_has_exactly_the_spec_fields(migrated, sm, clock):
    out = stats(sm, clock.now() - dt.timedelta(days=7))
    spec = ("runs, jobs_fetched, jobs_new, jobs_merged_as_duplicates, jobs_active, requests_by_domain, cache_hit_rate, "
            "blocks_by_domain, breaker_trips, scrape_seconds_p50, scrape_seconds_p95, llm_calls, llm_parse_failures, "
            "llm_latency_s_p50, llm_latency_s_p95, llm_tokens_in, llm_tokens_out, auto_wakes, queued_llm_items, "
            "suspicious_text_flags, matches_scored, matches_score_ge_70, test_count").split(", ")
    assert list(out) == spec == list(FIELDS)
    assert out["test_count"] > 150  # test functions (parametrized cases count once)
    json.dumps(out, default=str)


def test_cli_seed_and_stats(migrated, monkeypatch, capsys, tmp_path):
    from app import cli

    monkeypatch.setattr(cli, "get_settings", lambda: migrated)
    assert cli.main(["import-seed", str(SEED), "--summary-json"]) == 0
    assert json.loads(capsys.readouterr().out)["profiles"] == 3
    cli.main(["export-seed"])
    assert yaml.safe_load(capsys.readouterr().out)["excluded_companies"] == ["<CURRENT_EMPLOYER>"]
    cli.main(["stats", "--since", "2026-12-01", "--summary-json"])
    assert set(json.loads(capsys.readouterr().out)) == set(FIELDS)


# ------------------------------------------------------------------ pages
@pytest.fixture
def client(migrated, sm, clock, mock):
    from app.main import create_app

    FakeGateway(clock).install(mock)
    rt = _runtime(migrated, sm, clock)
    with TestClient(create_app(migrated, runtime=rt)) as c:
        yield c


def test_admin_pages_render(client, migrated, sm):
    import_seed(migrated, sm, SEED.read_text())
    for url in ("/", "/profiles", "/companies", "/schedules", "/settings", "/notifications", "/jobs", "/resumes"):
        r = client.get(url)
        assert r.status_code == 200, url
    assert "Pause all scraping" in client.get("/").text
    assert "GPU PC" in client.get("/schedules").text


def test_kill_switch_toggle_persists(client, sm):
    from app.db import get_setting
    from app.fetch.fetcher import KILL_SWITCH_KEY

    client.post("/kill-switch", data={"paused": "1"})
    with session_scope(sm) as s:
        assert get_setting(s, KILL_SWITCH_KEY) is True
    assert "All scraping is paused" in client.get("/").text
    client.post("/kill-switch", data={"paused": "0"})
    with session_scope(sm) as s:
        assert get_setting(s, KILL_SWITCH_KEY) is False


def test_ui_rejects_bad_schedules(client):
    r = client.post("/schedules/indeed", data={"cron": "0 * * * *"}, follow_redirects=False)
    assert "Rejected" in r.headers["location"]
    r = client.post("/schedules/llm-window", data={"time": "02:00"}, follow_redirects=False)
    assert "Rejected" in r.headers["location"]
    r = client.post("/profiles/save", data={"name": "x", "schedule_cron": "0 * * * *"}, follow_redirects=False)
    assert "Rejected" in r.headers["location"]


def test_profile_and_source_toggles(client, sm):
    client.post("/profiles/save", data={"name": "AI", "titles": "lidar\nradar", "locations": "Bay Area",
                                        "remote_ok": "1", "seniority": ["senior", "staff"], "enabled": "1"})
    with session_scope(sm) as s:
        p = s.scalars(select(SearchProfile)).one()
        assert p.keywords["titles"] == ["lidar", "radar"] and p.filters["seniority"] == ["senior", "staff"]
        pid = p.id
        src = Source(type="greenhouse", name="g", domain="boards-api.greenhouse.io", config={"slug": "x"})
        s.add(src)
        s.flush()
        sid = src.id
    client.post(f"/profiles/{pid}/toggle")
    client.post(f"/sources/{sid}/toggle")
    with session_scope(sm) as s:
        assert s.get(SearchProfile, pid).enabled is False and s.get(Source, sid).enabled is False


def test_company_add_with_known_ats(client, sm):
    client.post("/companies/add", data={"name": "Acme Robotics", "careers_url": "https://acme.example/careers",
                                        "ats_type": "lever", "ats_slug": "acme"})
    with session_scope(sm) as s:
        src = s.scalars(select(Source)).one()
        assert src.type == "lever" and src.config["slug"] == "acme"


def test_company_add_detects_via_careers_page(client, sm, mock):
    import httpx

    mock.get("https://kestrel.example/careers").mock(return_value=httpx.Response(
        200, html='<a href="https://jobs.ashbyhq.com/kestrel">Jobs</a>'))
    r = client.post("/companies/add", data={"name": "Kestrel", "careers_url": "https://kestrel.example/careers"},
                    follow_redirects=False)
    assert "detected+ashby" in r.headers["location"] or "detected%20ashby" in r.headers["location"]
    with session_scope(sm) as s:
        assert s.scalars(select(Source)).one().type == "ashby"


async def test_sync_picks_up_edits_from_other_processes(migrated, sm, clock):
    sch = S.build(_runtime(migrated, sm, clock))
    assert "profile:1" not in {j["id"] for j in sch.jobs()}
    with session_scope(sm) as s:  # e.g. `jobhound import-seed` from the CLI
        s.add(SearchProfile(name="new", keywords={}, filters={}))
    S.sync_job()
    assert "profile:1" in {j["id"] for j in sch.jobs()}
    sch.shutdown()


def test_bulk_import_via_ui_runs_as_a_task(client, sm):
    from tests.conftest import wait_task

    r = client.post("/companies/bulk", data={"text": "https://jobs.lever.co/zephyr\nhttps://apply.workable.com/kestrel/"},
                    follow_redirects=False)
    t = wait_task(client, r.headers["location"])
    assert t["ok"] and "2 with a job board" in t["message"]
    assert "Import many companies" in client.get("/companies").text
    with session_scope(sm) as s:
        assert sorted(x.type for x in s.scalars(select(Source))) == ["lever", "workable"]


def test_job_api_card_and_toggle(client, sm):
    page = client.get("/schedules").text
    assert "Job search APIs" in page and "needs a free key" in page and "Adzuna" in page
    r = client.post("/sources/api/adzuna/toggle", follow_redirects=False)
    assert "needs its key" in r.headers["location"].replace("+", " ").replace("%20", " ")
    with session_scope(sm) as s:
        src = s.scalars(select(Source).where(Source.type == "adzuna")).one()
        assert src.enabled and src.domain == "api.adzuna.com"
