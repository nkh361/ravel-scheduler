import os
import shutil
import subprocess
import sys
import threading
import time

import pytest

from click.testing import CliRunner

from ravel.cli import _collect_submit_jobs, _parse_submit_line
from ravel.cli import main as cli_main
from ravel.daemon import (
    LOST_JOB_MESSAGE,
    _gpu_env,
    _run_job,
    _watch_adopted_job,
    job_exit_path,
    job_log_path,
    recover_running_jobs,
    run_once,
)
from ravel.store import (
    add_job,
    clear_jobs,
    clear_jobs_for_tests,
    get_job,
    get_job_deps,
    list_jobs,
    list_ready_jobs,
    list_recent_jobs,
    mark_blocked_jobs_due_to_failed_deps,
    set_job_finished,
    set_job_pid,
    try_claim_job,
)


from ravel import procs as ravel_procs

REAL_KILL_TREE = ravel_procs.kill_tree


@pytest.fixture(autouse=True)
def _no_real_group_kills(monkeypatch):
    """Most tests use fake processes with made-up PIDs: never killpg() those.

    Tests that run real processes restore REAL_KILL_TREE themselves.
    """
    killed = []
    monkeypatch.setattr(ravel_procs, "kill_tree", killed.append)
    return killed


def _user_cmd(cmd):
    """The job's own command from the wrapper command the daemon spawns."""
    return list(cmd[cmd.index("--") + 1:]) if "--" in cmd else list(cmd)


def _finish(job_id, status, returncode, stdout, stderr):
    """Give a queued job a final status, going through 'running' like the daemon does."""
    assert try_claim_job(job_id, [])
    assert set_job_finished(job_id, status, returncode, stdout, stderr)


def _make_fake_proc_factory(calls):
    class FakeProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 12345
            self._cmd = _user_cmd(cmd)
            self._stdout_file = kwargs.get("stdout")
            self.returncode = 0

        def wait(self, timeout=None):
            calls.append(self._cmd)
            if hasattr(self._stdout_file, "write"):
                self._stdout_file.write("")
            return 0

    return lambda cmd, **kwargs: FakeProc(cmd, **kwargs)


def test_job_gets_executed(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))

    clear_jobs_for_tests()

    calls = []

    class FakeProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 12345
            self._cmd = _user_cmd(cmd)
            self._stdout_file = kwargs.get("stdout")
            self.returncode = 0

        def wait(self, timeout=None):
            calls.append(self._cmd)
            if hasattr(self._stdout_file, "write"):
                self._stdout_file.write("")
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: FakeProc(cmd, **kwargs))

    job_id = add_job(["echo", "hello", "ravel"], gpus=1)
    run_once(inline=True)

    assert len(calls) == 1
    assert "echo" in calls[0]
    job = get_job(job_id)
    assert job["status"] == "done"


def test_priority_fifo_order(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "1")

    clear_jobs_for_tests()

    calls = []

    class FakeProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 12345
            self._cmd = _user_cmd(cmd)
            self._stdout_file = kwargs.get("stdout")
            self.returncode = 0

        def wait(self, timeout=None):
            calls.append(self._cmd)
            if hasattr(self._stdout_file, "write"):
                self._stdout_file.write("")
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: FakeProc(cmd, **kwargs))

    job_low = add_job(["echo", "low"], gpus=1, priority=0)
    job_high_a = add_job(["echo", "high-a"], gpus=1, priority=10)
    job_high_b = add_job(["echo", "high-b"], gpus=1, priority=10)

    run_once(inline=True)
    run_once(inline=True)
    run_once(inline=True)

    assert calls[0] == ["echo", "high-a"]
    assert calls[1] == ["echo", "high-b"]
    assert calls[2] == ["echo", "low"]

    assert get_job(job_low)["status"] == "done"
    assert get_job(job_high_a)["status"] == "done"
    assert get_job(job_high_b)["status"] == "done"


def test_dag_dependency(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "1")

    clear_jobs_for_tests()

    calls = []

    class FakeProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 12345
            self._cmd = _user_cmd(cmd)
            self._stdout_file = kwargs.get("stdout")
            self.returncode = 0

        def wait(self, timeout=None):
            calls.append(self._cmd)
            if hasattr(self._stdout_file, "write"):
                self._stdout_file.write("")
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: FakeProc(cmd, **kwargs))

    job_a = add_job(["echo", "a"], gpus=1)
    job_b = add_job(["echo", "b"], gpus=1, depends_on=[job_a])

    run_once(inline=True)
    run_once(inline=True)

    assert calls[0] == ["echo", "a"]
    assert calls[1] == ["echo", "b"]
    assert get_job(job_b)["status"] == "done"


def test_memory_tag_limits(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "2")
    monkeypatch.setenv("RAVEL_MEMORY_LIMITS", "large=1")

    clear_jobs_for_tests()

    calls = []

    class FakeProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 12345
            self._cmd = _user_cmd(cmd)
            self._stdout_file = kwargs.get("stdout")
            self.returncode = 0

        def wait(self, timeout=None):
            calls.append(self._cmd)
            if hasattr(self._stdout_file, "write"):
                self._stdout_file.write("")
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: FakeProc(cmd, **kwargs))

    job_a = add_job(["echo", "large-a"], gpus=1, memory_tag="large")
    job_b = add_job(["echo", "large-b"], gpus=1, memory_tag="large")

    run_once(inline=True)
    running = list_jobs(["running"])
    assert len(running) == 0

    run_once(inline=True)
    assert get_job(job_a)["status"] == "done"
    assert get_job(job_b)["status"] == "done"


def test_blocked_dependency(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))

    clear_jobs_for_tests()

    job_a = add_job(["echo", "a"], gpus=1)
    job_b = add_job(["echo", "b"], gpus=1, depends_on=[job_a])

    _finish(job_a, "failed", 1, "", "boom")
    mark_blocked_jobs_due_to_failed_deps()

    assert get_job(job_b)["status"] == "blocked"


def test_recent_jobs_filter(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))

    clear_jobs_for_tests()

    job_a = add_job(["echo", "a"], gpus=1)
    job_b = add_job(["echo", "b"], gpus=1)
    _finish(job_a, "done", 0, "", "")
    _finish(job_b, "failed", 2, "", "fail")

    failed_jobs = list_recent_jobs(10, statuses=["failed"])
    done_jobs = list_recent_jobs(10, statuses=["done"])

    assert len(failed_jobs) == 1
    assert failed_jobs[0]["id"] == job_b
    assert len(done_jobs) == 1
    assert done_jobs[0]["id"] == job_a


def test_ravelfile_parsing_defaults_and_heredoc():
    defaults = {"gpus": 1, "priority": 0, "memory_tag": None}
    lines = [
        "SET GPUS 2",
        "SET PRIORITY 7",
        "JOB name=prep after=seed -- echo prep",
        "JOB python3 - <<'PY'",
        "print('hello')",
        "PY",
    ]
    jobs = _collect_submit_jobs(lines, defaults)
    assert defaults["gpus"] == 2
    assert defaults["priority"] == 7
    assert len(jobs) == 2

    parsed = _parse_submit_line(jobs[0], defaults["gpus"], defaults["priority"], None)
    assert parsed["name"] == "prep"
    assert parsed["after"] == ["seed"]


# ---------------------------------------------------------------------------
# Retry logic
# ---------------------------------------------------------------------------

def test_retry_failed_job_queues_new_job(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.cli.daemon_running", lambda: True)

    clear_jobs_for_tests()

    job_id = add_job(["echo", "hello"], gpus=2, priority=5, memory_tag="large")
    _finish(job_id, "failed", 1, "", "error")

    result = CliRunner().invoke(cli_main, ["retry", job_id, "--no-wait"])

    assert result.exit_code == 0
    new_jobs = [j for j in list_jobs() if j["id"] != job_id]
    assert len(new_jobs) == 1
    new = new_jobs[0]
    assert new["status"] == "queued"
    assert new["command"] == ["echo", "hello"]
    assert new["gpus"] == 2
    assert new["priority"] == 5
    assert new["memory_tag"] == "large"
    assert new["retried_from"] == job_id


def test_retry_stopped_job_queues_new_job(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.cli.daemon_running", lambda: True)

    clear_jobs_for_tests()

    job_id = add_job(["echo", "stopped"], gpus=1)
    _finish(job_id, "stopped", -1, "", "terminated")

    result = CliRunner().invoke(cli_main, ["retry", job_id, "--no-wait"])

    assert result.exit_code == 0
    new_jobs = [j for j in list_jobs() if j["id"] != job_id]
    assert len(new_jobs) == 1
    assert new_jobs[0]["status"] == "queued"
    assert new_jobs[0]["retried_from"] == job_id


def test_retry_non_retryable_status_does_not_create_job(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.cli.daemon_running", lambda: True)

    clear_jobs_for_tests()

    for status, finish_args in [
        ("queued", None),
        ("done", (0, "ok", "")),
    ]:
        clear_jobs_for_tests()
        job_id = add_job(["echo", "x"], gpus=1)
        if finish_args is not None:
            rc, stdout, stderr = finish_args
            _finish(job_id, status, rc, stdout, stderr)

        result = CliRunner().invoke(cli_main, ["retry", job_id, "--no-wait"])

        assert result.exit_code == 0
        assert len(list_jobs()) == 1, f"Expected no new job for status={status}"


def test_retry_nonexistent_job(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))

    clear_jobs_for_tests()

    result = CliRunner().invoke(cli_main, ["retry", "deadbeef", "--no-wait"])

    assert result.exit_code == 0
    assert list_jobs() == []


def test_retry_preserves_dependencies(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.cli.daemon_running", lambda: True)

    clear_jobs_for_tests()

    dep_id = add_job(["echo", "dep"], gpus=1)
    job_id = add_job(["echo", "main"], gpus=1, depends_on=[dep_id])
    _finish(job_id, "failed", 1, "", "error")

    result = CliRunner().invoke(cli_main, ["retry", job_id, "--no-wait"])

    assert result.exit_code == 0
    new_jobs = [j for j in list_jobs() if j["id"] not in {job_id, dep_id}]
    assert len(new_jobs) == 1
    assert dep_id in get_job_deps(new_jobs[0]["id"])


def test_retry_job_executes_and_succeeds(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.cli.daemon_running", lambda: True)

    clear_jobs_for_tests()

    calls = []
    monkeypatch.setattr(subprocess, "Popen", _make_fake_proc_factory(calls))

    job_id = add_job(["echo", "retry-me"], gpus=1)
    _finish(job_id, "failed", 1, "", "simulated failure")

    result = CliRunner().invoke(cli_main, ["retry", job_id, "--no-wait"])
    assert result.exit_code == 0

    run_once(inline=True)

    new_jobs = [j for j in list_jobs() if j["id"] != job_id]
    assert len(new_jobs) == 1
    new = new_jobs[0]
    assert new["status"] == "done"
    assert new["retried_from"] == job_id
    assert calls == [["echo", "retry-me"]]


# ---------------------------------------------------------------------------
# Live log streaming (ravel tail)
# ---------------------------------------------------------------------------

def test_tail_nonexistent_job(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))

    clear_jobs_for_tests()

    result = CliRunner().invoke(cli_main, ["tail", "deadbeef"])

    assert result.exit_code == 0
    assert "not found" in result.output.lower()


def test_tail_queued_job_says_not_started(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))

    clear_jobs_for_tests()

    job_id = add_job(["echo", "waiting"], gpus=1)
    result = CliRunner().invoke(cli_main, ["tail", job_id])

    assert result.exit_code == 0
    assert "not started" in result.output.lower()


def test_tail_finished_job_shows_log_file(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))

    clear_jobs_for_tests()

    job_id = add_job(["echo", "hello"], gpus=1)
    _finish(job_id, "done", 0, "hello world\n", "")

    log_path = job_log_path(job_id)
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w") as f:
        f.write("hello world\n")

    result = CliRunner().invoke(cli_main, ["tail", job_id])

    assert result.exit_code == 0
    assert "hello world" in result.output


def test_tail_finished_job_fallback_to_db(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))

    clear_jobs_for_tests()

    job_id = add_job(["echo", "stored"], gpus=1)
    _finish(job_id, "done", 0, "stored output\n", "")

    result = CliRunner().invoke(cli_main, ["tail", job_id])

    assert result.exit_code == 0
    assert "stored output" in result.output


def test_tail_running_job_shows_snapshot(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))

    clear_jobs_for_tests()

    job_id = add_job(["echo", "running"], gpus=1)
    try_claim_job(job_id, [0])

    log_path = job_log_path(job_id)
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w") as f:
        f.write("partial output so far\n")

    result = CliRunner().invoke(cli_main, ["tail", job_id])

    assert result.exit_code == 0
    assert "partial output so far" in result.output


def test_tail_follow_streams_until_done(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))

    clear_jobs_for_tests()

    job_id = add_job(["echo", "streaming"], gpus=1)
    try_claim_job(job_id, [0])

    log_path = job_log_path(job_id)
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w") as f:
        f.write("line one\nline two\n")

    def finish_after_delay():
        time.sleep(0.15)
        set_job_finished(job_id, "done", 0, "line one\nline two\n", "")

    t = threading.Thread(target=finish_after_delay)
    t.start()

    result = CliRunner().invoke(cli_main, ["tail", job_id, "--follow"])
    t.join()

    assert result.exit_code == 0
    assert "line one" in result.output
    assert "line two" in result.output


def test_job_output_written_to_log_file(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))

    clear_jobs_for_tests()

    class FakeProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 12345
            self._cmd = _user_cmd(cmd)
            self._stdout_file = kwargs.get("stdout")
            self.returncode = 0

        def wait(self, timeout=None):
            if hasattr(self._stdout_file, "write"):
                self._stdout_file.write("job output line\n")
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: FakeProc(cmd, **kwargs))

    job_id = add_job(["echo", "output-test"], gpus=1)
    run_once(inline=True)

    log_path = job_log_path(job_id)
    assert os.path.exists(log_path)
    with open(log_path) as f:
        content = f.read()
    assert "job output line" in content

    job = get_job(job_id)
    assert job["status"] == "done"
    assert "job output line" in job["stdout"]


# ---------------------------------------------------------------------------
# Job timeouts
# ---------------------------------------------------------------------------

def test_job_timeout_marks_failed(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))

    clear_jobs_for_tests()

    class FakeProcTimeout:
        def __init__(self, cmd, **kwargs):
            self.pid = 12345
            self._cmd = _user_cmd(cmd)
            self._stdout_file = kwargs.get("stdout")
            self.returncode = None

        def wait(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired(self._cmd, timeout)
            return -9

        def kill(self):
            pass

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: FakeProcTimeout(cmd, **kwargs))

    job_id = add_job(["sleep", "999"], gpus=1, timeout=5)
    run_once(inline=True)

    job = get_job(job_id)
    assert job["status"] == "failed"
    assert "timed out after 5s" in job["stderr"]


def test_job_without_timeout_not_killed(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))

    clear_jobs_for_tests()

    class FakeProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 12345
            self._cmd = _user_cmd(cmd)
            self._stdout_file = kwargs.get("stdout")
            self.returncode = 0

        def wait(self, timeout=None):
            if hasattr(self._stdout_file, "write"):
                self._stdout_file.write("")
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: FakeProc(cmd, **kwargs))

    job_id = add_job(["echo", "ok"], gpus=1)  # no timeout
    run_once(inline=True)

    assert get_job(job_id)["status"] == "done"


def test_timeout_inherited_by_retry(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.cli.daemon_running", lambda: True)

    clear_jobs_for_tests()

    job_id = add_job(["sleep", "999"], gpus=1, timeout=30)
    _finish(job_id, "failed", None, "", "timed out after 30s")

    result = CliRunner().invoke(cli_main, ["retry", job_id, "--no-wait"])
    assert result.exit_code == 0

    new_jobs = [j for j in list_jobs() if j["id"] != job_id]
    assert len(new_jobs) == 1
    assert new_jobs[0]["timeout"] == 30


# ---------------------------------------------------------------------------
# Auto-retry on failure
# ---------------------------------------------------------------------------

def _make_fake_proc_fail_factory(calls):
    class FakeProcFail:
        def __init__(self, cmd, **kwargs):
            self.pid = 12345
            self._cmd = _user_cmd(cmd)
            self._stdout_file = kwargs.get("stdout")
            self.returncode = 1

        def wait(self, timeout=None):
            calls.append(self._cmd)
            if hasattr(self._stdout_file, "write"):
                self._stdout_file.write("")
            return 1

    return lambda cmd, **kwargs: FakeProcFail(cmd, **kwargs)


def test_auto_retry_creates_new_job_on_failure(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))

    clear_jobs_for_tests()

    calls = []
    monkeypatch.setattr(subprocess, "Popen", _make_fake_proc_fail_factory(calls))

    job_id = add_job(["echo", "fail"], gpus=1, max_retries=2, owner="maya")
    run_once(inline=True)

    job = get_job(job_id)
    assert job["status"] == "failed"

    queued = list_jobs(["queued"])
    assert len(queued) == 1
    retry_job = queued[0]
    assert retry_job["retried_from"] == job_id
    assert retry_job["retry_count"] == 1
    assert retry_job["max_retries"] == 2
    assert retry_job["owner"] == "maya"  # an automatic retry keeps its owner


def test_auto_retry_exhausts_after_max_retries(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))

    clear_jobs_for_tests()

    calls = []
    monkeypatch.setattr(subprocess, "Popen", _make_fake_proc_fail_factory(calls))

    add_job(["echo", "fail"], gpus=1, max_retries=2)

    run_once(inline=True)  # attempt 1 → fails, queues attempt 2
    run_once(inline=True)  # attempt 2 → fails, queues attempt 3
    run_once(inline=True)  # attempt 3 → fails, no more retries

    assert len(calls) == 3
    assert list_jobs(["queued"]) == []
    all_jobs = list_jobs()
    assert all(j["status"] == "failed" for j in all_jobs)


def test_auto_retry_stops_on_success(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))

    clear_jobs_for_tests()

    attempt = [0]

    class FakeProcFlaky:
        def __init__(self, cmd, **kwargs):
            self.pid = 12345
            self._cmd = _user_cmd(cmd)
            self._stdout_file = kwargs.get("stdout")

        def wait(self, timeout=None):
            attempt[0] += 1
            if hasattr(self._stdout_file, "write"):
                self._stdout_file.write("")
            # fail first attempt, succeed second
            return 1 if attempt[0] == 1 else 0

        @property
        def returncode(self):
            return 1 if attempt[0] == 1 else 0

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: FakeProcFlaky(cmd, **kwargs))

    add_job(["echo", "flaky"], gpus=1, max_retries=3)

    run_once(inline=True)  # fails → auto-retry queued
    run_once(inline=True)  # succeeds → no more retries

    assert list_jobs(["queued"]) == []
    done = list_jobs(["done"])
    assert len(done) == 1
    assert done[0]["retry_count"] == 1


def test_auto_retry_on_timeout(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))

    clear_jobs_for_tests()

    class FakeProcTimeout:
        def __init__(self, cmd, **kwargs):
            self.pid = 12345
            self._cmd = _user_cmd(cmd)
            self._stdout_file = kwargs.get("stdout")
            self.returncode = None

        def wait(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired(self._cmd, timeout)
            return -9

        def kill(self):
            pass

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: FakeProcTimeout(cmd, **kwargs))

    job_id = add_job(["sleep", "999"], gpus=1, timeout=5, max_retries=1)
    run_once(inline=True)

    assert get_job(job_id)["status"] == "failed"

    queued = list_jobs(["queued"])
    assert len(queued) == 1
    assert queued[0]["retried_from"] == job_id
    assert queued[0]["timeout"] == 5
    assert queued[0]["retry_count"] == 1


def test_gpu_env_restricts_visible_devices():
    base = {"PATH": "/usr/bin", "CUDA_DEVICE_ORDER": "FASTEST_FIRST"}
    env = _gpu_env(base, [2, 5])

    assert env["CUDA_VISIBLE_DEVICES"] == "2,5"
    assert env["NVIDIA_VISIBLE_DEVICES"] == "2,5"
    assert env["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"
    assert env["PATH"] == "/usr/bin"
    # base env is not mutated
    assert "CUDA_VISIBLE_DEVICES" not in base
    assert base["CUDA_DEVICE_ORDER"] == "FASTEST_FIRST"


def test_gpu_env_overrides_inherited_cuda_visible_devices():
    env = _gpu_env({"CUDA_VISIBLE_DEVICES": "0,1,2,3"}, [1])
    assert env["CUDA_VISIBLE_DEVICES"] == "1"


def test_gpu_env_no_gpus_hides_all_devices():
    env = _gpu_env({}, [])
    assert env["CUDA_VISIBLE_DEVICES"] == ""


def test_job_process_receives_cuda_visible_devices(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "1")
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)

    clear_jobs_for_tests()

    envs = []

    class FakeProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 12345
            envs.append(kwargs.get("env"))
            self.returncode = 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: FakeProc(cmd, **kwargs))

    job_id = add_job(["python", "train.py"], gpus=2)
    run_once(inline=True)

    job = get_job(job_id)
    assert job["status"] == "done"
    assert len(envs) == 1
    expected = ",".join(map(str, job["gpus_assigned"]))
    assert job["gpus_assigned"] == [0, 1]
    assert envs[0]["CUDA_VISIBLE_DEVICES"] == expected
    assert envs[0]["NVIDIA_VISIBLE_DEVICES"] == expected
    assert envs[0]["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"


def _clear_env(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    clear_jobs_for_tests()


def _make_running(job_id):
    assert try_claim_job(job_id, [0])


def _make_done(job_id):
    _make_running(job_id)
    set_job_finished(job_id, "done", 0, "", "")


def test_clear_jobs_keeps_deps_of_jobs_not_cleared(monkeypatch, tmp_path):
    _clear_env(monkeypatch, tmp_path)

    upstream = add_job(["echo", "a"], gpus=0)
    finished_dep = add_job(["echo", "b"], gpus=0, depends_on=[upstream])
    _make_done(upstream)
    _make_done(finished_dep)

    running = add_job(["echo", "c"], gpus=0)
    _make_running(running)
    waiting = add_job(["echo", "d"], gpus=0, depends_on=[running])

    deleted = clear_jobs(["done"])

    assert deleted == 2
    assert get_job(upstream) is None
    assert get_job(finished_dep) is None
    # The edge between two jobs that were not cleared must survive...
    assert get_job_deps(waiting) == [running]
    # ...so the waiting job is still held back by its running dependency.
    assert waiting not in [j["id"] for j in list_ready_jobs()]
    assert get_job(waiting)["status"] == "queued"


def test_clear_jobs_removes_edges_of_cleared_jobs(monkeypatch, tmp_path):
    _clear_env(monkeypatch, tmp_path)

    done = add_job(["echo", "a"], gpus=0)
    _make_done(done)
    dependent = add_job(["echo", "b"], gpus=0, depends_on=[done])

    clear_jobs(["queued"])

    assert get_job(dependent) is None
    assert get_job(done)["status"] == "done"
    import sqlite3
    with sqlite3.connect(str(tmp_path / "ravel.db")) as conn:
        rows = conn.execute("SELECT job_id, depends_on FROM job_deps").fetchall()
    assert rows == []


def test_clear_jobs_blocks_dependents_of_unfinished_cleared_jobs(monkeypatch, tmp_path):
    _clear_env(monkeypatch, tmp_path)

    stopped = add_job(["echo", "a"], gpus=0)
    _make_running(stopped)
    set_job_finished(stopped, "stopped", -1, "", "terminated by user")
    dependent = add_job(["echo", "b"], gpus=0, depends_on=[stopped])

    clear_jobs(["stopped"])

    job = get_job(dependent)
    assert job["status"] == "blocked"
    assert "cleared" in job["stderr"]
    assert dependent not in [j["id"] for j in list_ready_jobs()]


def test_clear_jobs_dependent_of_cleared_done_job_stays_ready(monkeypatch, tmp_path):
    _clear_env(monkeypatch, tmp_path)

    done = add_job(["echo", "a"], gpus=0)
    _make_done(done)
    dependent = add_job(["echo", "b"], gpus=0, depends_on=[done])

    clear_jobs(["done"])

    assert get_job(dependent)["status"] == "queued"
    assert dependent in [j["id"] for j in list_ready_jobs()]


def test_clear_jobs_empty_statuses_deletes_nothing(monkeypatch, tmp_path):
    _clear_env(monkeypatch, tmp_path)

    a = add_job(["echo", "a"], gpus=0)
    b = add_job(["echo", "b"], gpus=0, depends_on=[a])

    assert clear_jobs([]) == 0
    assert get_job(a) is not None
    assert get_job_deps(b) == [a]


def test_clear_jobs_accepts_generator(monkeypatch, tmp_path):
    _clear_env(monkeypatch, tmp_path)

    queued = add_job(["echo", "a"], gpus=0)
    done = add_job(["echo", "b"], gpus=0)
    _make_done(done)

    assert clear_jobs(s for s in ["queued"]) == 1
    assert get_job(queued) is None
    assert get_job(done) is not None


def test_clear_all_jobs_removes_everything(monkeypatch, tmp_path):
    _clear_env(monkeypatch, tmp_path)

    a = add_job(["echo", "a"], gpus=0)
    add_job(["echo", "b"], gpus=0, depends_on=[a])

    assert clear_jobs() == 2
    assert list_jobs() == []


def test_cli_clear_queued_keeps_other_deps(monkeypatch, tmp_path):
    _clear_env(monkeypatch, tmp_path)

    running = add_job(["echo", "a"], gpus=0)
    _make_running(running)
    blocked_by_running = add_job(["echo", "b"], gpus=0, depends_on=[running])
    _make_running(blocked_by_running)  # simulate a dependent that already started
    extra = add_job(["echo", "c"], gpus=0)

    result = CliRunner().invoke(cli_main, ["clear", "--queued"])

    assert result.exit_code == 0
    assert "Cleared 1 queued jobs" in result.output
    assert get_job(extra) is None
    assert get_job_deps(blocked_by_running) == [running]


# --- get_free_gpus -------------------------------------------------------

from ravel import utils
from ravel.utils import get_free_gpus


@pytest.fixture
def fake_smi(monkeypatch):
    """Pretend nvidia-smi is installed and returns the given CSV rows."""
    monkeypatch.delenv("RAVEL_NO_GPU", raising=False)
    monkeypatch.delenv("RAVEL_GPU_MAX_UTIL", raising=False)
    monkeypatch.delenv("RAVEL_GPU_MAX_MEMORY", raising=False)
    monkeypatch.setattr(utils, "_warned", set(), raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/nvidia-smi")
    calls = []

    def set_rows(*rows):
        def check_output(cmd, **kwargs):
            calls.append(cmd)
            return ("\n".join(rows) + "\n").encode()

        monkeypatch.setattr(subprocess, "check_output", check_output)
        return calls

    return set_rows


# index, utilization %, memory.used MiB, memory.total MiB
IDLE = "{i}, 0, 300, 24576"


def test_free_gpus_idle_gpus_returned_in_order(fake_smi):
    fake_smi(IDLE.format(i=0), IDLE.format(i=1), IDLE.format(i=2))
    assert get_free_gpus(2) == [0, 1]


def test_free_gpus_low_util_high_memory_is_not_free(fake_smi):
    # 5% utilization but 23 GB of 24 GB used: the case from the issue.
    fake_smi("0, 5, 23552, 24576", IDLE.format(i=1))
    assert get_free_gpus(1) == [1]


def test_free_gpus_high_util_is_not_free(fake_smi):
    fake_smi("0, 95, 300, 24576", IDLE.format(i=1))
    assert get_free_gpus(1) == [1]


def test_free_gpus_all_busy_returns_empty(fake_smi):
    fake_smi("0, 95, 20000, 24576", "1, 5, 23552, 24576")
    assert get_free_gpus(1) == []


def test_free_gpus_not_enough_returns_empty(fake_smi):
    fake_smi(IDLE.format(i=0), "1, 95, 300, 24576")
    assert get_free_gpus(2) == []


def test_free_gpus_excludes_reserved(fake_smi):
    fake_smi(IDLE.format(i=0), IDLE.format(i=1), IDLE.format(i=2))
    assert get_free_gpus(2, reserved={0}) == [1, 2]
    assert get_free_gpus(1, reserved={0, 1, 2}) == []


def test_free_gpus_zero_requested_returns_empty(fake_smi):
    calls = fake_smi(IDLE.format(i=0))
    assert get_free_gpus(0) == []
    assert calls == []  # no need to ask nvidia-smi


def test_free_gpus_thresholds_configurable(fake_smi, monkeypatch):
    fake_smi("0, 30, 300, 24576", "1, 0, 9000, 24576")  # 30% util; ~37% memory
    assert get_free_gpus(1) == []
    monkeypatch.setenv("RAVEL_GPU_MAX_UTIL", "50")
    assert get_free_gpus(1) == [0]
    monkeypatch.setenv("RAVEL_GPU_MAX_UTIL", "20")
    monkeypatch.setenv("RAVEL_GPU_MAX_MEMORY", "40")
    assert get_free_gpus(1) == [1]


def test_free_gpus_invalid_threshold_uses_default(fake_smi, monkeypatch):
    fake_smi("0, 30, 300, 24576")
    monkeypatch.setenv("RAVEL_GPU_MAX_UTIL", "lots")
    assert get_free_gpus(1) == []


def test_free_gpus_na_utilization_falls_back_to_memory(fake_smi):
    fake_smi("0, [N/A], 300, 24576", "1, [N/A], 23552, 24576")
    assert get_free_gpus(2) == []
    assert get_free_gpus(1) == [0]


def test_free_gpus_nothing_verifiable_is_not_free(fake_smi):
    fake_smi("0, [N/A], [N/A], [N/A]")
    assert get_free_gpus(1) == []


def test_free_gpus_malformed_line_skipped(fake_smi):
    fake_smi("garbage", IDLE.format(i=1))
    assert get_free_gpus(1) == [1]


def test_free_gpus_nvidia_smi_error_returns_empty(fake_smi, monkeypatch):
    fake_smi()

    def boom(cmd, **kwargs):
        raise subprocess.CalledProcessError(9, cmd)

    monkeypatch.setattr(subprocess, "check_output", boom)
    assert get_free_gpus(1) == []


def test_free_gpus_nvidia_smi_timeout_returns_empty(fake_smi, monkeypatch):
    fake_smi()

    def hang(cmd, **kwargs):
        assert kwargs.get("timeout")
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "check_output", hang)
    assert get_free_gpus(1) == []


def test_free_gpus_without_nvidia_smi_uses_mock_and_respects_reserved(monkeypatch):
    monkeypatch.delenv("RAVEL_NO_GPU", raising=False)
    monkeypatch.setattr(utils, "_warned", set(), raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert get_free_gpus(2) == [0, 1]
    assert get_free_gpus(2, reserved={0, 1}) == [2, 3]


def test_free_gpus_no_gpu_mode_zero_requested(monkeypatch):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    assert get_free_gpus(0) == []


def test_daemon_waits_when_all_gpus_busy(fake_smi, monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    clear_jobs_for_tests()
    fake_smi("0, 5, 23552, 24576")

    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: started.append(cmd))

    job_id = add_job(["python", "train.py"], gpus=1)
    assert run_once(inline=True) is False
    assert started == []
    assert get_job(job_id)["status"] == "queued"


def test_daemon_runs_cpu_job_without_reserving_gpus(fake_smi, monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    clear_jobs_for_tests()
    fake_smi(IDLE.format(i=0))

    envs = []

    class FakeProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 1
            envs.append(kwargs["env"])

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: FakeProc(cmd, **kw))

    job_id = add_job(["python", "prep.py"], gpus=0)
    run_once(inline=True)

    job = get_job(job_id)
    assert job["status"] == "done"
    assert job["gpus_assigned"] == []
    assert envs[0]["CUDA_VISIBLE_DEVICES"] == ""


# --- ravel stop vs. the daemon ------------------------------------------

def _stop_env(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    clear_jobs_for_tests()


def test_set_job_finished_first_write_wins(monkeypatch, tmp_path):
    _stop_env(monkeypatch, tmp_path)
    job_id = add_job(["echo", "x"], gpus=1)

    # Not running yet: nothing to finish.
    assert set_job_finished(job_id, "done", 0, "", "") is False
    assert get_job(job_id)["status"] == "queued"

    assert try_claim_job(job_id, [0])
    assert set_job_finished(job_id, "stopped", None, "", "stopped by user") is True
    assert set_job_finished(job_id, "failed", 1, "", "late") is False

    job = get_job(job_id)
    assert job["status"] == "stopped"
    assert job["stderr"] == "stopped by user"


def test_set_job_pid_refused_once_job_stopped(monkeypatch, tmp_path):
    _stop_env(monkeypatch, tmp_path)
    job_id = add_job(["echo", "x"], gpus=1)
    assert try_claim_job(job_id, [0])
    assert set_job_pid(job_id, 111) is True

    set_job_finished(job_id, "stopped", None, "", "stopped by user")
    assert set_job_pid(job_id, 222) is False
    assert get_job(job_id)["pid"] is None


def test_stop_during_run_stays_stopped_and_does_not_retry(monkeypatch, tmp_path):
    """End to end: a real process, a real daemon worker thread, and `ravel stop`."""
    _stop_env(monkeypatch, tmp_path)
    job_id = add_job(["sleep", "30"], gpus=1, max_retries=2)
    assert try_claim_job(job_id, [0])

    worker = threading.Thread(target=_run_job, args=(job_id, [0]))
    worker.start()
    deadline = time.time() + 10
    while not get_job(job_id)["pid"] and time.time() < deadline:
        time.sleep(0.02)
    assert get_job(job_id)["pid"], "worker never started the process"

    # Run `ravel stop` in its own process, as in real use. In-process (CliRunner)
    # the CLI would share a parent with the worker's child, and psutil's wait()
    # could reap the exit status before Popen.wait() does, which then reports 0.
    result = subprocess.run(
        [sys.executable, "-c", "from ravel.cli import main; main()", "stop", job_id],
        capture_output=True,
        text=True,
        timeout=30,
    )
    worker.join(timeout=15)

    assert not worker.is_alive()
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Stopped {job_id}" in result.stdout
    job = get_job(job_id)
    assert job["status"] == "stopped"
    assert job["stderr"] == "stopped by user"
    # Recorded by the worker: SIGTERM, or the code ravel ends Windows processes with.
    assert job["returncode"] == (15 if os.name == "nt" else -15)
    assert len(list_jobs()) == 1, "a stopped job must not be auto-retried"


def test_worker_records_output_of_stopped_job(monkeypatch, tmp_path):
    _stop_env(monkeypatch, tmp_path)
    job_id = add_job(["python", "train.py"], gpus=1, max_retries=1)

    class FakeProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 4242
            self._log = kwargs["stdout"]

        def wait(self, timeout=None):
            self._log.write("epoch 1\n")
            # `ravel stop` lands while the process is running.
            set_job_finished(job_id, "stopped", None, "", "stopped by user")
            return -15

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: FakeProc(cmd, **kw))
    run_once(inline=True)

    job = get_job(job_id)
    assert job["status"] == "stopped"
    assert job["returncode"] == -15
    assert job["stdout"] == "epoch 1\n"
    assert len(list_jobs()) == 1


def test_stop_before_process_starts(monkeypatch, tmp_path):
    _stop_env(monkeypatch, tmp_path)
    job_id = add_job(["python", "train.py"], gpus=1)
    assert try_claim_job(job_id, [0])  # claimed, but no PID yet

    result = CliRunner().invoke(cli_main, ["stop", job_id])
    assert result.exit_code == 0
    assert "before its process started" in result.output
    assert get_job(job_id)["status"] == "stopped"

    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
    _run_job(job_id, [0])  # the worker picks it up late

    assert started == []
    assert get_job(job_id)["status"] == "stopped"


def test_stop_between_popen_and_pid_kills_process(monkeypatch, tmp_path):
    _stop_env(monkeypatch, tmp_path)
    job_id = add_job(["python", "train.py"], gpus=1, max_retries=1)
    assert try_claim_job(job_id, [0])
    killed = []

    class FakeProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 4242
            # `ravel stop` lands after the process starts but before its PID is saved.
            set_job_finished(job_id, "stopped", None, "", "stopped by user")

        def kill(self):
            killed.append(self.pid)

        def wait(self, timeout=None):
            return -9

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: FakeProc(cmd, **kw))
    _run_job(job_id, [0])

    assert killed == [4242]
    job = get_job(job_id)
    assert job["status"] == "stopped"
    assert job["returncode"] == -9
    assert len(list_jobs()) == 1


def test_stop_reports_job_finished_in_the_meantime(monkeypatch, tmp_path):
    _stop_env(monkeypatch, tmp_path)
    job_id = add_job(["echo", "x"], gpus=1)
    assert try_claim_job(job_id, [0])

    import ravel.store as store
    real_get_job = store.get_job
    calls = {"n": 0}

    def get_job_then_finish(jid):
        job = real_get_job(jid)
        calls["n"] += 1
        if calls["n"] == 1:
            # The daemon finishes the job right after `stop` reads it.
            set_job_finished(jid, "done", 0, "", "")
        return job

    monkeypatch.setattr(store, "get_job", get_job_then_finish)
    result = CliRunner().invoke(cli_main, ["stop", job_id])

    assert "it has already finished" in result.output
    assert real_get_job(job_id)["status"] == "done"


def test_stop_reports_when_process_cannot_be_ended(monkeypatch, tmp_path):
    _stop_env(monkeypatch, tmp_path)
    job_id = add_job(["echo", "x"], gpus=1)
    assert try_claim_job(job_id, [0])
    set_job_pid(job_id, 4242)

    def denied(pid):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(ravel_procs, "is_job_process", lambda pid, created: True)
    monkeypatch.setattr(ravel_procs, "request_stop", denied)
    result = CliRunner().invoke(cli_main, ["stop", job_id])

    assert result.exit_code == 1
    assert ("taskkill /F /T /PID 4242" if os.name == "nt" else "kill -9 4242") in " ".join(result.output.split())
    assert get_job(job_id)["status"] == "stopped"


def test_stop_job_that_is_not_running(monkeypatch, tmp_path):
    _stop_env(monkeypatch, tmp_path)
    job_id = add_job(["echo", "x"], gpus=1)

    result = CliRunner().invoke(cli_main, ["stop", job_id])

    assert "isn't running: it's still waiting to start. Cancel it instead." in result.output
    assert get_job(job_id)["status"] == "queued"


# --- Job wrapper and crash recovery (#17) --------------------------------

from ravel import runner


def _wait_until(predicate, timeout=20.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _run_wrapper(tmp_path, command):
    exit_path = str(tmp_path / "job.exit")
    proc = subprocess.run(
        ravel_procs.wrapper_command(command, exit_path), capture_output=True, text=True
    )
    return proc, runner.read_exit_code(exit_path)


def test_runner_records_exit_code(tmp_path):
    proc, recorded = _run_wrapper(tmp_path, [sys.executable, "-c", "import sys; sys.exit(3)"])
    assert recorded == 3
    assert proc.returncode == 3


@pytest.mark.skipif(os.name == "nt", reason="Windows processes aren't ended by signals")
def test_runner_records_signal_as_negative(tmp_path):
    _, recorded = _run_wrapper(
        tmp_path, [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"]
    )
    assert recorded == -15


def test_runner_missing_command_records_127(tmp_path):
    proc, recorded = _run_wrapper(tmp_path, ["definitely-not-a-real-command-xyz"])
    assert recorded == 127
    assert "There's no program called definitely-not-a-real-command-xyz." in proc.stderr


def _recovery_env(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    clear_jobs_for_tests()
    os.makedirs(tmp_path / "logs", exist_ok=True)


def _running_job(command=("echo", "x"), pid=None, pid_created=None, **kwargs):
    job_id = add_job(list(command), gpus=1, **kwargs)
    assert try_claim_job(job_id, [0])
    if pid is not None:
        assert set_job_pid(job_id, pid, pid_created)
    return job_id


DEAD_PID = 2**22 + 12345  # above the default pid_max on Linux and macOS


def test_recovery_requeues_job_that_never_started(monkeypatch, tmp_path):
    _recovery_env(monkeypatch, tmp_path)
    job_id = _running_job()  # claimed, but no PID: daemon died before starting it

    summary = recover_running_jobs(watch=False)

    assert summary["requeued"] == [job_id]
    job = get_job(job_id)
    assert job["status"] == "queued"
    assert job["gpus_assigned"] == []
    assert job_id in [j["id"] for j in list_ready_jobs()]


def test_recovery_finishes_job_from_exit_file(monkeypatch, tmp_path):
    _recovery_env(monkeypatch, tmp_path)
    job_id = _running_job(pid=DEAD_PID)
    runner.write_exit_code(job_exit_path(job_id), 0)
    with open(job_log_path(job_id), "w") as f:
        f.write("trained\n")

    summary = recover_running_jobs(watch=False)

    assert summary["finished"] == [job_id]
    job = get_job(job_id)
    assert job["status"] == "done"
    assert job["returncode"] == 0
    assert job["stdout"] == "trained\n"
    assert not os.path.exists(job_exit_path(job_id))


def test_recovery_failed_exit_file_applies_retry(monkeypatch, tmp_path):
    _recovery_env(monkeypatch, tmp_path)
    job_id = _running_job(pid=DEAD_PID, max_retries=1)
    runner.write_exit_code(job_exit_path(job_id), 2)

    recover_running_jobs(watch=False)

    job = get_job(job_id)
    assert job["status"] == "failed"
    assert job["returncode"] == 2
    retries = [j for j in list_jobs() if j["retried_from"] == job_id]
    assert len(retries) == 1 and retries[0]["status"] == "queued"


def test_recovery_lost_job_marked_failed_and_retried(monkeypatch, tmp_path):
    _recovery_env(monkeypatch, tmp_path)
    job_id = _running_job(pid=DEAD_PID, max_retries=1)  # no exit file

    recover_running_jobs(watch=False)

    job = get_job(job_id)
    assert job["status"] == "failed"
    assert job["returncode"] is None
    assert job["stderr"] == LOST_JOB_MESSAGE
    assert any(j["retried_from"] == job_id for j in list_jobs())


def test_recovery_releases_gpus_of_lost_job(monkeypatch, tmp_path):
    _recovery_env(monkeypatch, tmp_path)
    _running_job(pid=DEAD_PID)
    waiting = add_job(["echo", "next"], gpus=1)

    recover_running_jobs(watch=False)
    started = []

    class FakeProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 1
            started.append(_user_cmd(cmd))

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: FakeProc(cmd, **kw))
    run_once(inline=True)

    assert started == [["echo", "next"]]
    assert get_job(waiting)["status"] == "done"


def test_recovery_does_not_adopt_reused_pid(monkeypatch, tmp_path):
    _recovery_env(monkeypatch, tmp_path)
    # Our own PID is alive, but its start time doesn't match the job's record.
    job_id = _running_job(pid=os.getpid(), pid_created=1.0)

    summary = recover_running_jobs(watch=False)

    assert summary["adopted"] == []
    assert get_job(job_id)["status"] == "failed"


def _spawn_orphan_like(tmp_path, job_id, command):
    """Start a job through the real wrapper, as a previous daemon would have."""
    log = open(job_log_path(job_id), "w")
    proc = ravel_procs.spawn_job(command, job_exit_path(job_id), log, cwd=None, env=dict(os.environ))
    log.close()
    assert set_job_pid(job_id, proc.pid, ravel_procs.process_create_time(proc.pid))
    return proc


def test_recovery_adopts_live_job_and_records_its_exit_code(monkeypatch, tmp_path):
    _recovery_env(monkeypatch, tmp_path)
    job_id = _running_job(command=("python", "train.py"), max_retries=1)
    proc = _spawn_orphan_like(
        tmp_path, job_id, [sys.executable, "-c", "import time, sys; time.sleep(0.5); print('hi'); sys.exit(4)"]
    )

    summary = recover_running_jobs(watch=False)
    assert summary["adopted"] == [job_id]
    assert get_job(job_id)["status"] == "running"  # GPUs stay reserved meanwhile

    _watch_adopted_job(get_job(job_id), poll_interval=0.05)
    proc.wait()

    job = get_job(job_id)
    assert job["status"] == "failed"
    assert job["returncode"] == 4  # from the exit file, though we're not its parent
    assert "hi" in job["stdout"]
    assert any(j["retried_from"] == job_id for j in list_jobs())


def test_adopted_job_timeout_kills_whole_job(monkeypatch, tmp_path):
    _recovery_env(monkeypatch, tmp_path)
    monkeypatch.setattr(ravel_procs, "kill_tree", REAL_KILL_TREE)
    job_id = _running_job(command=("sleep",), timeout=1)
    proc = _spawn_orphan_like(tmp_path, job_id, ["sleep", "30"])
    # Pretend it started long ago, so its timeout has already passed.
    import sqlite3
    with sqlite3.connect(str(tmp_path / "ravel.db")) as conn:
        conn.execute("UPDATE jobs SET started_at = '2000-01-01T00:00:00' WHERE id = ?", (job_id,))

    _watch_adopted_job(get_job(job_id), poll_interval=0.05)

    assert proc.wait(timeout=10) == (15 if os.name == "nt" else -9)
    job = get_job(job_id)
    assert job["status"] == "failed"
    assert job["stderr"] == "timed out after 1s"


def test_timeout_kills_processes_started_by_the_job(monkeypatch, tmp_path):
    _recovery_env(monkeypatch, tmp_path)
    monkeypatch.setattr(ravel_procs, "kill_tree", REAL_KILL_TREE)
    import psutil

    pid_file = tmp_path / "bg.pid"
    code = (
        "import subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "open(sys.argv[1], 'w').write(str(child.pid))\n"
        "child.wait()\n"
    )
    job_id = add_job([sys.executable, "-c", code, str(pid_file)], gpus=0, timeout=3)
    run_once(inline=True)

    assert get_job(job_id)["stderr"] == "timed out after 3s"
    bg_pid = int(pid_file.read_text())

    def gone():
        try:
            return psutil.Process(bg_pid).status() == psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return True

    assert _wait_until(gone, timeout=10), "background process outlived the job"


def test_stop_ignores_reused_pid(monkeypatch, tmp_path):
    _stop_env(monkeypatch, tmp_path)
    # The recorded PID is now ours (the test process), with a different start time.
    job_id = _running_job(pid=os.getpid(), pid_created=1.0)
    signalled = []
    monkeypatch.setattr(ravel_procs, "request_stop", signalled.append)

    result = CliRunner().invoke(cli_main, ["stop", job_id])

    assert result.exit_code == 0
    assert "already exited" in result.output
    assert signalled == []
    assert get_job(job_id)["status"] == "stopped"


def test_daemon_crash_and_restart_adopts_running_job(monkeypatch, tmp_path):
    """End to end: kill -9 the daemon mid-job, start a new one, job ends `done`."""
    _recovery_env(monkeypatch, tmp_path)
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "2")
    job_id = add_job(
        [sys.executable, "-c", "import time; time.sleep(2); print('finished')"], gpus=1, max_retries=1
    )
    daemon_cmd = [sys.executable, "-m", "ravel.daemon"]

    first = subprocess.Popen(daemon_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert _wait_until(lambda: (get_job(job_id) or {}).get("pid")), "job never started"
        job_pid = get_job(job_id)["pid"]
    finally:
        first.kill()  # SIGKILL: no cleanup at all
        first.wait()

    assert ravel_procs.is_job_process(job_pid, get_job(job_id)["pid_created"]), \
        "job should outlive the daemon"
    assert get_job(job_id)["status"] == "running"

    second = subprocess.Popen(daemon_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert _wait_until(lambda: get_job(job_id)["status"] != "running", timeout=30)
    finally:
        second.kill()
        second.wait()

    job = get_job(job_id)
    assert job["status"] == "done", job
    assert job["returncode"] == 0
    assert "finished" in job["stdout"]
    assert len(list_jobs()) == 1  # no retry


# --- Worker slots ---------------------------------------------------------

def test_running_jobs_not_double_counted_against_max_workers(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "2")
    clear_jobs_for_tests()

    release = threading.Event()
    started = []

    class BlockingProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 4242
            started.append(_user_cmd(cmd))

        def wait(self, timeout=None):
            release.wait(10)
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: BlockingProc(cmd, **kw))
    executor = ThreadPoolExecutor(max_workers=2)
    active = set()
    try:
        first = add_job(["echo", "a"], gpus=1)
        assert run_once(executor=executor, active_futures=active)
        assert _wait_until(lambda: len(started) == 1, timeout=5)

        # One job running out of two workers: the second must start now.
        second = add_job(["echo", "b"], gpus=1)
        assert run_once(executor=executor, active_futures=active)
        assert _wait_until(lambda: len(started) == 2, timeout=5)
        assert get_job(second)["status"] == "running"

        # Both workers busy: a third job waits.
        third = add_job(["echo", "c"], gpus=1)
        assert not run_once(executor=executor, active_futures=active)
        assert get_job(third)["status"] == "queued"
    finally:
        release.set()
        executor.shutdown(wait=True)

    assert get_job(first)["status"] == "done"
    assert get_job(second)["status"] == "done"


# --- Output storage (#18) -------------------------------------------------

from ravel.store import OUTPUT_TAIL_BYTES, count_jobs_by_status, read_log_tail


def _output_env(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    clear_jobs_for_tests()
    os.makedirs(tmp_path / "logs", exist_ok=True)


def _big_log(path, lines=20000):
    with open(path, "w", newline="\n") as f:
        for i in range(lines):
            f.write(f"step {i:06d} loss=0.123456\n")


def test_read_log_tail_small_log_is_returned_whole(tmp_path):
    path = tmp_path / "small.log"
    path.write_text("one\ntwo\n")
    assert read_log_tail(str(path)) == "one\ntwo\n"


def test_read_log_tail_missing_file(tmp_path):
    assert read_log_tail(str(tmp_path / "nope.log")) == ""


def test_read_log_tail_large_log_keeps_only_the_end(tmp_path):
    path = tmp_path / "big.log"
    _big_log(path)
    size = os.path.getsize(path)
    assert size > 4 * OUTPUT_TAIL_BYTES

    tail = read_log_tail(str(path))

    note, rest = tail.split("\n", 1)
    assert note.startswith("[... ") and str(path) in note
    omitted = int(note.split()[1])
    assert omitted + len(rest.encode()) == size  # nothing lost or duplicated
    assert len(rest.encode()) <= OUTPUT_TAIL_BYTES
    assert rest.startswith("step ")  # starts on a whole line
    assert rest.endswith("step 019999 loss=0.123456\n")


def test_read_log_tail_handles_split_multibyte_characters(tmp_path):
    path = tmp_path / "utf8.log"
    path.write_text("é" * OUTPUT_TAIL_BYTES + "\nlast line ✓\n", encoding="utf-8")
    tail = read_log_tail(str(path))
    assert tail.endswith("last line ✓\n")
    assert "\ufffd" not in tail.split("\n", 1)[1]


def test_daemon_stores_only_output_tail(monkeypatch, tmp_path):
    _output_env(monkeypatch, tmp_path)

    class ChattyProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 4242
            self._log = kwargs["stdout"]

        def wait(self, timeout=None):
            for i in range(20000):
                self._log.write(f"step {i:06d} loss=0.123456\n")
            self._log.flush()
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: ChattyProc(cmd, **kw))
    job_id = add_job(["python", "train.py"], gpus=1)
    run_once(inline=True)

    job = get_job(job_id)
    assert job["status"] == "done"
    assert len(job["stdout"].encode()) < OUTPUT_TAIL_BYTES + 200
    assert job["stdout"].startswith("[... ")
    assert job["stdout"].endswith("step 019999 loss=0.123456\n")
    # The full output is still on disk.
    with open(job_log_path(job_id)) as f:
        assert f.read().startswith("step 000000")


def test_list_queries_do_not_load_output(monkeypatch, tmp_path):
    _output_env(monkeypatch, tmp_path)
    job_id = add_job(["echo", "x"], gpus=1)
    _finish(job_id, "done", 0, "some output\n", "")
    queued = add_job(["echo", "y"], gpus=1)

    for jobs in (list_jobs(), list_jobs(["done"]), list_recent_jobs(5), list_recent_jobs(5, ["done"])):
        assert jobs and all("stdout" not in j for j in jobs)
        assert all("stderr" in j and "status" in j for j in jobs)
    assert [j["id"] for j in list_ready_jobs()] == [queued]
    assert "stdout" not in list_ready_jobs()[0]
    assert get_job(job_id)["stdout"] == "some output\n"


def test_count_jobs_by_status(monkeypatch, tmp_path):
    _output_env(monkeypatch, tmp_path)
    add_job(["echo", "a"], gpus=1)
    add_job(["echo", "b"], gpus=1)
    done = add_job(["echo", "c"], gpus=1)
    _finish(done, "done", 0, "", "")

    assert count_jobs_by_status() == {"queued": 2, "done": 1}


def test_migration_trims_output_stored_by_older_versions(monkeypatch, tmp_path):
    _output_env(monkeypatch, tmp_path)
    big = add_job(["echo", "big"], gpus=1)
    small = add_job(["echo", "small"], gpus=1)
    huge_output = "".join(f"line {i}\n" for i in range(100000))
    import sqlite3
    with sqlite3.connect(str(tmp_path / "ravel.db")) as conn:
        conn.execute("UPDATE jobs SET stdout = ? WHERE id = ?", (huge_output, big))
        conn.execute("UPDATE jobs SET stdout = 'short\n' WHERE id = ?", (small,))
        conn.execute("UPDATE meta SET value = '4' WHERE key = 'schema_version'")

    trimmed = get_job(big)["stdout"]  # first connection runs the migration

    assert len(trimmed.encode()) < OUTPUT_TAIL_BYTES + 300
    assert trimmed.startswith("[... earlier output not stored; full log: ")
    assert f"/logs/{big}.log]" in trimmed
    assert trimmed.endswith("line 99999\n")
    assert get_job(small)["stdout"] == "short\n"


def test_clear_removes_log_files_of_cleared_jobs_only(monkeypatch, tmp_path):
    _output_env(monkeypatch, tmp_path)
    queued = add_job(["echo", "q"], gpus=1)
    done = add_job(["echo", "d"], gpus=1)
    _finish(done, "done", 0, "", "")
    for job_id in (queued, done):
        with open(job_log_path(job_id), "w") as f:
            f.write("log\n")
    runner.write_exit_code(job_exit_path(queued), 0)

    clear_jobs(["queued"])
    assert not os.path.exists(job_log_path(queued))
    assert not os.path.exists(job_exit_path(queued))
    assert os.path.exists(job_log_path(done))

    clear_jobs()
    assert not os.path.exists(job_log_path(done))


def test_tail_streams_full_log_not_stored_tail(monkeypatch, tmp_path):
    _output_env(monkeypatch, tmp_path)
    job_id = add_job(["echo", "x"], gpus=1)
    _big_log(job_log_path(job_id))
    _finish(job_id, "done", 0, read_log_tail(job_log_path(job_id)), "")

    result = CliRunner().invoke(cli_main, ["tail", job_id])

    assert result.output.startswith("step 000000")
    assert result.output.endswith("step 019999 loss=0.123456\n")


def test_wait_for_job_prints_output_and_returns_for_stopped_job(monkeypatch, tmp_path, capsys):
    from ravel.cli import _wait_for_job

    _output_env(monkeypatch, tmp_path)
    job_id = add_job(["echo", "x"], gpus=1)
    with open(job_log_path(job_id), "w") as f:
        f.write("[red]not markup[/red]\n")
    _finish(job_id, "stopped", -15, "", "stopped by user")

    _wait_for_job(job_id)  # used to loop forever on 'stopped'

    out = capsys.readouterr().out
    assert "[red]not markup[/red]" in out
    assert "stopped by user" in out
    assert "Finished" in out


def test_web_summary_counts(monkeypatch, tmp_path):
    _output_env(monkeypatch, tmp_path)
    from ravel_web.app import create_app

    add_job(["echo", "a"], gpus=1)
    failed = add_job(["echo", "b"], gpus=1)
    _finish(failed, "failed", 1, "", "")

    response = create_app().test_client().get("/api/summary")

    assert response.get_json()["counts"] == {
        "queued": 1, "running": 0, "blocked": 0, "failed": 1, "done": 0, "stopped": 0, "canceled": 0,
    }
