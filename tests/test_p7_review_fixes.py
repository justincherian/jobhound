"""Regression tests for the P7 guardrail review (DECISIONS.md, "P7 review")."""

from __future__ import annotations

import json

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.db import session_scope
from app.letters.generate import banned_hits, check_letter, save_user_edit
from app.llm.gateway import Gateway
from app.llm.queue import drain, processor
from app.models import CoverLetter, JobSource, LlmQueue, Resume, ResumeVersion, Source
from app.pipeline.dedupe import canonical_url, ingest
from app.pipeline.matching import enqueue
from app.resume import tailor as T
from app.resume.guardrail import Guardrail, number_tokens
from app.sources.base import RawJob
from app.web.common import safe_href
from tests.fakes import FakeGateway
from tests.test_p7_tailor_letters import LETTER_PARAS, MASTER, POSTING, letter_json, seeded  # noqa: F401

G = Guardrail(MASTER, POSTING)


# ------------------------------------------------------------------ 1-3, 5: guardrail bypasses
@pytest.mark.parametrize("text,src", [
    ("Google partnership: Built radar-camera sensor fusion with Kalman filters in C++.", "w1b1"),  # initial noun
    ("Built radar-camera sensor fusion in C++. Microsoft adopted them.", "w1b1"),
    ("Built radar-camera sensor fusion in C++; Stanford collaboration.", "w1b1"),
    ("Stanford-trained engineer built radar-camera sensor fusion.", "w1b1"),
    ("Led calibration tooling for forty test vehicles, cutting cycle time by forty percent.", "w1b2"),  # words
    ("Built radar-camera sensor fusion hitting 10ms latency.", "w1b1"),  # glued unit
    ("Built radar-camera sensor fusion, doubling throughput.", "w1b1"),  # multiplier
    ("Built radar-camera sensor fusion with a decade of tuning.", "w1b1"),
    ("Led calibration tooling for 40 test vehicles, raising throughput 40x.", "w1b2"),  # unit added
    ("Led calibration tooling for 40 test vehicles, saving $40.", "w1b2"),
    ("Led calibration tooling for 40 test vehicles at 40% lower cost.", "w1b2"),
    ("Built radar-camera sensor fusion in C++ and databricks.", "w1b1"),  # lowercase tool
    ("Built radar-camera sensor fusion at Ørsted.", "w1b1"),  # non-ASCII proper noun
    ("Built radar-camera sensor fusion with Kalman filters in C++ on Bazel.", "w1b1"),
])
def test_bypasses_blocked(text, src):
    assert G.check(text, source_ids=[src], require_source=True).blocked


@pytest.mark.parametrize("text,src", [
    ("Designed radar-camera sensor fusion using Kalman filters in C++.", "w1b1"),
    ("Led calibration tooling used by the team for 40 test vehicles.", "w1b2"),
    ("Owned ESC/ABS validation on two vehicle programs.", "w2b1"),
])
def test_honest_rephrasings_pass(text, src):
    assert not G.check(text, source_ids=[src], require_source=True).blocked


def test_number_tokens_units():
    assert number_tokens("10ms, 3GHz, 4x, $4, 40%, forty percent, doubled, 3-fold") == \
        ["10ms", "3ghz", "4x", "$4", "40%", "3fold", "40%", "w:double"]


# ------------------------------------------------------------------ 4: letters
def test_letter_posting_terms_only_outside_first_person(migrated):
    posting = POSTING + " Must know Bazel and Snowflake. Stanford PhD preferred. Director of Autonomy."
    ok = "Dear Hiring Team,\n\nYour posting asks for Bazel, Snowflake and a Stanford PhD.\n\nSincerely,\nAlex Example"
    bad = "Dear Hiring Team,\n\nI hold a Stanford PhD and served as Director of Autonomy.\n\nSincerely,\nAlex Example"
    kw = dict(resume_doc=MASTER, posting=posting, notes="", settings=migrated, target_names=["Acme Robotics"])
    assert not [i for i in check_letter(ok, **kw) if i["kind"] != "banned_phrase"]
    issues = {i["token"] for i in check_letter(bad, **kw)}
    assert {"Stanford", "PhD", "Director"} <= issues


def test_letter_requires_two_backed_requirements(migrated):
    issues = check_letter("Dear Hiring Team,\n\nx\n\nSincerely,", resume_doc=MASTER, posting="", notes="",
                          settings=migrated, requirements=[{"requirement": "a", "evidence_bullet_ids": ["w1b1"]},
                                                           {"requirement": "b", "evidence_bullet_ids": ["zz"]}])
    assert any(i["kind"] == "requirements" for i in issues)


# ------------------------------------------------------------------ 6: user save
def _blocked_letter(sm, seeded):
    with session_scope(sm) as s:
        text = "Dear Hiring Team,\n\nI used Kubernetes daily.\n\nSincerely,"
        cl = CoverLetter(job_id=seeded["job_id"], text=text, meta={"author": "llm", "blocked": True, "issues": [],
                                                                   "resume_id": seeded["resume_id"], "notes": ""})
        s.add(cl)
        s.flush()
        return cl.id, text


def test_unchanged_llm_letter_stays_blocked_even_if_verified(migrated, sm, seeded):
    lid, text = _blocked_letter(sm, seeded)
    new_id = save_user_edit(migrated, sm, lid, text, verified=True)
    with session_scope(sm) as s:
        assert s.get(CoverLetter, new_id).meta["blocked"] is True


def test_edited_letter_with_issues_needs_verification(migrated, sm, seeded):
    lid, text = _blocked_letter(sm, seeded)
    edited = text.replace("daily", "every day")
    a = save_user_edit(migrated, sm, lid, edited)
    b = save_user_edit(migrated, sm, lid, edited, verified=True)
    with session_scope(sm) as s:
        assert s.get(CoverLetter, a).meta["blocked"] is True
        assert s.get(CoverLetter, b).meta["blocked"] is False
        assert s.get(CoverLetter, b).meta["verified_by_user"] is True


# ------------------------------------------------------------------ 7: URLs
@pytest.mark.parametrize("url", ["javascript://example.com/%0aalert(document.domain)", "data:text/html,<b>x</b>",
                                 "file:///etc/passwd", "JAVASCRIPT:alert(1)"])
def test_non_http_urls_never_become_links(sm, url):
    assert canonical_url(url) is None and safe_href(url) == "#"
    with session_scope(sm) as s:
        src = Source(type="greenhouse", name="g", config={})
        s.add(src)
        s.flush()
        ingest(s, src, [RawJob("greenhouse", "1", "Perception Engineer", "Evil", url, "Oakland, CA", "x")])
        assert s.scalars(select(JobSource)).one().source_url is None


def test_safe_href_keeps_https():
    assert safe_href("https://example.com/jobs/1") == "https://example.com/jobs/1"


# ------------------------------------------------------------------ 8: stuck items
async def test_unexpected_processor_error_fails_item(migrated, sm, clock, mock):
    @processor("boom")
    async def _boom(ctx, item):
        raise ZeroDivisionError

    FakeGateway(clock).install(mock)
    g = Gateway(migrated, clock=clock)
    with session_scope(sm) as s:
        item = enqueue(s, "boom", {"x": 1}, origin="user")
        iid = item.id
    res = await drain(migrated, sm, g, clock, origin="user", item_ids=[iid])
    with session_scope(sm) as s:
        it = s.get(LlmQueue, iid)
        assert it.status == "failed" and it.last_error == "error:ZeroDivisionError"
    assert res.failed == 1
    await g.aclose()


# ------------------------------------------------------------------ 9: banned phrases
@pytest.mark.parametrize("text", ["I am passionately curious", "a fast paced environment", "a Fast-Paced  environment",
                                  "I am writing to express my\ninterest", "the perfect fits"])
def test_banned_phrase_variants(text):
    assert banned_hits(text, ["passionate", "fast-paced environment", "I am writing to express my interest",
                              "perfect fit"])


# ------------------------------------------------------------------ 10: letter call cap
async def test_letter_at_most_three_calls(migrated, sm, clock, mock, seeded):
    gw = FakeGateway(clock).install(mock)
    gw.responder = lambda body: "not json"
    g = Gateway(migrated.model_copy(update={"llm_api_key": SecretStr("k")}), clock=clock)
    with session_scope(sm) as s:
        iid = enqueue(s, "cover_letter", {"job_id": seeded["job_id"], "resume_id": seeded["resume_id"]},
                      origin="user").id
    await drain(migrated, sm, g, clock, origin="user", item_ids=[iid])
    assert gw.chat_calls == 2  # first attempt + its parse retry; parse failure ends the item
    gw.responder = lambda body: letter_json(extra="I used Kubernetes daily.")
    with session_scope(sm) as s:
        iid = enqueue(s, "cover_letter", {"job_id": seeded["job_id"], "resume_id": seeded["resume_id"], "tone": "warm"},
                      origin="user").id
    await drain(migrated, sm, g, clock, origin="user", item_ids=[iid])
    assert gw.chat_calls == 4  # one generate + one regenerate
    await g.aclose()


# ------------------------------------------------------------------ 11: data integrity
async def test_version_from_another_resume_refused(migrated, sm, clock, mock, seeded):
    FakeGateway(clock).install(mock)
    g = Gateway(migrated, clock=clock)
    with session_scope(sm) as s:
        other = Resume(label="B", master=MASTER)
        s.add(other)
        s.flush()
        v = ResumeVersion(resume_id=other.id, json=MASTER, status="accepted")
        s.add(v)
        s.flush()
        iid = enqueue(s, "cover_letter", {"job_id": seeded["job_id"], "resume_id": seeded["resume_id"],
                                          "resume_version_id": v.id}, origin="user").id
    await drain(migrated, sm, g, clock, origin="user", item_ids=[iid])
    with session_scope(sm) as s:
        assert s.get(LlmQueue, iid).last_error == "bad_resume_version"
    await g.aclose()


def test_apply_to_master_refuses_stale_version(migrated, sm, seeded):
    from app.resume.service import update_master

    with session_scope(sm) as s:
        d = ResumeVersion(resume_id=seeded["resume_id"], job_id=seeded["job_id"], json=MASTER, status="draft",
                          diff={"changes": [{"type": "reorder_bullets", "role_id": "w1", "order": ["w1b2", "w1b1"]}]})
        s.add(d)
        s.flush()
        did = d.id
    vid = T.accept(sm, did, [0])
    edited = json.loads(json.dumps(MASTER))
    edited["summary"] = "Edited after accept."
    update_master(sm, seeded["resume_id"], edited)
    with pytest.raises(T.AcceptRefused):
        T.apply_to_master(sm, vid)
