"""P7: tailoring diff + guardrail, cover letters + banned phrases + export. Fake gateway only."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from app.db import session_scope
from app.embed.fake import FakeEmbedder
from app.letters.generate import check_letter
from app.llm.gateway import Gateway
from app.models import Company, CoverLetter, Job, Match, Resume, ResumeVersion, SearchProfile, Source
from app.pipeline.dedupe import ingest
from app.pipeline.matching import match_profile
from app.resume import tailor as T
from app.resume.guardrail import Guardrail
from app.resume.schema import normalize_master
from app.sources.base import RawJob
from app.web.runtime import Runtime
from tests.conftest import wait_task
from tests.fakes import SAMPLE_MASTER, FakeGateway, default_score

MASTER = normalize_master(SAMPLE_MASTER)
POSTING = ("Senior Perception Engineer at Acme Robotics. Requirements: lidar perception, sensor fusion, C++, "
           "Kubernetes, 5+ years. You will own calibration for our robot fleet.")

GOOD = {"type": "rephrase_bullet", "role_id": "w1", "source_bullet_id": "w1b1",
        "text": "Designed radar-camera sensor fusion in C++ using Kalman filters.", "order": [], "category": "",
        "items": [], "reason": "fusion + C++"}
FAKE_METRIC = dict(GOOD, text="Built radar-camera sensor fusion with Kalman filters in C++, cutting false positives 35%.")
NEW_EMPLOYER = dict(GOOD, source_bullet_id="w1b2", text="Led calibration tooling at Waymo for 40 test vehicles.")
POSTING_SKILL = dict(GOOD, text="Built lidar sensor fusion with Kalman filters in C++ on Kubernetes.")
REORDER = {"type": "reorder_bullets", "role_id": "w1", "source_bullet_id": "", "text": "", "order": ["w1b2", "w1b1"],
           "category": "", "items": [], "reason": "calibration first"}
BAD_ORDER = dict(REORDER, order=["w1b2", "w9b9"])
DROP = {"type": "drop_bullet", "role_id": "w2", "source_bullet_id": "w2b1", "text": "", "order": [], "category": "",
        "items": [], "reason": "space"}
SKILLS = {"type": "reorder_skills", "role_id": "", "source_bullet_id": "", "text": "", "order": [],
          "category": "Software", "items": ["C++", "ROS", "Python"], "reason": ""}
NEW_SKILL = dict(SKILLS, items=["C++", "Kubernetes", "Python", "ROS"])
SUMMARY = {"type": "summary_rewrite", "role_id": "", "source_bullet_id": "", "text":
           "Sensor fusion and calibration engineer with radar and camera perception experience on autonomous vehicles.",
           "order": [], "category": "", "items": [], "reason": ""}
SUMMARY_STUFFED = dict(SUMMARY, text="Lidar perception engineer with sensor fusion experience.")


# ------------------------------------------------------------------ guardrail (acceptance)
def test_injected_fake_metric_is_blocked():
    reviewed = T.review_changes([GOOD, FAKE_METRIC], MASTER, POSTING)
    assert reviewed[0]["blocked"] is False
    assert reviewed[1]["blocked"] is True
    assert {"kind": "number", "token": "35%"} in reviewed[1]["issues"]


@pytest.mark.parametrize("change,blocked,kind", [
    (GOOD, False, None), (FAKE_METRIC, True, "number"), (NEW_EMPLOYER, True, "new_term"),
    (POSTING_SKILL, True, "known_skill"), (REORDER, False, None), (BAD_ORDER, True, "bad_order"),
    (DROP, False, None), (SKILLS, False, None), (NEW_SKILL, True, "known_skill"),
    (SUMMARY, False, None), (SUMMARY_STUFFED, True, None),
    (dict(GOOD, source_bullet_id="w7b7"), True, "missing_source"),
    (dict(GOOD, source_bullet_id=""), True, "missing_source"),
])
def test_change_validation(change, blocked, kind):
    r = T.review_changes([change], MASTER, POSTING)[0]
    assert r["blocked"] is blocked
    if kind:
        assert kind in {i["kind"] for i in r["issues"]}


def test_number_must_come_from_the_cited_bullet():
    # "40" exists in w1b2 but not in w1b1: borrowing it is blocked
    r = T.review_changes([dict(GOOD, text="Built radar-camera sensor fusion for 40 vehicles in C++.")], MASTER, POSTING)[0]
    assert r["blocked"] and r["issues"][0] == {"kind": "number", "token": "40"}


def test_apply_changes():
    doc = T.apply_changes(MASTER, [GOOD, REORDER, DROP, SKILLS, SUMMARY])
    assert [b["id"] for b in doc["work"][0]["highlights"]] == ["w1b2", "w1b1"]
    assert doc["work"][0]["highlights"][1]["text"].startswith("Designed radar-camera")
    assert doc["work"][1]["highlights"] == []
    assert doc["skills"][0]["items"] == ["C++", "ROS", "Python"]
    assert MASTER["work"][0]["highlights"][0]["text"].startswith("Built")  # master untouched


def test_keyword_coverage_informational():
    kws = T.jd_keywords(POSTING)
    cov = T.keyword_coverage(MASTER, kws)
    assert "c++" in cov["found"] and "kubernetes" in cov["missing"] and "lidar" in cov["missing"]


# ------------------------------------------------------------------ app fixtures
LETTER_PARAS = [
    "Your posting for a Senior Perception Engineer at Acme Robotics asks for sensor fusion and C++. At Example "
    "Autonomy I built radar-camera sensor fusion with Kalman filters in C++, and that work runs on our test vehicles "
    "every day. I would bring the same approach to your perception team and its robot fleet, starting with the "
    "fusion work your team describes and the calibration that keeps it honest over time.",
    "You also need someone who owns calibration. I led calibration tooling for 40 test vehicles, which meant "
    "building the tooling, checking the results against the vehicles, and keeping the process repeatable for the "
    "rest of the team. That maps directly to the calibration ownership in your posting, and it is the part of "
    "perception work I enjoy most because small errors there show up everywhere downstream in a fleet.",
    "Before perception, at Sample Motors I owned ESC/ABS validation on two vehicle programs as a brake systems "
    "engineer. That taught me to treat validation as part of the design rather than an afterthought, and to work "
    "closely with the people who build and test the hardware. I think that background would help your team move "
    "a perception stack from a test vehicle to a fleet that runs reliably in real conditions every day.",
    "I would welcome the chance to talk about how my radar and camera perception experience could help Acme "
    "Robotics. Thank you for your time and for reading this letter, and I look forward to hearing from your team "
    "about the next steps for this role and the work ahead for your perception group.",
]


def letter_json(paras=None, extra="") -> str:
    ps = [dict(text=p, evidence_bullet_ids=["w1b1"]) for p in (paras or LETTER_PARAS)]
    if extra:
        ps[0]["text"] += " " + extra
    return json.dumps({"greeting": "Dear Hiring Team,", "paragraphs": ps,
                       "requirements_addressed": [{"requirement": "sensor fusion", "evidence_bullet_ids": ["w1b1"]},
                                                  {"requirement": "calibration", "evidence_bullet_ids": ["w1b2"]}],
                       "closing": "Sincerely,\nAlex Example"})


class Script:
    """Per-schema scripted responses for the fake gateway."""

    def __init__(self):
        self.queue: dict[str, list[str]] = {}

    def __call__(self, body):
        name = (body.get("response_format") or {}).get("json_schema", {}).get("name")
        q = self.queue.get(name)
        if q:
            return q.pop(0) if len(q) > 1 else q[0]
        return default_score(body)


@pytest.fixture
def script():
    return Script()


@pytest.fixture
def fake_gw(clock, mock, script):
    g = FakeGateway(clock).install(mock)
    g.responder = script
    return g


@pytest.fixture
def seeded(sm):
    with session_scope(sm) as s:
        r = Resume(label="Alex", master=MASTER, is_default=True)
        src = Source(type="greenhouse", name="gh", domain="boards-api.greenhouse.io", config={})
        s.add_all([r, src])
        s.flush()
        ingest(s, src, [RawJob("greenhouse", "1", "Senior Perception Engineer", "Acme Robotics",
                               "https://job-boards.greenhouse.io/acme/jobs/1", "Oakland, CA", POSTING)])
        return {"resume_id": r.id, "job_id": s.scalars(select(Job.id)).one()}


@pytest.fixture
def client(migrated, sm, clock, fake_gw):
    from app.main import create_app

    s = migrated.model_copy(update={"llm_api_key": SecretStr("k")})
    rt = Runtime(settings=s, sm=sm, clock=clock, embedder_factory=FakeEmbedder,
                 gateway_factory=lambda: Gateway(s, clock=clock))
    with TestClient(create_app(s, runtime=rt)) as c:
        yield c


# ------------------------------------------------------------------ tailoring flow
def test_tailor_flow_accept_only_valid_changes(client, sm, seeded, script, fake_gw):
    jid, rid = seeded["job_id"], seeded["resume_id"]
    script.queue["tailor_resume"] = [json.dumps({"changes": [GOOD, FAKE_METRIC, REORDER, NEW_SKILL]})]
    r = client.post(f"/jobs/{jid}/tailor", data={"resume_id": rid}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(f"/jobs/{jid}?task=")
    t = wait_task(client, r.headers["location"])
    assert t["ok"] and t["result_url"].startswith("/tailor/")
    vid = int(t["result_url"].split("/")[-1])
    page = client.get(f"/tailor/{vid}")
    assert page.status_code == 200 and "number: 35%" in page.text and "Keyword coverage" in page.text
    # a crafted POST selecting the blocked change is refused server-side
    r = client.post(f"/tailor/{vid}/accept", data={"change": ["0", "1"]}, follow_redirects=False)
    assert "Refused" in r.headers["location"]
    with session_scope(sm) as s:
        assert not s.scalars(select(ResumeVersion).where(ResumeVersion.status == "accepted")).all()
    # valid ones are accepted into a tailored version; master untouched
    r = client.post(f"/tailor/{vid}/accept", data={"change": ["0", "2"]}, follow_redirects=False)
    assert "Accepted" in r.headers["location"]
    with session_scope(sm) as s:
        acc = s.scalars(select(ResumeVersion).where(ResumeVersion.status == "accepted")).one()
        assert acc.job_id == jid
        assert [b["id"] for b in acc.json["work"][0]["highlights"]] == ["w1b2", "w1b1"]
        assert s.get(Resume, rid).master == MASTER
        acc_id = acc.id
    assert client.get(f"/resumes/{rid}/download.md?version={acc_id}").text.count("Designed radar-camera") == 1
    # apply to master only on the explicit action
    client.post(f"/tailor/{acc_id}/apply-to-master")
    with session_scope(sm) as s:
        assert s.get(Resume, rid).master["work"][0]["highlights"][0]["id"] == "w1b2"
        assert s.scalars(select(ResumeVersion).where(ResumeVersion.status == "master_history")).first() is not None
    sent = fake_gw.payloads[-1]
    assert "<master_resume>" in sent["messages"][1]["content"] and "tools" not in sent


def test_accept_rechecks_against_current_master(migrated, sm, seeded):
    with session_scope(sm) as s:
        v = ResumeVersion(resume_id=seeded["resume_id"], job_id=seeded["job_id"], json=MASTER, status="draft",
                          diff={"changes": [dict(FAKE_METRIC, blocked=False, issues=[])]})  # tampered: marked OK
        s.add(v)
        s.flush()
        vid = v.id
    with pytest.raises(T.AcceptRefused):
        T.accept(sm, vid, [0])


# ------------------------------------------------------------------ cover letters
def test_banned_phrase_triggers_one_regenerate(client, sm, seeded, script, fake_gw):
    script.queue["cover_letter"] = [letter_json(extra="I am passionate about robots."), letter_json()]
    r = client.post(f"/jobs/{seeded['job_id']}/cover-letter",
                    data={"resume_id": seeded["resume_id"], "tone": "direct", "notes": ""}, follow_redirects=False)
    t = wait_task(client, r.headers["location"])
    assert t["ok"] and t["result_url"].startswith("/letters/")
    assert fake_gw.chat_calls == 2  # first draft rejected, regenerated once
    assert "previous draft was rejected" in fake_gw.payloads[1]["messages"][1]["content"]
    with session_scope(sm) as s:
        cl = s.scalars(select(CoverLetter)).one()
        assert cl.meta["issues"] == [] and cl.meta["blocked"] is False
        assert "passionate" not in cl.text.lower()
        lid = cl.id
    d = client.get(f"/letters/{lid}/download.docx")
    assert d.status_code == 200 and d.headers["content-type"].startswith("application/vnd.openxml")
    assert client.get(f"/letters/{lid}/download.md").text.startswith("Dear Hiring Team,")


def test_banned_phrase_twice_blocks_export_until_user_edits(client, sm, seeded, script, fake_gw):
    script.queue["cover_letter"] = [letter_json(extra="This is a perfect fit.")]
    r = client.post(f"/jobs/{seeded['job_id']}/cover-letter", data={"resume_id": seeded["resume_id"]},
                    follow_redirects=False)
    wait_task(client, r.headers["location"])
    assert fake_gw.chat_calls == 2  # never more than one regenerate
    with session_scope(sm) as s:
        cl = s.scalars(select(CoverLetter)).one()
        assert cl.meta["blocked"] and {"kind": "banned_phrase", "token": "perfect fit"} in cl.meta["issues"]
        lid, text = cl.id, cl.text
    r = client.get(f"/letters/{lid}/download.pdf", follow_redirects=False)
    assert r.status_code == 303
    assert "Export+refused" in r.headers["location"] or "Export%20refused" in r.headers["location"]
    r = client.post(f"/letters/{lid}/save", data={"text": text.replace(" This is a perfect fit.", "")},
                    follow_redirects=False)
    new_id = int(r.headers["location"].split("/")[2].split("?")[0])
    assert client.get(f"/letters/{new_id}/download.md").status_code == 200
    with session_scope(sm) as s:
        assert len(s.scalars(select(CoverLetter)).all()) == 2  # every version stored


@pytest.mark.parametrize("extra,kind", [
    ("I also deployed it on Kubernetes.", "known_skill"),
    ("It cut false positives by 35%.", "number"),
    ("Earlier I worked at Waymo.", "new_term"),
    ("I bring 5+ years in lidar.", "known_skill"),
    ("I bring 5+ years of perception work.", "number"),
    ("I used Bazel and Snowflake daily.", "known_skill"),
    ("I hold a Stanford PhD.", "new_term"),
    ("Over ten years I cut errors by thirty percent.", "number"),
    ("I previously worked at Acme Robotics.", "claimed_target"),
])
def test_letter_fabrication_checks(migrated, extra, kind):
    text = "Dear Hiring Team,\n\n" + LETTER_PARAS[0] + " " + extra + "\n\nSincerely,\nAlex Example"
    issues = check_letter(text, resume_doc=MASTER, posting=POSTING + " Must know Bazel and Snowflake. Stanford PhD.",
                          notes="", settings=migrated, target_names=["Acme Robotics", "Senior Perception Engineer"])
    assert kind in {i["kind"] for i in issues}


def test_letter_may_name_company_and_use_notes(migrated):
    text = ("Dear Hiring Team,\n\n" + LETTER_PARAS[0] + " I relocated from Detroit to Oakland."
            + "\n\nSincerely,\nAlex Example")
    issues = check_letter(text, resume_doc=MASTER, posting=POSTING, notes="mention I relocated from Detroit",
                          settings=migrated, target_names=["Acme Robotics", "Senior Perception Engineer"])
    assert issues == []


def test_short_letter_regenerated_once(client, sm, seeded, script, fake_gw):
    script.queue["cover_letter"] = [letter_json(paras=[LETTER_PARAS[0][:200]] * 3), letter_json()]
    r = client.post(f"/jobs/{seeded['job_id']}/cover-letter", data={"resume_id": seeded["resume_id"]},
                    follow_redirects=False)
    wait_task(client, r.headers["location"])
    assert fake_gw.chat_calls == 2
    with session_scope(sm) as s:
        assert s.scalars(select(CoverLetter)).one().meta["issues"] == []


# ------------------------------------------------------------------ jobs pages
def test_jobs_pages_and_actions(client, migrated, sm, seeded):
    with session_scope(sm) as s:
        p = SearchProfile(name="AI", keywords={"titles": ["perception engineer"]}, filters={})
        s.add(p)
        s.flush()
        pid = p.id
    match_profile(sm, migrated, FakeEmbedder(), pid, now=__import__("app.timeutil", fromlist=["x"]).utcnow())
    lst = client.get("/jobs")
    assert lst.status_code == 200 and "Senior Perception Engineer" in lst.text and "not yet scored" in lst.text
    d = client.get(f"/jobs/{seeded['job_id']}")
    assert d.status_code == 200 and "Propose tailored edits" in d.text
    client.post(f"/jobs/{seeded['job_id']}/status", data={"status": "hidden"})
    assert "Senior Perception Engineer" not in client.get("/jobs").text
    # hidden never resurfaces, not even under a new profile
    with session_scope(sm) as s:
        p2 = SearchProfile(name="Other", keywords={"titles": ["engineer"]}, filters={})
        s.add(p2)
        s.flush()
        p2id = p2.id
    match_profile(sm, migrated, FakeEmbedder(), p2id, now=__import__("app.timeutil", fromlist=["x"]).utcnow())
    with session_scope(sm) as s:
        assert {m.status for m in s.scalars(select(Match))} == {"hidden"}


def test_job_detail_escapes_posting_html(client, sm):
    with session_scope(sm) as s:
        c = Company(name="Evil", normalized_name="evil")
        s.add(c)
        s.flush()
        s.add(Job(fingerprint="f", title="<script>alert(1)</script>", company_id=c.id,
                  description_text="<img src=x onerror=alert(1)>"))
    r = client.get("/jobs/1")
    assert "<script>alert(1)</script>" not in r.text and "&lt;img" in r.text


# ------------------------------------------------------------------ jobs page filters (D4 feedback)
def test_jobs_page_ignores_empty_filter_fields(client, migrated, sm, seeded):
    r = client.get("/jobs?q=&profile=&status=&remote=&min_score=&sort=rank")
    assert r.status_code == 200
    assert client.get("/jobs?profile=abc&min_score=xyz&sort=bogus").status_code == 200


def test_profiles_only_match_their_title_keywords(migrated, sm, seeded):
    from app.timeutil import utcnow

    with session_scope(sm) as s:
        a = SearchProfile(name="Perception", keywords={"titles": ["perception engineer"]}, filters={})
        b = SearchProfile(name="Chassis", keywords={"titles": ["brake systems"]}, filters={})
        s.add_all([a, b])
        s.flush()
        aid, bid = a.id, b.id
    match_profile(sm, migrated, FakeEmbedder(), aid, now=utcnow())
    match_profile(sm, migrated, FakeEmbedder(), bid, now=utcnow())
    with session_scope(sm) as s:
        assert s.get(Match, (seeded["job_id"], aid)).passed_filters is True
        mb = s.get(Match, (seeded["job_id"], bid))
        assert mb.passed_filters is False and "title" in mb.filter_notes
        from app.models import LlmQueue

        queued = [i.payload for i in s.scalars(select(LlmQueue).where(LlmQueue.status == "queued"))]
        assert {"job_id": seeded["job_id"], "profile_id": aid} in queued
        assert {"job_id": seeded["job_id"], "profile_id": bid} not in queued


def test_stale_queued_scoring_is_cancelled(migrated, sm, seeded):
    from app.models import LlmQueue
    from app.timeutil import utcnow

    with session_scope(sm) as s:
        p = SearchProfile(name="Chassis", keywords={"titles": ["brake systems"]}, filters={})
        s.add(p)
        s.flush()
        pid = p.id
        s.add(LlmQueue(kind="score", payload={"job_id": seeded["job_id"], "profile_id": pid}, status="queued"))
    st = match_profile(sm, migrated, FakeEmbedder(), pid, now=utcnow())
    assert st.cancelled == 1


def test_jobs_since_filter_and_searches_panel(client, migrated, sm, seeded):
    import datetime as dt

    from app.models import RunLog
    from app.timeutil import utcnow

    with session_scope(sm) as s:
        p = SearchProfile(name="Quick search: Alex #1", keywords={"titles": ["perception engineer"]}, filters={},
                          temporary=True)
        s.add(p)
        s.flush()
        pid = p.id
        s.add(RunLog(kind="profile", profile_id=pid, trigger="manual", started_at=utcnow() - dt.timedelta(minutes=5),
                     finished_at=utcnow(), status="ok", jobs_fetched=3, jobs_new=1))
    match_profile(sm, migrated, FakeEmbedder(), pid, now=utcnow())
    page = client.get("/jobs").text
    assert "Searches" in page and "Quick search: Alex #1" in page and "3 found, 1 new" in page
    future = (utcnow() + dt.timedelta(hours=1)).isoformat()
    assert "Senior Perception Engineer" not in client.get(f"/jobs?profile={pid}&since={future}").text
    past = (utcnow() - dt.timedelta(hours=1)).isoformat()
    assert "Senior Perception Engineer" in client.get(f"/jobs?profile={pid}&since={past}").text


async def test_profile_run_refused_while_one_is_running(migrated, sm, fetcher):
    from app.models import RunLog
    from app.services import run_profile

    with session_scope(sm) as s:
        p = SearchProfile(name="P", keywords={"titles": ["x"]}, filters={})
        s.add(p)
        s.flush()
        s.add(RunLog(kind="profile", profile_id=p.id, trigger="manual", started_at=fetcher.clock.now(), status="running"))
        pid = p.id
    res = await run_profile(migrated, sm, fetcher, FakeEmbedder(), pid)
    assert res["status"] == "already_running"
