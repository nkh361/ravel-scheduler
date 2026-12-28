import sqlite3

import pytest
from click.testing import CliRunner

from ravel import accounts, store
from ravel.cli import main as cli_main

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.cli.daemon_running", lambda: True)
    return tmp_path


@pytest.fixture
def os_user(monkeypatch):
    def set_user(name):
        monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: name)

    set_user("nathan")
    return set_user


def _run(*args):
    result = CliRunner().invoke(cli_main, list(args))
    assert result.exit_code == 0, result.output
    return result


def _only_job():
    jobs = store.list_jobs()
    assert len(jobs) == 1
    return jobs[0]


# --- Who owns a CLI job -------------------------------------------------------------

def test_cli_job_without_matching_account_is_owned_by_cli(os_user):
    _run("run", "echo hi", "--no-wait")
    assert _only_job()["owner"] == "cli"


def test_cli_job_belongs_to_account_matching_os_user(os_user):
    accounts.create_admin("Nathan", PASSWORD)  # matched ignoring case
    _run("run", "echo hi", "--no-wait")
    assert _only_job()["owner"] == "Nathan"


def test_pending_invite_still_counts_as_the_os_users_account(os_user):
    accounts.invite_user("nathan")
    assert accounts.cli_owner() == "nathan"


def test_no_login_name_falls_back_to_cli(monkeypatch):
    def no_user():
        raise OSError("no login name")

    monkeypatch.setattr("ravel.accounts.getpass.getuser", no_user)
    assert accounts.cli_owner() == "cli"


def test_submitted_jobs_have_an_owner(os_user, tmp_path):
    accounts.create_admin("nathan", PASSWORD)
    jobs_file = tmp_path / "jobs.txt"
    jobs_file.write_text("echo one\necho two\n")
    _run("submit", str(jobs_file), "--no-wait")
    assert [job["owner"] for job in store.list_jobs()] == ["nathan", "nathan"]


def test_manual_retry_belongs_to_whoever_retried(os_user):
    accounts.create_admin("nathan", PASSWORD)
    original = store.add_job(["echo", "hi"], owner="maya")
    assert store.try_claim_job(original, [])
    assert store.set_job_finished(original, "failed", 1, "", "")
    _run("retry", original, "--no-wait")
    retry = next(job for job in store.list_jobs() if job["id"] != original)
    assert retry["owner"] == "nathan"


def test_cli_is_reserved_as_a_username():
    with pytest.raises(accounts.AccountError, match="used by ravel itself"):
        accounts.invite_user("CLI")


# --- Jobs from before owners existed ----------------------------------------------------

def test_earlier_jobs_get_a_placeholder_owner(_state):
    job_id = store.add_job(["echo", "old"])
    with sqlite3.connect(str(_state / "ravel.db")) as conn:
        conn.execute("UPDATE jobs SET owner = NULL")
        conn.execute("UPDATE meta SET value = '7' WHERE key = 'schema_version'")
    assert store.get_job(job_id)["owner"] == "earlier jobs"  # migration runs on connect
    # Only once: later jobs are not relabelled.
    new_id = store.add_job(["echo", "new"], owner="maya")
    assert store.get_job(new_id)["owner"] == "maya"


def test_database_without_owner_column_is_migrated(_state):
    db = str(_state / "ravel.db")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE jobs (id TEXT PRIMARY KEY, command TEXT NOT NULL, gpus INTEGER NOT NULL, "
            "status TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, "
            "gpus_assigned TEXT, returncode INTEGER, stdout TEXT, stderr TEXT)"
        )
        conn.execute(
            "INSERT INTO jobs (id, command, gpus, status, created_at) "
            "VALUES ('abc12345', '[\"echo\"]', 1, 'done', '2026-01-01T00:00:00')"
        )
    assert store.get_job("abc12345")["owner"] == "earlier jobs"


# --- Showing the owner -----------------------------------------------------------------

def test_logs_and_queue_show_owner():
    store.add_job(["echo", "hi"], owner="maya")
    assert "owner=maya" in _run("logs").output
    assert "(maya)" in _run("queue").output


def test_web_job_list_shows_owner_and_escapes_fields():
    from ravel_web.app import create_app

    store.add_job(["echo", "<img src=x onerror=alert(1)>"], owner="maya")
    client = create_app().test_client()
    jobs = client.get("/api/jobs").get_json()["jobs"]
    assert jobs[0]["owner"] == "maya"
    page = client.get("/").text
    assert ">Started by</th>" in page
    assert "innerHTML" not in page  # fields go in as text, never as HTML


def test_web_jobs_belong_to_signed_in_actor(os_user):
    from flask import g

    from ravel_web.app import create_app
    from ravel_web.auth import job_owner

    app = create_app()
    with app.test_request_context("/"):
        assert job_owner() == "cli"  # single-user install: acts like the CLI
        g.actor = {"username": "maya"}
        assert job_owner() == "maya"
