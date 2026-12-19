"""Live task cards, activity pill, retry, and the cover-letter rewrite fallback (2026-12-20)."""

from __future__ import annotations

import json

from sqlalchemy import select

from app.db import session_scope
from app.models import CoverLetter
from app.web.tasks import TaskRegistry
from tests.conftest import wait_task
from tests.test_p7_tailor_letters import client, fake_gw, letter_json, script, seeded  # noqa: F401


def test_registry_lifecycle():
    reg = TaskRegistry()
    t = reg.start("search", "Finding jobs")
    reg.stage(t.id, "scraping", done=2, total=8)
    assert t.running and t.percent == 25 and "Searching" in t.stage_label
    reg.stage(t.id, "waking_gpu")
    reg.stage(t.id, "scoring")
    assert "waking up first" in t.stage_label
    reg.finish(t.id, ok=True, result_url="/jobs", result_label="See jobs")
    assert not t.running and t.ok and reg.running_count() == 0


def test_card_states_and_badge(client):  # noqa: F811
    reg = client.app.state.runtime.registry
    t = reg.start("cover_letter", "Cover letter · Perception Engineer")
    reg.stage(t.id, "writing")
    running = client.get(f"/tasks/{t.id}/card").text
    assert "spinner" in running and "Writing" in running and 'hx-trigger="every 1500ms"' in running
    assert "1 running" in client.get("/tasks/badge").text
    reg.finish(t.id, ok=True, result_url="/letters/1", result_label="Open the letter")
    done = client.get(f"/tasks/{t.id}/card").text
    assert "Open the letter" in done and "hx-trigger" not in done and "pop" in done
    assert "Idle" in client.get("/tasks/badge").text
    t2 = reg.start("tailor", "Tailoring")
    reg.finish(t2.id, ok=False, stage="waiting", message="LLM unavailable (gaming / quiet hours), queued")
    assert "Waiting" in client.get(f"/tasks/{t2.id}/card").text
    assert "isn't tracked anymore" in client.get("/tasks/nope/card").text
    page = client.get("/tasks").text
    assert "Activity" in page and "Cover letter · Perception Engineer" in page


def test_page_shows_card_for_task_param(client, seeded):  # noqa: F811
    t = client.app.state.runtime.registry.start("score", "Scoring")
    page = client.get(f"/jobs/{seeded['job_id']}?task={t.id}").text
    assert f"/tasks/{t.id}/card" in page and "Starting" in page


def test_refresh_header_when_done(client):  # noqa: F811
    reg = client.app.state.runtime.registry
    t = reg.start("parse_resume", "Reading resume", refresh=True)
    reg.finish(t.id, ok=True)
    r = client.get(f"/tasks/{t.id}/card", headers={"HX-Request": "true"})
    assert r.headers.get("HX-Refresh") == "true"


def test_retry_starts_the_same_work_again(client, seeded, script, fake_gw):  # noqa: F811
    script.queue["cover_letter"] = [letter_json()]
    fake_gw.mode = "game"
    r = client.post(f"/jobs/{seeded['job_id']}/cover-letter", data={"resume_id": seeded["resume_id"]},
                    follow_redirects=False)
    first = wait_task(client, r.headers["location"])
    assert first["stage"] == "waiting" and fake_gw.chat_calls == 0
    fake_gw.mode = "ai"
    r2 = client.post(f"/tasks/{first['id']}/retry", headers={"referer": f"http://testserver/jobs/{seeded['job_id']}"},
                     follow_redirects=False)
    second = wait_task(client, r2.headers["location"])
    assert second["id"] != first["id"], second
    assert second["ok"] is True and second["result_url"].startswith("/letters/"), second["message"]


def test_rewrite_that_fails_to_parse_keeps_the_first_draft(client, seeded, script, fake_gw):  # noqa: F811
    # first draft has an issue (banned phrase) -> rewrite comes back as broken JSON -> keep the first draft
    script.queue["cover_letter"] = [letter_json(extra="I am passionate about robots."), "{not json"]
    r = client.post(f"/jobs/{seeded['job_id']}/cover-letter", data={"resume_id": seeded["resume_id"]},
                    follow_redirects=False)
    t = wait_task(client, r.headers["location"])
    assert t["ok"] is True and t["result_url"].startswith("/letters/")
    with session_scope(client.app.state.runtime.sm) as s:
        cl = s.scalars(select(CoverLetter)).one()
        kinds = {i["kind"] for i in cl.meta["issues"]}
        assert {"banned_phrase", "rewrite_failed"} <= kinds and cl.meta["blocked"] is True
    assert fake_gw.chat_calls == 2


def test_search_task_counts_sources(client, sm, seeded):  # noqa: F811
    from app.models import SearchProfile

    with session_scope(sm) as s:
        p = SearchProfile(name="P", keywords={"titles": ["perception engineer"]}, filters={})
        s.add(p)
        s.flush()
        pid = p.id
    r = client.post(f"/profiles/{pid}/run", follow_redirects=False)
    t = wait_task(client, r.headers["location"])
    assert t["ok"] and t["kind"] == "search" and t["total"] == t["done"]
    assert json.dumps(t)  # serializable
