import os
import re
import sqlite3
import subprocess
from datetime import datetime

import pytest
from click.testing import CliRunner

from ravel import accounts, history, procs, runner, store
from ravel.cli import main as cli_main
from ravel.daemon import _finish_job, recover_running_jobs, run_once

PASSWORD = "correct horse battery"
NOW = datetime(2026, 12, 19, 15, 30)
CLOCK = r"at \d\d:\d\d"


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
    monkeypatch.setattr("ravel.cli.daemon_running", lambda: True)
    monkeypatch.setattr(procs, "kill_tree", lambda pid: None)  # fake PIDs only
    os.makedirs(tmp_path / "logs", exist_ok=True)
    return tmp_path


def _event(action, actor="maya", at="2026-12-19T14:02:00", **detail):
    return {"action": action, "actor": actor, "at": at, "detail": detail}


def _lines(job_id):
    return [e["text"] for e in history.job_history(job_id)]


def _actions(job_id):
    return [(e["action"], e["actor"]) for e in store.list_job_events(job_id)]


def _cli(*args, code=0):
    result = CliRunner().invoke(cli_main, list(args))
    assert result.exit_code == code, result.output
    return " ".join(result.output.split())


# --- Wording ---------------------------------------------------------------------

@pytest.mark.parametrize(
    "event, line",
    [
        (_event(history.SUBMITTED), "Submitted by maya at 14:02"),
        (_event(history.STOPPED), "Stopped by maya at 14:02"),
        (_event(history.CANCELED), "Canceled by maya at 14:02"),
        (_event(history.CANCEL_UNDONE), "Cancel undone by maya at 14:02"),
        (_event(history.RERUN, new_job="b2"), "Rerun by maya at 14:02 as job b2"),
        (_event(history.REMOVED), "Removed by maya at 14:02"),
        (_event(history.RESTORED, actor="root"), "Restored by root at 14:02"),
        (_event(history.SUBMITTED, rerun_of="a1"), "Submitted by maya at 14:02, rerunning job a1"),
        (
            _event(history.SUBMITTED, actor="ravel", retry_of="a1", attempt=1, of=3),
            "Submitted by ravel at 14:02, retrying job a1 (retry 1 of 3)",
        ),
        (
            _event(history.TIMED_OUT, actor="ravel", limit=5400),
            "Timed out by ravel at 14:02, after its time limit of 1h 30m",
        ),
        (
            _event(history.RETRIED, actor="ravel", new_job="c3", attempt=2, of=2),
            "Retried by ravel at 14:02 as job c3 (retry 2 of 2)",
        ),
        (
            _event(history.REQUEUED, actor="ravel"),
            "Put back in the queue by ravel at 14:02: it hadn't started when ravel restarted",
        ),
        (
            _event(history.ADOPTED, actor="ravel"),
            "Picked up again by ravel at 14:02: it kept running while ravel restarted",
        ),
        (
            _event(history.RECOVERED, actor="ravel"),
            "Finish recorded by ravel at 14:02: it ended while ravel wasn't running",
        ),
        (
            _event(history.RECOVERED, actor="ravel", lost=True),
            "Marked failed by ravel at 14:02: it ended while ravel wasn't running, without recording how",
        ),
    ],
)
def test_each_event_reads_as_a_plain_line(event, line):
    assert history.describe(event, NOW) == line


def test_command_line_and_earlier_jobs_actors():
    assert history.describe(_event(history.STOPPED, actor="cli"), NOW) == (
        "Stopped from the command line at 14:02"
    )
    assert history.describe(_event(history.SUBMITTED, actor="earlier jobs"), NOW) == "Submitted at 14:02"


def test_other_days_say_the_date():
    assert history.describe(_event(history.STOPPED, at="2026-12-03T09:05:00"), NOW) == (
        "Stopped by maya on 3 Dec at 09:05"
    )
    assert history.describe(_event(history.STOPPED, at="2025-07-14T23:59:00"), NOW) == (
        "Stopped by maya on 14 Jul 2025 at 23:59"
    )
    assert history.describe(_event(history.STOPPED, at="garbage"), NOW) == (
        "Stopped by maya at an unknown time"
    )


@pytest.mark.parametrize(
    "seconds, text",
    [(0, "0s"), (45, "45s"), (90, "1m 30s"), (1800, "30m"), (3600, "1h"), (5400, "1h 30m"), (3661, "1h 1m 1s")],
)
def test_format_duration(seconds, text):
    assert history.format_duration(seconds) == text


def test_unknown_actions_are_refused():
    job_id = store.add_job(["echo"], owner="maya")
    with pytest.raises(ValueError):
        history.record(job_id, "exploded", "maya")


def test_ravel_is_a_reserved_username():
    with pytest.raises(accounts.AccountError, match="used by ravel itself"):
        accounts.check_username("Ravel")


# --- Storage ----------------------------------------------------------------------

def test_every_new_job_starts_with_its_submission():
    job_id = store.add_job(["echo"], owner="maya")
    events = store.list_job_events(job_id)
    assert len(events) == 1
    assert events[0]["action"] == history.SUBMITTED
    assert events[0]["actor"] == "maya"
    assert events[0]["at"] == store.get_job(job_id)["created_at"]


def test_events_come_back_oldest_first_with_details():
    job_id = store.add_job(["echo"], owner="maya")
    history.record(job_id, history.STOPPED, "maya")
    history.record(job_id, history.RERUN, "root", new_job="zz")
    assert _actions(job_id) == [("submitted", "maya"), ("stopped", "maya"), ("rerun", "root")]
    assert store.list_job_events(job_id)[2]["detail"] == {"new_job": "zz"}


def test_older_databases_get_each_jobs_submission(tmp_path):
    job_id = store.add_job(["echo"], owner="maya")
    earlier = store.add_job(["echo"], owner="earlier jobs")
    with sqlite3.connect(str(tmp_path / "ravel.db")) as conn:
        conn.execute("DELETE FROM job_events")
        conn.execute("UPDATE meta SET value = '9' WHERE key = 'schema_version'")

    assert _lines(job_id) == [history.describe(store.list_job_events(job_id)[0])]
    assert _actions(job_id) == [("submitted", "maya")]
    assert re.fullmatch(f"Submitted ({CLOCK}|on .*)", _lines(earlier)[0])
    assert int(store.get_meta("schema_version")) >= 10
    store.connect().close()  # opening again doesn't add more
    assert len(store.list_job_events(job_id)) == 1


def test_clearing_jobs_clears_their_history():
    done = store.add_job(["echo"], owner="maya")
    queued = store.add_job(["echo"], owner="maya")
    assert store.try_claim_job(done, [])
    assert store.set_job_finished(done, "done", 0, "", "")

    store.clear_jobs(["queued"])
    assert store.list_job_events(queued) == []
    assert store.list_job_events(done) != []

    store.clear_jobs()
    assert store.list_job_events(done) == []


# --- The command line ---------------------------------------------------------------

def test_cli_submissions_are_from_the_command_line():
    _cli("run", "echo hi", "--no-wait")
    job_id = store.list_jobs()[0]["id"]
    assert re.fullmatch(f"Submitted from the command line {CLOCK}", _lines(job_id)[0])


def test_cli_submissions_name_the_matching_account():
    accounts.create_admin("nathan", PASSWORD)
    _cli("run", "echo hi", "--no-wait")
    job_id = store.list_jobs()[0]["id"]
    assert _actions(job_id) == [("submitted", "nathan")]


def test_ravel_stop_records_who_stopped():
    accounts.create_admin("nathan", PASSWORD)
    job_id = store.add_job(["sleep", "9"], owner="maya")
    assert store.try_claim_job(job_id, [])  # running, process not started yet

    _cli("stop", job_id)

    assert _actions(job_id) == [("submitted", "maya"), ("stopped", "nathan")]
    assert re.fullmatch(f"Stopped by nathan {CLOCK}", _lines(job_id)[1])


def test_stopping_a_job_that_isnt_running_records_nothing():
    job_id = store.add_job(["sleep", "9"], owner="maya")
    _cli("stop", job_id)
    assert _actions(job_id) == [("submitted", "maya")]


def test_ravel_retry_is_a_rerun_on_both_jobs():
    job_id = store.add_job(["false"], owner="maya")
    assert store.try_claim_job(job_id, [])
    assert store.set_job_finished(job_id, "failed", 1, "", "")

    _cli("retry", job_id, "--no-wait")

    new_id = next(j["id"] for j in store.list_jobs() if j["retried_from"] == job_id)
    assert re.fullmatch(f"Rerun from the command line {CLOCK} as job {new_id}", _lines(job_id)[1])
    assert re.fullmatch(f"Submitted from the command line {CLOCK}, rerunning job {job_id}", _lines(new_id)[0])


def test_ravel_history_prints_the_lines():
    job_id = store.add_job(["echo"], owner="maya")
    history.record(job_id, history.STOPPED, "root")
    output = _cli("history", job_id)
    assert re.fullmatch(f"Submitted by maya {CLOCK} Stopped by root {CLOCK}", output)


def test_ravel_history_of_an_unknown_job():
    assert _cli("history", "nope", code=1) == "There's no job nope. It may have been cleared."


# --- ravel's own actions ------------------------------------------------------------

class _TimesOut:
    def __init__(self, cmd, **kwargs):
        self.pid = 12345

    def wait(self, timeout=None):
        if timeout is not None:
            raise subprocess.TimeoutExpired("cmd", timeout)
        return -9

    def kill(self):
        pass


def test_timeouts_and_automatic_retries_are_by_ravel(monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", _TimesOut)
    job_id = store.add_job(["sleep", "999"], gpus=0, timeout=90, max_retries=2, owner="maya")

    run_once(inline=True)

    retry = next(j for j in store.list_jobs() if j["retried_from"] == job_id)
    assert _actions(job_id) == [("submitted", "maya"), ("timed_out", "ravel"), ("retried", "ravel")]
    lines = _lines(job_id)
    assert re.fullmatch(f"Timed out by ravel {CLOCK}, after its time limit of 1m 30s", lines[1])
    assert re.fullmatch(f"Retried by ravel {CLOCK} as job {retry['id']} \\(retry 1 of 2\\)", lines[2])
    # The retry still belongs to maya, but ravel submitted it.
    assert retry["owner"] == "maya"
    assert re.fullmatch(
        f"Submitted by ravel {CLOCK}, retrying job {job_id} \\(retry 1 of 2\\)", _lines(retry["id"])[0]
    )


def test_a_plain_failure_without_retries_adds_nothing(monkeypatch):
    job_id = store.add_job(["false"], gpus=0, owner="maya")
    assert store.try_claim_job(job_id, [])
    _finish_job(store.get_job(job_id), 1)
    assert _actions(job_id) == [("submitted", "maya")]


def test_a_job_stopped_first_is_not_also_timed_out():
    job_id = store.add_job(["sleep", "9"], gpus=0, timeout=5, max_retries=1, owner="maya")
    assert store.try_claim_job(job_id, [])
    job = store.get_job(job_id)
    assert store.set_job_finished(job_id, "stopped", None, "", "stopped by user")
    history.record(job_id, history.STOPPED, "maya")

    _finish_job(job, None, stderr="timed out after 5s", event=(history.TIMED_OUT, {"limit": 5}))

    assert _actions(job_id) == [("submitted", "maya"), ("stopped", "maya")]


DEAD_PID = 2**22 + 12345


def _running(pid=None, pid_created=None, **kwargs):
    job_id = store.add_job(["echo"], gpus=0, owner="maya", **kwargs)
    assert store.try_claim_job(job_id, [])
    if pid is not None:
        assert store.set_job_pid(job_id, pid, pid_created)
    return job_id


def test_recovery_requeue_is_by_ravel():
    job_id = _running()
    recover_running_jobs(watch=False)
    assert _actions(job_id)[-1] == ("requeued", "ravel")


def test_recovery_adoption_is_by_ravel():
    job_id = _running(pid=os.getpid(), pid_created=procs.process_create_time(os.getpid()))
    assert recover_running_jobs(watch=False)["adopted"] == [job_id]
    assert _actions(job_id)[-1] == ("adopted", "ravel")


def test_recovery_records_a_finish_it_found():
    job_id = _running(pid=DEAD_PID)
    runner.write_exit_code(store.job_exit_path(job_id), 0)
    recover_running_jobs(watch=False)
    assert store.list_job_events(job_id)[-1]["detail"] == {}
    assert re.fullmatch(f"Finish recorded by ravel {CLOCK}: .*", _lines(job_id)[-1])


def test_recovery_marks_lost_jobs_and_retries_them():
    job_id = _running(pid=DEAD_PID, max_retries=1)
    recover_running_jobs(watch=False)
    assert [a for a, _ in _actions(job_id)] == ["submitted", "recovered", "retried"]
    assert store.list_job_events(job_id)[1]["detail"] == {"lost": True}


# --- The web API ----------------------------------------------------------------------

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


def test_history_endpoint_gives_each_line():
    job_id = store.add_job(["echo"], owner="maya")
    history.record(job_id, history.STOPPED, "maya")

    response = _client().get(f"/api/jobs/{job_id}/history")

    assert response.status_code == 200
    data = response.get_json()
    assert data["job_id"] == job_id
    assert [e["action"] for e in data["history"]] == ["submitted", "stopped"]
    assert re.fullmatch(f"Stopped by maya {CLOCK}", data["history"][1]["text"])
    assert set(data["history"][0]) == {"action", "actor", "at", "detail", "text"}


def test_history_endpoint_for_an_unknown_job():
    response = _client().get("/api/jobs/nope/history")
    assert response.status_code == 404
    assert response.get_json()["error"] == "There's no job nope. It may have been cleared."


def test_anyone_signed_in_can_read_any_jobs_history():
    accounts.create_admin("root", PASSWORD)
    accounts.accept_link(accounts.invite_user("maya", accounts.MEMBER), PASSWORD, PASSWORD)
    job_id = store.add_job(["echo"], owner="root")

    assert _client().get(f"/api/jobs/{job_id}/history").status_code == 401
    assert _client("maya").get(f"/api/jobs/{job_id}/history").status_code == 200


def test_web_submissions_are_by_the_signed_in_actor():
    accounts.create_admin("root", PASSWORD)
    client = _client("root")
    response = client.post(
        "/api/jobs", json={"command": "echo hi", "gpus": 0}, headers={"X-CSRF-Token": client.csrf}
    )
    assert response.status_code == 201, response.get_json()
    job_id = response.get_json()["job"]["id"]
    assert _actions(job_id) == [("submitted", "root")]
