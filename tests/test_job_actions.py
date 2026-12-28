import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta

import pytest
from click.testing import CliRunner

from ravel import accounts, actions, cmdline, procs, store
from ravel.cli import main as cli_main
from ravel.daemon import run_once

PASSWORD = "correct horse battery"
GREET = """\
name: Greet
fields:
  who:
    type: text
    default: world
  times:
    type: number
    whole: true
    default: 1
command: echo hello {who} {times}
gpus: 0
time_limit: 5m
"""


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
    monkeypatch.setattr("ravel.cli.daemon_running", lambda: True)
    (tmp_path / "recipes").mkdir()
    (tmp_path / "recipes" / "greet.yaml").write_text(GREET)
    (tmp_path / "logs").mkdir()
    return tmp_path


@pytest.fixture
def team():
    accounts.create_admin("root", PASSWORD)
    for name, role in (("priya", accounts.POWER_USER), ("maya", accounts.MEMBER)):
        accounts.accept_link(accounts.invite_user(name, role), PASSWORD, PASSWORD)


def _client(username=None):
    from ravel_web.app import create_app

    client = create_app().test_client()
    if username:
        page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        response = client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": token})
        assert response.status_code == 302
    token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text)
    client.csrf = token.group(1) if token else None
    return client


def _post(client, path, body=None):
    return client.post(path, json={} if body is None else body, headers={"X-CSRF-Token": client.csrf})


def _act(client, job_id, action):
    return _post(client, f"/api/jobs/{job_id}/{action}")


def _job(owner="maya", **kwargs):
    return store.add_job(kwargs.pop("command", ["echo", "x"]), gpus=0, owner=owner, **kwargs)


def _finished(status="done", owner="maya"):
    job_id = _job(owner)
    assert store.try_claim_job(job_id, [])
    assert store.set_job_finished(job_id, status, 0 if status == "done" else 1, "", "")
    return job_id


def _actions(job_id):
    return [(e["action"], e["actor"]) for e in store.list_job_events(job_id)]


def _backdate(job_id, column, **delta):
    then = (datetime.now() - timedelta(**delta)).isoformat(timespec="seconds")
    with sqlite3.connect(os.environ["RAVEL_DB_PATH"]) as conn:
        conn.execute(f"UPDATE jobs SET {column} = ? WHERE id = ?", (then, job_id))


def _visible_ids():
    return {j["id"] for j in store.list_jobs()}


# --- Cancel and undo -----------------------------------------------------------------

def test_cancel_a_waiting_job_and_undo_it(team):
    job_id = _job()
    client = _client("maya")

    response = _act(client, job_id, "cancel")
    assert response.status_code == 200
    data = response.get_json()
    assert data["message"] == f"Canceled job {job_id}. You can undo this for 10 seconds."
    assert data["job"]["status"] == "canceled"
    assert data["undo_until"] == data["job"]["undo_until"]
    assert datetime.fromisoformat(data["undo_until"]) > datetime.now()

    response = _act(client, job_id, "undo-cancel")
    assert response.status_code == 200
    assert response.get_json()["message"] == f"Job {job_id} is back in the queue."
    job = store.get_job(job_id)
    assert job["status"] == "queued" and job["canceled_at"] is None and job["finished_at"] is None
    assert _actions(job_id) == [("submitted", "maya"), ("canceled", "maya"), ("cancel_undone", "maya")]


def test_undo_runs_out_after_ten_seconds(team):
    job_id = _job()
    actions.cancel(job_id, "maya")
    _backdate(job_id, "canceled_at", seconds=11)

    response = _act(_client("maya"), job_id, "undo-cancel")
    assert response.status_code == 409
    assert response.get_json()["error"] == (
        "It's been more than 10 seconds, so this cancel can't be undone. Rerun the job instead."
    )
    assert store.get_job(job_id)["status"] == "canceled"
    assert actions.undo_until(store.get_job(job_id)) is None


def test_blocked_jobs_can_be_canceled_too():
    job_id = _job()
    with sqlite3.connect(os.environ["RAVEL_DB_PATH"]) as conn:
        conn.execute("UPDATE jobs SET status = 'blocked' WHERE id = ?", (job_id,))
    actions.cancel(job_id, "maya")
    assert store.get_job(job_id)["status"] == "canceled"


@pytest.mark.parametrize(
    "setup, message",
    [
        ("running", "Job {id} has already started. Stop it instead."),
        ("done", "There's nothing to cancel in job {id}: it has already finished."),
        ("canceled", "Job {id} is already canceled."),
    ],
)
def test_cancel_refusals(setup, message):
    if setup == "running":
        job_id = _job()
        store.try_claim_job(job_id, [])
    elif setup == "done":
        job_id = _finished()
    else:
        job_id = _job()
        actions.cancel(job_id, "maya")
    with pytest.raises(actions.ActionRefused) as refused:
        actions.cancel(job_id, "maya")
    assert refused.value.message == message.format(id=job_id)
    assert refused.value.status == 409


def test_undo_of_a_job_that_isnt_canceled():
    job_id = _job()
    with pytest.raises(actions.ActionRefused, match="isn't canceled, so there's nothing to undo"):
        actions.undo_cancel(job_id, "maya")


def test_the_daemon_never_starts_a_canceled_job(monkeypatch):
    job_id = _job()
    actions.cancel(job_id, "maya")
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: started.append(a))
    run_once(inline=True)
    assert started == []
    assert not store.try_claim_job(job_id, [])


def test_dependents_wait_out_the_undo_window_then_block():
    first = _job()
    second = _job(depends_on=[first])
    actions.cancel(first, "maya")

    store.mark_blocked_jobs_due_to_failed_deps()
    assert store.get_job(second)["status"] == "queued"  # the cancel may still be undone
    assert second not in {j["id"] for j in store.list_ready_jobs()}

    _backdate(first, "canceled_at", seconds=11)
    store.mark_blocked_jobs_due_to_failed_deps()
    assert store.get_job(second)["status"] == "blocked"


def test_an_undone_cancel_leaves_dependents_waiting_normally():
    first = _job()
    second = _job(depends_on=[first])
    actions.cancel(first, "maya")
    actions.undo_cancel(first, "maya")
    store.mark_blocked_jobs_due_to_failed_deps()
    assert store.get_job(second)["status"] == "queued"
    assert [j["id"] for j in store.list_ready_jobs()] == [first]


def test_dependents_of_a_stopped_job_are_blocked():
    first = _job()
    second = _job(depends_on=[first])
    store.try_claim_job(first, [])
    actions.stop(first, "maya")
    store.mark_blocked_jobs_due_to_failed_deps()
    assert store.get_job(second)["status"] == "blocked"


# --- Stop ----------------------------------------------------------------------------

def test_web_stop_records_the_actor(team):
    job_id = _job()
    store.try_claim_job(job_id, [])  # running, process not started yet

    response = _act(_client("maya"), job_id, "stop")

    assert response.status_code == 200
    assert response.get_json()["message"] == f"Stopped {job_id} before its process started."
    assert store.get_job(job_id)["status"] == "stopped"
    assert _actions(job_id)[-1] == ("stopped", "maya")


def test_web_stop_ends_a_real_process_without_waiting(team, _state):
    job_id = _job(command=["sleep", "30"])
    store.try_claim_job(job_id, [])
    with open(store.job_log_path(job_id), "w") as log:
        proc = procs.spawn_job(["sleep", "30"], store.job_exit_path(job_id), log, cwd=None, env=dict(os.environ))
    store.set_job_pid(job_id, proc.pid, procs.process_create_time(proc.pid))

    started = time.time()
    response = _act(_client("maya"), job_id, "stop")

    assert response.status_code == 200
    assert response.get_json()["message"] == f"Stopped {job_id}."
    assert time.time() - started < 5
    proc.wait(timeout=15)
    assert store.get_job(job_id)["status"] == "stopped"


def test_stopping_a_waiting_job_suggests_cancel(team):
    job_id = _job()
    response = _act(_client("maya"), job_id, "stop")
    assert response.status_code == 409
    assert response.get_json()["error"] == f"Job {job_id} isn't running: it's still waiting to start. Cancel it instead."


# --- Remove and restore ----------------------------------------------------------------

def test_remove_hides_a_finished_job_everywhere(team):
    job_id = _finished("failed")
    response = _act(_client("maya"), job_id, "remove")

    assert response.status_code == 200
    assert response.get_json()["message"] == (
        f"Removed job {job_id} from the lists. An admin can restore it within 30 days."
    )
    assert job_id not in _visible_ids()
    assert job_id not in {j["id"] for j in store.list_recent_jobs(10)}
    assert store.count_jobs_by_status().get("failed", 0) == 0
    assert job_id not in {j["id"] for j in _client("maya").get("/api/jobs").get_json()["jobs"]}
    job = store.get_job(job_id)  # still there, for restoring
    assert job["removed_by"] == "maya"
    assert _actions(job_id)[-1] == ("removed", "maya")


@pytest.mark.parametrize("status", ["done", "failed", "stopped", "canceled"])
def test_every_finished_status_can_be_removed(status):
    if status == "canceled":
        job_id = _job()
        actions.cancel(job_id, "maya")
    else:
        job_id = _finished(status)
    actions.remove(job_id, "maya")
    assert job_id not in _visible_ids()


def test_remove_refusals():
    queued = _job()
    running = _job()
    store.try_claim_job(running, [])
    done = _finished()
    actions.remove(done, "maya")

    with pytest.raises(actions.ActionRefused, match="hasn't run yet. Cancel it first, then remove it"):
        actions.remove(queued, "maya")
    with pytest.raises(actions.ActionRefused, match="is still running. Stop it first, then remove it"):
        actions.remove(running, "maya")
    with pytest.raises(actions.ActionRefused, match="is already removed"):
        actions.remove(done, "maya")


def test_removed_jobs_cant_be_acted_on_until_restored():
    job_id = _job()
    actions.cancel(job_id, "maya")
    actions.remove(job_id, "maya")
    with pytest.raises(actions.ActionRefused, match="was removed. An admin can restore it first"):
        actions.undo_cancel(job_id, "maya")


def test_only_admins_list_removed_jobs(team):
    job_id = _finished()
    actions.remove(job_id, "maya")

    response = _client("root").get("/api/jobs?removed=1")
    assert [j["id"] for j in response.get_json()["jobs"]] == [job_id]
    assert response.get_json()["jobs"][0]["removed_by"] == "maya"

    response = _client("maya").get("/api/jobs?removed=1")
    assert response.status_code == 403
    assert response.get_json()["error"] == "Only admins can see removed jobs."


def test_admin_restores_a_removed_job(team):
    job_id = _finished()
    actions.remove(job_id, "maya")

    response = _act(_client("root"), job_id, "restore")

    assert response.status_code == 200
    assert response.get_json()["message"] == f"Restored job {job_id}."
    assert job_id in _visible_ids()
    assert store.get_job(job_id)["removed_at"] is None
    assert _actions(job_id)[-2:] == [("removed", "maya"), ("restored", "root")]


def test_restore_refusals():
    job_id = _finished()
    with pytest.raises(actions.ActionRefused, match="isn't removed, so there's nothing to restore"):
        actions.restore(job_id, "root")
    actions.remove(job_id, "maya")
    _backdate(job_id, "removed_at", days=31)
    with pytest.raises(actions.ActionRefused, match="removed more than 30 days ago"):
        actions.restore(job_id, "root")


def test_removed_jobs_are_deleted_after_thirty_days(_state):
    old, recent = _finished(), _finished()
    for job_id in (old, recent):
        actions.remove(job_id, "maya")
        (_state / "logs" / f"{job_id}.log").write_text("output\n")
    _backdate(old, "removed_at", days=30, seconds=1)

    assert store.purge_removed_jobs() == 1

    assert store.get_job(old) is None
    assert store.list_job_events(old) == []
    assert not (_state / "logs" / f"{old}.log").exists()
    assert store.get_job(recent) is not None
    assert (_state / "logs" / f"{recent}.log").exists()


def test_restoring_an_expired_job_over_the_web_says_its_gone(team):
    job_id = _finished()
    actions.remove(job_id, "maya")
    _backdate(job_id, "removed_at", days=31)
    response = _act(_client("root"), job_id, "restore")
    assert response.status_code == 404  # deleted for good before the restore was tried


# --- Rerun ---------------------------------------------------------------------------

def _recipe_job(client):
    response = _post(client, "/api/jobs", {"recipe": "greet", "fields": {"who": "maya", "times": "3"}})
    assert response.status_code == 201, response.get_json()
    return response.get_json()["job"]["id"]


def test_rerun_returns_the_recipe_form_and_queues_nothing(team):
    client = _client("maya")
    job_id = _recipe_job(client)
    before = len(store.list_jobs())

    response = _act(client, job_id, "rerun")

    assert response.status_code == 200
    data = response.get_json()
    assert data["kind"] == "recipe"
    assert data["form"] == {
        "recipe": "greet", "fields": {"who": "maya", "times": 3},
        "gpus": 0, "time_limit": "5m", "retries": 0, "priority": 0, "rerun_of": job_id,
    }
    assert data["errors"] == []
    assert "start_problem" not in data
    assert data["message"] == f"Here's job {job_id} again. Change anything you like, then run it."
    assert len(store.list_jobs()) == before


def test_sending_the_rerun_form_links_both_jobs(team):
    client = _client("maya")
    job_id = _recipe_job(client)
    form = _act(client, job_id, "rerun").get_json()["form"]
    form["fields"]["times"] = 5  # changed before running

    response = _post(client, "/api/jobs", form)

    assert response.status_code == 201, response.get_json()
    new = response.get_json()["job"]
    assert new["recipe_values"] == {"who": "maya", "times": 5}
    assert store.list_job_events(new["id"])[0]["detail"] == {"rerun_of": job_id}
    assert _actions(job_id)[-1] == ("rerun", "maya")
    assert store.list_job_events(job_id)[-1]["detail"] == {"new_job": new["id"]}


def test_rerun_form_marks_what_the_recipe_no_longer_accepts(team, _state):
    client = _client("maya")
    job_id = _recipe_job(client)
    (_state / "recipes" / "greet.yaml").write_text(GREET.replace("  times:\n    type: number\n    whole: true\n    default: 1\n", "").replace(" {times}", ""))

    data = _act(client, job_id, "rerun").get_json()

    assert [e["field"] for e in data["errors"]] == ["times"]
    assert data["message"] == f"Here's job {job_id} again. Fix what's marked, then run it."


def test_rerun_form_for_a_typed_command(team, _state):
    job_id = store.add_job(
        ["python3", "train.py", "--name", "my run"], gpus=2, timeout=5400, cwd=str(_state), owner="priya"
    )
    client = _client("priya")

    data = _act(client, job_id, "rerun").get_json()

    assert data["kind"] == "command"
    assert data["form"] == {
        "command": cmdline.join(["python3", "train.py", "--name", "my run"]),
        "gpus": 2,
        "time_limit": "1h 30m",
        "retries": 0,
        "priority": 0,
        "working_dir": str(_state),
        "rerun_of": job_id,
    }
    assert data["errors"] == []
    response = _post(client, "/api/jobs", data["form"])
    assert response.status_code == 201, response.get_json()
    new = store.get_job(response.get_json()["job"]["id"])
    assert new["command"][-2:] == ["--name", "my run"]
    assert new["timeout"] == 5400 and new["gpus"] == 2


def test_rerun_says_when_the_actor_cant_send_the_form(team):
    job_id = store.add_job(["echo", "hi"], gpus=0, owner="maya")  # a member's typed command
    data = _act(_client("maya"), job_id, "rerun").get_json()
    assert data["start_problem"].startswith("Only power users and admins can type their own commands")


def test_rerun_of_must_be_a_job_the_actor_may_rerun(team):
    client = _client("maya")
    others = _recipe_job(_client("priya"))
    before = len(store.list_jobs())

    response = _post(client, "/api/jobs", {"recipe": "greet", "rerun_of": others})
    assert response.status_code == 403
    assert response.get_json()["error"] == "Only priya or an admin can rerun this job."

    response = _post(client, "/api/jobs", {"recipe": "greet", "rerun_of": "nope1234"})
    assert response.status_code == 400
    assert response.get_json()["errors"] == [
        {"field": "rerun_of", "message": "There's no job nope1234 to rerun. It may have been cleared."}
    ]
    assert len(store.list_jobs()) == before


# --- The command line ---------------------------------------------------------------------

def test_ravel_retry_accepts_canceled_jobs():
    job_id = _job()
    actions.cancel(job_id, "maya")
    result = CliRunner().invoke(cli_main, ["retry", job_id, "--no-wait"])
    assert result.exit_code == 0, result.output
    assert any(j["retried_from"] == job_id for j in store.list_jobs())


def test_ravel_tail_of_a_canceled_job():
    job_id = _job()
    actions.cancel(job_id, "maya")
    result = CliRunner().invoke(cli_main, ["tail", job_id])
    assert "was canceled before it started" in " ".join(result.output.split())


def test_web_summary_counts_canceled_and_ignores_removed(team):
    canceled = _job()
    actions.cancel(canceled, "maya")
    removed = _finished()
    actions.remove(removed, "maya")
    counts = _client("root").get("/api/summary").get_json()["counts"]
    assert counts["canceled"] == 1
    assert counts["done"] == 0
