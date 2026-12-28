"""Forgiving actions (C4, #38): undo for its full 10 seconds, what each row
offers, and the removed jobs an admin can restore. (The toast and the "stop
this job?" question are in templates/_job_actions.html.)"""
import os
import re
import sqlite3
from datetime import datetime, timedelta

import pytest

from ravel import accounts, actions, joblist, store
from ravel_web.app import create_app

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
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


def _job(status="queued", owner="maya", command=("echo", "x")):
    job_id = store.add_job(list(command), gpus=0, owner=owner)
    if status != "queued":
        assert store.try_claim_job(job_id, [])
        if status != "running":
            assert store.set_job_finished(job_id, status, 0, "", "")
    return job_id


def _set(job_id, **columns):
    with sqlite3.connect(os.environ["RAVEL_DB_PATH"]) as conn:
        for column, value in columns.items():
            conn.execute(f"UPDATE jobs SET {column} = ? WHERE id = ?", (value, job_id))


def _ago(**kwargs):
    return (datetime.now() - timedelta(**kwargs)).isoformat(timespec="milliseconds")


def _row(username, job_id, query=""):
    jobs = _client(username).get(f"/api/jobs?{query}").get_json()["jobs"]
    return next(job for job in jobs if job["id"] == job_id)


# --- Undo a cancel ------------------------------------------------------------------

@pytest.mark.parametrize("seconds, undone", [(9.9, True), (10.4, True), (11, False)])
def test_undo_works_for_all_of_its_ten_seconds(seconds, undone):
    job_id = _job()
    actions.cancel(job_id, "maya")
    _set(job_id, canceled_at=_ago(seconds=seconds))
    assert store.undo_cancel(job_id) is undone


def test_cancel_time_is_not_rounded():
    job_id = _job()
    before = datetime.now()
    actions.cancel(job_id, "maya")
    until = datetime.fromisoformat(actions.undo_until(store.get_job(job_id)))
    assert until >= before + timedelta(seconds=store.UNDO_CANCEL_SECONDS - 0.01)


def test_jobs_that_depend_on_it_wait_out_the_undo():
    first = _job()
    second = store.add_job(["echo"], gpus=0, depends_on=[first])
    actions.cancel(first, "maya")
    _set(first, canceled_at=_ago(seconds=10.4))
    store.mark_blocked_jobs_due_to_failed_deps()
    assert store.get_job(second)["status"] == "queued"
    _set(first, canceled_at=_ago(seconds=11))
    store.mark_blocked_jobs_due_to_failed_deps()
    assert store.get_job(second)["status"] == "blocked"


# --- What a row offers -----------------------------------------------------------------

@pytest.mark.parametrize("status, action", [("running", "stop"), ("queued", "cancel"), ("done", "remove"), ("failed", "remove")])
def test_a_row_offers_one_action_to_those_who_may(team, status, action):
    job_id = _job(status)
    assert _row("maya", job_id)["action"] == action
    assert _row("root", job_id)["action"] == action
    assert _row("sam", job_id)["action"] is None


def test_a_canceled_row_cannot_be_removed_by_a_second_click(team):
    job_id = _job()
    actions.cancel(job_id, "maya")
    assert _row("maya", job_id)["action"] is None  # still undoable
    _set(job_id, canceled_at=_ago(seconds=12))
    assert _row("maya", job_id)["action"] == "remove"


def test_running_jobs_say_for_how_long(team):
    job_id = _job("running")
    _set(job_id, started_at=(datetime.now() - timedelta(hours=2, minutes=14, seconds=1)).isoformat(timespec="seconds"))
    assert _row("maya", job_id)["running_for"].startswith("2h 14m")
    assert _client("maya").get(f"/api/jobs/{job_id}").get_json()["job"]["running_for"].startswith("2h 14m")
    assert _row("maya", _job())["running_for"] is None


# --- Removed jobs -----------------------------------------------------------------------

def test_admin_finds_and_restores_a_removed_job(team):
    job_id = _job("done", command=("python3", "tune.py"))
    other = _job("done")
    actions.remove(job_id, "maya")
    client = _client("root")

    everything = client.get("/api/jobs").get_json()
    assert [j["id"] for j in everything["jobs"]] == [other]
    assert everything["counts"]["removed"] == 1 and everything["counts"]["all"] == 1

    data = client.get("/api/jobs?show=removed&q=tune").get_json()
    (job,) = data["jobs"]
    assert data["total"] == 1
    assert (job["id"], job["name"], job["label"], job["action"]) == (job_id, "python3 tune.py", "Removed", "restore")
    assert re.fullmatch(r"by maya at \d\d:\d\d, kept until \d+ \w{3}", job["note"])
    assert client.get("/api/jobs?show=removed&q=nothing").get_json()["total"] == 0

    token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
    assert client.post(f"/api/jobs/{job_id}/restore", headers={"X-CSRF-Token": token}).status_code == 200
    assert job_id in [j["id"] for j in client.get("/api/jobs").get_json()["jobs"]]


def _restore(username, job_id):
    client = _client(username)
    token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
    return client.post(f"/api/jobs/{job_id}/restore", headers={"X-CSRF-Token": token})


@pytest.mark.parametrize("seconds, status", [(0, 200), (9.0, 200), (11, 403)])
def test_member_can_undo_their_own_remove_for_10_seconds(team, seconds, status):
    job_id = _job("done")
    actions.remove(job_id, "maya")
    client = _client("maya")
    token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
    _set(job_id, removed_at=_ago(seconds=seconds))
    response = client.post(f"/api/jobs/{job_id}/restore", headers={"X-CSRF-Token": token})
    assert response.status_code == status
    assert (store.get_job(job_id)["removed_at"] is None) == (status == 200)
    if status == 403:
        assert response.get_json()["error"] == "Only an admin can restore jobs."


def test_only_the_owner_who_removed_it_can_undo(team):
    by_owner = _job("done")
    actions.remove(by_owner, "maya")
    assert _restore("sam", by_owner).status_code == 403  # not theirs
    by_admin = _job("done")
    actions.remove(by_admin, "root")
    assert _restore("maya", by_admin).status_code == 403  # theirs, but an admin removed it
    assert _restore("root", by_admin).status_code == 200


def test_members_cannot_list_or_count_removed_jobs(team):
    actions.remove(_job("done"), "maya")
    client = _client("maya")
    assert client.get("/api/jobs?show=removed").status_code == 403
    assert "removed" not in client.get("/api/jobs").get_json()["counts"]
    assert '"removed", "Removed"' not in _script_for_filters(client.get("/").text)


def _script_for_filters(page):
    """The line that adds the Removed filter, if the page would run it."""
    line = re.search(r"if \((true|false)\) FILTERS\.push\(.*", page)
    return line.group(0) if line.group(1) == "true" else ""


def test_admin_page_has_the_removed_filter(team):
    assert '"removed", "Removed"' in _script_for_filters(_client("root").get("/").text)


def test_removed_jobs_go_after_30_days(team):
    job_id = _job("done")
    actions.remove(job_id, "maya")
    _set(job_id, removed_at=_ago(days=31))
    assert _client("root").get("/api/jobs?show=removed").get_json()["jobs"] == []


def test_latest_removed_first():
    old, new = _job("done"), _job("done")
    for job_id, hours in ((old, 5), (new, 1)):
        actions.remove(job_id, "maya")
        _set(job_id, removed_at=_ago(hours=hours))
    found = joblist.job_list("maya", show=joblist.REMOVED, include_removed=True)
    assert [j["id"] for j in found["jobs"]] == [new, old]


def test_both_pages_share_the_toast_and_question(team):
    client = _client("maya")
    for path in ("/", f"/jobs/{_job('running')}"):
        page = client.get(path).text
        assert 'id="stop-dialog"' in page and 'id="toasts"' in page
        assert "const UNDO_MS = 10000;" in page and "const CAN_RESTORE = false;" in page
        assert "innerHTML" not in page.replace("never innerHTML", "")
