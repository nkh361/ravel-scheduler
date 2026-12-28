"""The job lists (C3, #37): whose jobs, plain-language filters, search and order."""
import os
import re
import sqlite3
from datetime import datetime

import pytest

from ravel import accounts, actions, explain, joblist, store
from ravel_web.app import create_app

PASSWORD = "correct horse battery"
NOW = datetime(2026, 12, 28, 15, 0)


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
    (tmp_path / "recipes").mkdir()
    (tmp_path / "recipes" / "train.yaml").write_text("name: Fine-tune a Model\ncommand: python3 tune.py\n")
    return tmp_path


@pytest.fixture
def team():
    accounts.create_admin("root", PASSWORD)
    for name in ("maya", "sam"):
        accounts.accept_link(accounts.invite_user(name, accounts.MEMBER), PASSWORD, PASSWORD)


def _client(username=None):
    client = create_app().test_client()
    if username:
        token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
        client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": token})
    return client


def _job(status="queued", owner="maya", command=("echo", "x"), returncode=0, stderr="", **kwargs):
    times = {k: kwargs.pop(k) for k in ("started_at", "finished_at", "created_at") if k in kwargs}
    job_id = store.add_job(list(command), gpus=0, owner=owner, **kwargs)
    if status == "canceled":
        actions.cancel(job_id, owner)
    elif status == "blocked":
        times["status"] = "blocked"
    elif status != "queued":
        assert store.try_claim_job(job_id, [])
        if status != "running":
            assert store.set_job_finished(job_id, status, returncode, "", stderr)
    if times:
        with sqlite3.connect(os.environ["RAVEL_DB_PATH"]) as conn:
            for column, value in times.items():
                conn.execute(f"UPDATE jobs SET {column} = ? WHERE id = ?", (value, job_id))
    return job_id


def _ids(result):
    return [job["id"] for job in result["jobs"]]


def _list(**kwargs):
    return joblist.job_list("maya", now=NOW, **kwargs)


def _only(**kwargs):
    (job,) = _list(**kwargs)["jobs"]
    return job


# --- Whose jobs --------------------------------------------------------------------

def test_mine_and_everyone(team):
    mine, theirs = _job(owner="maya"), _job(owner="sam")
    client = _client("maya")
    assert _ids(client.get("/api/jobs?who=mine").get_json()) == [mine]
    assert set(_ids(client.get("/api/jobs?who=everyone").get_json())) == {mine, theirs}
    assert set(_ids(client.get("/api/jobs").get_json())) == {mine, theirs}


def test_mine_ignores_case():
    job_id = _job(owner="Maya")
    assert _ids(_list(who="mine")) == [job_id]


def test_my_jobs_is_the_default_tab_with_accounts(team):
    page = _client("maya").get("/").text
    assert re.search(r'id="tab-mine"[^>]*aria-selected="true"', page)
    assert '"tabs": true' in page


def test_no_tabs_without_accounts():
    page = _client().get("/").text
    assert 'id="tab-mine"' not in page
    assert '"tabs": false' in page


# --- Filters ------------------------------------------------------------------------

def test_every_status_is_under_exactly_one_filter():
    covered = [status for statuses in joblist.FILTERS.values() for status in statuses]
    assert sorted(covered) == sorted(explain.LABELS)


def test_filters_and_counts():
    ids = {s: _job(s) for s in ("queued", "running", "done", "failed", "blocked", "stopped", "canceled")}
    everything = _list()
    assert everything["total"] == 7
    assert everything["counts"] == {"all": 7, "waiting": 1, "running": 1, "finished": 1, "failed": 2, "stopped": 2}
    assert _ids(_list(show="waiting")) == [ids["queued"]]
    assert _ids(_list(show="finished")) == [ids["done"]]
    assert set(_ids(_list(show="failed"))) == {ids["failed"], ids["blocked"]}
    assert set(_ids(_list(show="stopped"))) == {ids["stopped"], ids["canceled"]}
    assert _list(show="failed")["counts"] == everything["counts"]  # other filters' counts stay


def test_removed_jobs_are_left_out():
    actions.remove(_job("done"), "maya")
    assert _list() == {"jobs": [], "total": 0, "counts": dict.fromkeys(["all", *joblist.FILTERS], 0)}


# --- Search --------------------------------------------------------------------------

def test_search_by_recipe_name_command_or_id():
    recipe = _job(recipe="train", command=("python3", "tune.py", "--out", "runs/a b"))
    typed = _job(command=("python3", "eval.py"))
    assert _ids(_list(search="fine-TUNE")) == [recipe]
    assert _ids(_list(search="model tune.py")) == [recipe]  # every word, in any order
    assert _ids(_list(search="eval")) == [typed]
    assert _ids(_list(search=typed[:6])) == [typed]
    assert set(_ids(_list(search=" python3 "))) == {recipe, typed}
    assert _ids(_list(search="nothing")) == []
    assert _list(search="eval")["counts"]["all"] == 1


def test_search_text_is_not_a_pattern():
    _job(command=("echo", "x"))
    assert _ids(_list(search="%")) == [] == _ids(_list(search=".*"))


# --- Order and paging ----------------------------------------------------------------------

def test_running_then_the_queue_then_latest_ended():
    old = _job("done", finished_at="2026-12-28T10:00:00")
    new = _job("failed", finished_at="2026-12-28T14:00:00")
    low = _job(priority=0)
    high = _job(priority=5)
    waits = _job(depends_on=[low], priority=9)
    running = _job("running")
    assert _ids(_list()) == [running, high, low, waits, new, old]


def test_limit_shows_the_latest_and_the_total(team):
    ids = [_job("done", finished_at=f"2026-12-28T10:0{i}:00") for i in range(5)]
    data = _client("maya").get("/api/jobs?limit=2").get_json()
    assert _ids(data) == [ids[4], ids[3]]
    assert data["total"] == 5


@pytest.mark.parametrize("limit", ["abc", "-1", "0", "999999", ""])
def test_odd_limits_are_harmless(limit):
    _job()
    assert len(_client().get(f"/api/jobs?limit={limit}").get_json()["jobs"]) == 1


def test_unknown_choices_are_refused():
    client = _client()
    assert client.get("/api/jobs?who=nobody").status_code == 400
    response = client.get("/api/jobs?show=queued")
    assert response.status_code == 400
    assert response.get_json()["error"] == "Jobs can be filtered by waiting, running, finished, failed, stopped."


# --- Wording ------------------------------------------------------------------------------

def test_waiting_notes():
    first, second = _job(), _job()
    waits = _job(depends_on=[first])
    third = _job()
    notes = {job["id"]: job["note"] for job in _list()["jobs"]}
    assert notes == {
        first: "next in line", second: "1 job ahead of it", third: "2 jobs ahead of it", waits: "for another job to finish",
    }


@pytest.mark.parametrize(
    "job, label, note",
    [
        ({"status": "running", "started_at": "2026-12-28T12:46:00"}, "Running", "for 2h 14m"),
        ({"status": "done", "started_at": "2026-12-28T12:00:00", "finished_at": "2026-12-28T12:03:00"}, "Finished", "after 3m"),
        ({"status": "failed", "returncode": 1, "started_at": "2026-12-28T12:00:00", "finished_at": "2026-12-28T12:00:09"}, "Failed", "after 9s"),
        ({"status": "failed", "returncode": None, "stderr": "timed out after 60s"}, "Failed", "ran past its time limit"),
        ({"status": "failed", "returncode": 127}, "Failed", "couldn't be started"),
        ({"status": "blocked"}, "Can't run", "a job it depends on didn't finish"),
        ({"status": "canceled"}, "Canceled", "before it started"),
    ],
)
def test_labels_and_notes(job, label, note):
    _job(**job)
    listed = _only()
    assert (listed["label"], listed["note"]) == (label, note)


def test_names_and_added():
    _job(recipe="train", created_at="2026-12-28T09:05:00")
    job = _only()
    assert job["name"] == "Fine-tune a Model" and job["added"] == "09:05"


def test_api_sends_what_the_page_shows(monkeypatch):
    monkeypatch.setattr("ravel_web.app.daemon_running", lambda: False)
    _job()
    data = _client().get("/api/jobs").get_json()
    assert {"id", "name", "command", "recipe", "owner", "label", "tone", "note", "added"} <= set(data["jobs"][0])
    assert data["scheduler"] == "stopped"


def test_listing_does_not_query_per_job(monkeypatch):
    for _ in range(3):
        _job()
    opened = []
    connect = store._connect
    monkeypatch.setattr(store, "_connect", lambda: opened.append(1) or connect())
    _list()
    few = len(opened)
    for _ in range(20):
        _job()
    opened.clear()
    _list()
    assert len(opened) == few


def test_page_never_inserts_html(team):
    _job(command=("echo", "<img src=x onerror=alert(1)>"))
    page = _client("maya").get("/").text
    assert "innerHTML" not in page and "insertAdjacentHTML" not in page
