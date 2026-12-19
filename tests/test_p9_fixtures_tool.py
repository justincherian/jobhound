"""P9: record-fixtures / fixture-diff (offline, mocked responses)."""

from __future__ import annotations

import json

import httpx

from app.fixtures_tool import diff, key_paths, record
from tests.conftest import fixture_json


async def test_record_caps_requests_and_saves_inside_data_dir(migrated, sm, clock, mock):
    mock.get(url__startswith="https://boards-api.greenhouse.io/v1/boards/acme/").mock(
        return_value=httpx.Response(200, json=fixture_json("greenhouse/acme_jobs.json")))
    res = await record(migrated, sm, "greenhouse", {"slug": "acme"}, clock=clock)
    # robots.txt goes through the fetcher internally (budgeted, not recorded): one recorded request
    assert res["status"] == "ok" and res["requests"] == 1 and res["statuses"] == [200]
    files = list((migrated.data_dir / "recorded" / "greenhouse").glob("*.json"))
    assert files  # saved in the data dir (inside the CT), not printed
    assert "Acme" not in json.dumps(res)  # summary carries no content


async def test_record_cap(migrated, sm, clock, mock):
    base = "https://voltaro.wd1.myworkdayjobs.com/wday/cxs/voltaro/External"
    mock.post(f"{base}/jobs").mock(return_value=httpx.Response(200, json=fixture_json("workday/list_p1.json")))
    mock.get(url__startswith=f"{base}/job/").mock(return_value=httpx.Response(200, json=fixture_json("workday/detail_R1001.json")))
    res = await record(migrated, sm, "workday", {"host": "voltaro.wd1.myworkdayjobs.com", "site": "External"},
                       cap=2, clock=clock)
    assert res["status"] == "cap_reached" and res["requests"] == 2


async def test_fixture_diff_reports_paths_only(migrated, sm, clock, mock):
    changed = fixture_json("greenhouse/acme_jobs.json")
    for j in changed["jobs"]:
        j.pop("absolute_url", None)
        j["new_field"] = "secret posting text"
    mock.get(url__startswith="https://boards-api.greenhouse.io/v1/boards/acme/").mock(
        return_value=httpx.Response(200, json=changed))
    await record(migrated, sm, "greenhouse", {"slug": "acme"}, clock=clock)
    d = diff(migrated, "greenhouse")
    assert d["differs"] is True
    assert d["compared"]["list"]["missing"] == ["jobs[].absolute_url"]
    assert d["compared"]["list"]["extra"] == ["jobs[].new_field"]
    assert "secret" not in json.dumps(d)


async def test_fixture_diff_html_shape(migrated, sm, clock, mock):
    from tests.conftest import FIXTURES

    mock.get(url__startswith="https://www.indeed.com/jobs").mock(
        return_value=httpx.Response(200, html=(FIXTURES / "indeed/search_last.html").read_text()))
    mock.get(url__startswith="https://www.indeed.com/viewjob").mock(
        return_value=httpx.Response(200, html=(FIXTURES / "indeed/viewjob.html").read_text()))
    await record(migrated, sm, "indeed", {"queries": ["x"], "pages": 1}, cap=4, clock=clock)
    d = diff(migrated, "indeed")
    assert d["compared"]["list"]["missing"] == [] and d["differs"] is False


def test_key_paths():
    assert key_paths({"a": [{"b": 1}, {"c": 2}], "d": {"e": None}}) == {"a", "a[].b", "a[].c", "d", "d.e"}


def test_diff_nothing_recorded(migrated):
    assert diff(migrated, "lever")["status"] == "nothing_recorded"
