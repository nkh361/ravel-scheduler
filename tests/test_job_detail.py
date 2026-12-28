import json
import os
import re
import sqlite3
from datetime import datetime, timedelta

import pytest

from ravel import accounts, actions, explain, history, store
from ravel.daemon import LOST_JOB_MESSAGE
from ravel_web import logstream

PASSWORD = "correct horse battery"
NOW = datetime(2026, 12, 19, 15, 30)


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
    (tmp_path / "logs").mkdir()
    return tmp_path


def _job(owner="maya", **kwargs):
    return store.add_job(kwargs.pop("command", ["echo", "x"]), gpus=kwargs.pop("gpus", 0), owner=owner, **kwargs)


def _set(job_id, **columns):
    with sqlite3.connect(os.environ["RAVEL_DB_PATH"]) as conn:
        for column, value in columns.items():
            conn.execute(f"UPDATE jobs SET {column} = ? WHERE id = ?", (value, job_id))


def _ended(status, returncode=None, stderr="", owner="maya", **kwargs):
    job_id = _job(owner, **kwargs)
    assert store.try_claim_job(job_id, [])
    assert store.set_job_finished(job_id, status, returncode, "", stderr)
    _set(job_id, started_at="2026-12-19T15:20:00", finished_at="2026-12-19T15:22:00")
    return job_id


def _explain(job_id, daemon_running=True):
    return explain.explain(store.get_job(job_id), NOW, daemon_running=daemon_running)


def _reason(job_id, **kwargs):
    return _explain(job_id, **kwargs)["reason"]


def _write_log(job_id, data: bytes):
    with open(store.job_log_path(job_id), "wb") as f:
        f.write(data)


# --- Plain-language status -------------------------------------------------------------

def test_waiting_jobs_say_where_they_are_in_line():
    first = _job(gpus=1)
    second = _job()
    third = _job()
    assert _explain(first) == {
        "state": "queued", "label": "Waiting", "reason": "It's next in line. It needs 1 free GPU.", "tone": "waiting",
    }
    assert _reason(second) == "1 job is ahead of it."
    assert _reason(third) == "2 jobs are ahead of it."
    assert _reason(_job(gpus=1)) == "Waiting for a free GPU: 3 jobs are ahead of it."
    assert _reason(_job(gpus=2)) == "Waiting for 2 free GPUs: 4 jobs are ahead of it."


def test_waiting_with_no_scheduler_says_how_to_start_it():
    job_id = _job()
    assert _reason(job_id, daemon_running=False).startswith("ravel's scheduler isn't running, so nothing will start.")


def test_waiting_for_dependencies_names_them():
    first = _job()
    second = _job()
    third = _job(depends_on=[first, second])
    store.try_claim_job(first, [])
    assert _reason(third) == f"Waits for echo x (job {first}, running) and echo x (job {second}, waiting) to finish."


def test_blocked_jobs_name_the_dependency_and_what_to_do():
    dep = _ended("failed", 1)
    job_id = _job(depends_on=[dep])
    store.mark_blocked_jobs_due_to_failed_deps()
    assert _explain(job_id)["label"] == "Can't run"
    assert _reason(job_id) == (
        f"It depends on echo x (job {dep}, failed), so it can't run. Rerun that job, then rerun this one."
    )


def test_blocked_by_a_cleared_dependency():
    job_id = _job()
    _set(job_id, status="blocked", stderr="dependency was cleared before it completed")
    assert _reason(job_id).startswith("A job it depends on was cleared before it finished")


def test_running_says_since_when_where_and_its_deadline():
    job_id = _job(timeout=1800)
    store.try_claim_job(job_id, [0, 1])
    _set(job_id, started_at="2026-12-19T15:25:00")
    assert _explain(job_id)["tone"] == "active"
    assert _reason(job_id) == (
        "Running for 5m, since 15:25, on GPUs 0, 1. ravel will stop it at 15:55 if it's still running "
        "(time limit 30m)."
    )


def test_finished_says_how_long_it_took():
    job_id = _ended("done", 0)
    assert _explain(job_id) == {
        "state": "done", "label": "Finished", "reason": "It finished successfully at 15:22, after 2m.", "tone": "good",
    }


@pytest.mark.parametrize(
    "returncode, stderr, reason",
    [
        (None, "timed out after 600s", "It ran past its time limit of 10m, so ravel stopped it."),
        (None, LOST_JOB_MESSAGE, "It ended while ravel's scheduler wasn't running, and didn't record how it ended."),
        (127, "", "Its command couldn't be started (exit code 127). Check the program's name and that it's installed; the log says more."),
        (126, "", "Its command isn't allowed to run (exit code 126). Check that the file is a program you can run."),
        (-9, "", "It was ended by SIGKILL, from outside ravel. It may have run out of memory."),
        (2, "", "Its command exited with code 2. The end of its log usually says why."),
        (None, "couldn't run: Its working folder, /gone, isn't there any more.", "Its working folder, /gone, isn't there any more."),
        (None, "[Errno 2] No such file or directory: '/gone'", "ravel couldn't start it."),  # from before C6
    ],
)
def test_failures_say_why(returncode, stderr, reason):
    job_id = _ended("failed", returncode, stderr, timeout=600)
    assert _explain(job_id)["tone"] == "bad"
    assert _reason(job_id) == reason


@pytest.mark.parametrize(
    "returncode, stderr, step",
    [
        (None, "timed out after 600s", "longer time limit"),
        (None, LOST_JOB_MESSAGE, "Check whether its results are there"),
        (127, "", "Fix the command"),
        (-9, "", "less memory"),
        (2, "", "Look for an error in the last lines"),
        (None, "couldn't run: The disk ravel uses is full.", "Fix that, then run it again"),
        (None, "No such file or directory", "daemon.log"),
    ],
)
def test_failures_say_what_to_do_next(returncode, stderr, step):
    assert step in _explain(_ended("failed", returncode, stderr, timeout=600))["next_step"]


def test_only_failed_jobs_have_a_next_step():
    for job_id in (_job(), _ended("done", 0), _ended("stopped")):
        assert "next_step" not in _explain(job_id)


def test_a_retried_failure_points_at_the_retry():
    job_id = _ended("failed", 1)
    history.record(job_id, history.RETRIED, "ravel", new_job="abc12345", attempt=1, of=2)
    assert _explain(job_id)["next_step"].startswith("See how job abc12345 goes")


def test_failures_mention_the_automatic_retry():
    job_id = _ended("failed", 1)
    history.record(job_id, history.RETRIED, "ravel", new_job="abc12345", attempt=1, of=2)
    assert _reason(job_id).endswith(" ravel retried it as job abc12345.")


def test_stopped_and_canceled_say_who():
    stopped = _ended("stopped")
    history.record(stopped, history.STOPPED, "priya")
    _set_events_time(stopped, "2026-12-19T15:22:00")
    assert _reason(stopped) == "Stopped by priya at 15:22, after 2m."

    canceled = _job()
    actions.cancel(canceled, "maya")
    reason = explain.explain(store.get_job(canceled))["reason"]
    assert re.fullmatch(r"Canceled by maya at \d\d:\d\d before it started\. The cancel can still be undone for a few seconds\.", reason)


def _set_events_time(job_id, at):
    with sqlite3.connect(os.environ["RAVEL_DB_PATH"]) as conn:
        conn.execute("UPDATE job_events SET at = ? WHERE job_id = ?", (at, job_id))


def test_removed_jobs_say_until_when_they_can_be_restored():
    job_id = _ended("done", 0)
    actions.remove(job_id, "maya")
    _set(job_id, removed_at="2026-12-19T15:25:00")
    result = _explain(job_id)
    assert result["state"] == "removed" and result["label"] == "Removed"
    assert result["reason"] == (
        "Removed by maya at 15:25. An admin can restore it until 18 Jan. "
        "It finished successfully at 15:22, after 2m."
    )


# --- GET /api/jobs/<id> --------------------------------------------------------------------

@pytest.fixture
def team():
    accounts.create_admin("root", PASSWORD)
    accounts.accept_link(accounts.invite_user("maya", accounts.MEMBER), PASSWORD, PASSWORD)
    accounts.accept_link(accounts.invite_user("sam", accounts.MEMBER), PASSWORD, PASSWORD)


def _client(username=None):
    from ravel_web.app import create_app

    client = create_app().test_client()
    if username:
        page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        assert client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": token}).status_code == 302
    return client


def test_job_detail_has_everything_the_job_page_needs(team, monkeypatch):
    monkeypatch.setattr("ravel.daemon.daemon_running", lambda: True)
    dep = _ended("done", 0)
    job_id = _job(gpus=1, depends_on=[dep], timeout=90, memory_tag="big", max_retries=2)
    _write_log(job_id, b"")

    response = _client("maya").get(f"/api/jobs/{job_id}")

    assert response.status_code == 200
    data = response.get_json()
    job = data["job"]
    assert job["id"] == job_id and job["owner"] == "maya" and job["status"] == "queued"
    assert job["depends_on"] == [{"id": dep, "status": "done"}]
    assert job["time_limit"] == 90 and job["memory_tag"] == "big" and job["retries"] == 2
    assert {"started_at", "returncode", "gpus_assigned", "retried_from", "undo_until"} <= set(job)
    assert data["status"] == {
        "state": "queued", "label": "Waiting", "reason": "It's next in line. It needs 1 free GPU.", "tone": "waiting",
    }
    assert re.fullmatch(r"Submitted by maya at \d\d:\d\d", data["history"][0]["text"])
    assert data["actions"] == ["cancel", "rerun"]
    assert data["log"] == {
        "stream": f"/api/jobs/{job_id}/log", "download": f"/api/jobs/{job_id}/log/download", "bytes": 0,
    }
    assert data["last_lines"] == []


def test_job_detail_actions_follow_permissions(team):
    job_id = _ended("failed", 1)
    assert _client("maya").get(f"/api/jobs/{job_id}").get_json()["actions"] == ["rerun", "remove"]
    assert _client("sam").get(f"/api/jobs/{job_id}").get_json()["actions"] == []  # can look, can't touch
    assert _client("root").get(f"/api/jobs/{job_id}").get_json()["actions"] == ["rerun", "remove"]
    actions.remove(job_id, "maya")
    assert _client("maya").get(f"/api/jobs/{job_id}").get_json()["actions"] == ["rerun", "restore"]  # her own: undo
    assert _client("sam").get(f"/api/jobs/{job_id}").get_json()["actions"] == []
    _set(job_id, removed_at=(datetime.now() - timedelta(seconds=11)).isoformat())
    assert _client("maya").get(f"/api/jobs/{job_id}").get_json()["actions"] == ["rerun"]
    assert _client("root").get(f"/api/jobs/{job_id}").get_json()["actions"] == ["rerun", "restore"]


def test_job_detail_for_an_unknown_job(team):
    response = _client("maya").get("/api/jobs/nope1234")
    assert response.status_code == 404
    assert response.get_json()["error"] == "There's no job nope1234. It may have been cleared."


def test_job_detail_needs_sign_in(team):
    job_id = _job()
    assert _client().get(f"/api/jobs/{job_id}").status_code == 401
    assert _client().get(f"/api/jobs/{job_id}/log").status_code == 401


# --- The log stream ----------------------------------------------------------------------------

def _parse(stream: str):
    """SSE text → [(event, id, data)]; heartbeats as ("heartbeat", None, None)."""
    found = []
    for block in stream.split("\n\n"):
        if not block.strip():
            continue
        if block.startswith(":"):
            found.append(("heartbeat", None, None))
            continue
        fields = dict(line.split(": ", 1) for line in block.split("\n"))
        if "event" in fields:
            found.append((fields["event"], fields.get("id"), json.loads(fields["data"])))
    return found


def _text(found):
    return "".join(data["text"] for event, _, data in found if event == "log")


def test_stream_of_a_finished_job_sends_its_log_then_ends(team):
    job_id = _ended("done", 0)
    _write_log(job_id, b"epoch 1\nepoch 2\n")

    response = _client("maya").get(f"/api/jobs/{job_id}/log")

    assert response.status_code == 200
    assert response.mimetype == "text/event-stream"
    assert response.headers["X-Accel-Buffering"] == "no"
    assert response.headers["Cache-Control"] == "no-cache"
    body = response.get_data(as_text=True)
    assert body.startswith("retry: 2000\n\n")
    found = _parse(body)
    assert _text(found) == "epoch 1\nepoch 2\n"
    event, event_id, data = found[-1]
    assert event == "end" and event_id == "16"
    assert data["status"] == "done" and data["explain"]["label"] == "Finished"


def test_stream_resumes_from_last_event_id(team):
    job_id = _ended("done", 0)
    _write_log(job_id, b"epoch 1\nepoch 2\n")
    client = _client("maya")

    body = client.get(f"/api/jobs/{job_id}/log", headers={"Last-Event-ID": "8"}).get_data(as_text=True)
    assert _text(_parse(body)) == "epoch 2\n"
    assert _text(_parse(client.get(f"/api/jobs/{job_id}/log?from=8").get_data(as_text=True))) == "epoch 2\n"


def test_stream_says_stop_reconnecting_once_everything_was_sent(team):
    job_id = _ended("done", 0)
    _write_log(job_id, b"epoch 1\n")
    response = _client("maya").get(f"/api/jobs/{job_id}/log", headers={"Last-Event-ID": "8"})
    assert response.status_code == 204


def test_stream_of_a_long_log_starts_at_its_tail(team):
    job_id = _ended("done", 0)
    line = b"x" * 99 + b"\n"
    _write_log(job_id, line * 2000)  # 200 KB

    found = _parse(_client("maya").get(f"/api/jobs/{job_id}/log").get_data(as_text=True))

    skipped = found[0]
    assert skipped[0] == "skipped"
    assert skipped[2]["bytes"] % 100 == 0  # a whole number of lines
    text = _text(found)
    assert len(text) <= store.OUTPUT_TAIL_BYTES
    assert text.startswith("x" * 99 + "\n")
    assert skipped[2]["bytes"] + len(text) == 200_000
    assert all(len(data["text"]) <= logstream.CHUNK_BYTES for event, _, data in found if event == "log")


def test_stream_for_an_unknown_job(team):
    assert _client("maya").get("/api/jobs/nope1234/log").status_code == 404


class _FakeTime:
    """A clock that moves on only when the stream sleeps, running ``on_sleep`` each time."""

    def __init__(self, step=1.0, on_sleep=None):
        self.now = 0.0
        self.step = step
        self.sleeps = 0
        self.on_sleep = on_sleep

    def clock(self):
        return self.now

    def sleep(self, _seconds):
        self.sleeps += 1
        self.now += self.step
        if self.on_sleep:
            self.on_sleep(self.sleeps)


def test_stream_follows_a_running_job_line_by_line_until_it_ends():
    job_id = _job()
    store.try_claim_job(job_id, [])
    log = open(store.job_log_path(job_id), "wb")

    def job_runs(n):
        if n == 1:
            log.write(b"loading\nstep 1 of ")  # half a line: held back
        elif n == 2:
            log.write("2 é\n".encode())
        elif n == 3:
            log.write(b"50%\r100%\r")  # progress bars count as lines
        elif n == 4:
            log.write(b"no newline at the end")
            log.close()
            store.set_job_finished(job_id, "done", 0, "", "")
        log.flush() if not log.closed else None

    fake = _FakeTime(on_sleep=job_runs)
    found = _parse("".join(logstream.events(job_id, 0, clock=fake.clock, sleep=fake.sleep)))

    logs = [data["text"] for event, _, data in found if event == "log"]
    assert logs == ["loading\n", "step 1 of 2 é\n", "50%\r100%\r", "no newline at the end"]
    ids = [int(i) for event, i, _ in found if event == "log"]
    assert ids == sorted(ids) and ids[-1] == os.path.getsize(store.job_log_path(job_id))
    assert found[-1][0] == "end"


def test_stream_waits_for_a_queued_job_to_start():
    job_id = _job()

    def starts(n):
        if n == 2:
            store.try_claim_job(job_id, [])
            _write_log(job_id, b"hello\n")
        if n == 3:
            store.set_job_finished(job_id, "done", 0, "", "")

    fake = _FakeTime(on_sleep=starts)
    found = _parse("".join(logstream.events(job_id, 0, clock=fake.clock, sleep=fake.sleep)))
    assert _text(found) == "hello\n"
    assert found[-1][0] == "end"


def test_quiet_jobs_get_a_heartbeat_every_15_seconds():
    job_id = _job()
    store.try_claim_job(job_id, [])
    fake = _FakeTime(step=5.0)
    stream = logstream.events(job_id, 0, clock=fake.clock, sleep=fake.sleep)
    first = [next(stream) for _ in range(8)]
    found = _parse("".join(first))
    assert [e for e, _, _ in found].count("heartbeat") >= 2
    # One heartbeat per 15 seconds of quiet: here, every third 5-second poll.
    assert fake.now / logstream.HEARTBEAT_SECONDS >= [e for e, _, _ in found].count("heartbeat")


def test_streams_close_after_a_while_so_the_browser_reconnects():
    job_id = _job()
    store.try_claim_job(job_id, [])
    fake = _FakeTime(step=60.0)
    found = _parse("".join(logstream.events(job_id, 0, clock=fake.clock, sleep=fake.sleep)))
    assert fake.now >= logstream.STREAM_SECONDS
    assert all(event != "end" for event, _, _ in found)


def test_resume_offsets_are_checked():
    assert logstream.parse_offset("120") == 120
    assert logstream.parse_offset(" 7 ") == 7
    for bad in (None, "", "-1", "abc", "1e3"):
        assert logstream.parse_offset(bad) is None
    job_id = _job()
    _write_log(job_id, b"12345")
    assert logstream.start_offset(job_id, 999) == (5, 0)  # past the end: clamped
