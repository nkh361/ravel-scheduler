"""Error messages (C6, #40): plain words with a next step, never exception text."""
import errno
import os
import re
import sqlite3
import sys

import pytest

from ravel import accounts, actions, daemon, explain, procs, recipes, runner, store
from ravel_web import errors
from ravel_web.app import create_app

PASSWORD = "correct horse battery"
SECRET = "SECRET-/home/maya/thing"


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
    recipes._cache.clear()
    errors._recent.clear()
    return tmp_path


@pytest.fixture
def team():
    accounts.create_admin("root", PASSWORD)
    accounts.accept_link(accounts.invite_user("maya", accounts.MEMBER), PASSWORD, PASSWORD)


def _client(username=None):
    client = create_app().test_client()
    if username:
        token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
        client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": token})
    client.token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
    return client


def _post(client, url, body):
    return client.post(url, json=body, headers={"X-CSRF-Token": client.token})


def _breaks(exc):
    def broken(*args, **kwargs):
        raise exc
    return broken


def _log(state):
    path = state / "web.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


# --- Unknown errors -------------------------------------------------------------------------

def test_unknown_error_shows_a_code_and_logs_the_details(team, monkeypatch, _state, capsys):
    client = _client("maya")
    monkeypatch.setattr("ravel_web.app.joblist.job_list", _breaks(RuntimeError(SECRET)))
    response = client.get("/api/jobs?q=private-search")
    data = response.get_json()
    assert response.status_code == 500
    assert re.fullmatch(r"[A-Z2-9]{6}", data["code"])
    assert data["error"].endswith(f"If it keeps happening, give your admin this code: {data['code']}.")
    assert SECRET not in response.text and "RuntimeError" not in response.text and "Traceback" not in response.text
    log = _log(_state)
    assert f"code {data['code']}: GET '/api/jobs' by maya" in log
    assert "Traceback" in log and f"RuntimeError: {SECRET}" in log
    assert "private-search" not in log
    assert data["code"] in capsys.readouterr().err


def test_admins_are_told_where_to_look(team, monkeypatch, _state):
    client = _client("root")
    monkeypatch.setattr("ravel_web.app.joblist.job_list", _breaks(RuntimeError(SECRET)))
    assert str(_state / "web.log") in client.get("/api/jobs").get_json()["error"]


def test_a_broken_page_is_a_page(monkeypatch):
    client = _client()
    monkeypatch.setattr("ravel_web.app._recipe_help", _breaks(KeyError(SECRET)))
    response = client.get("/new")
    assert response.status_code == 500 and response.mimetype == "text/html"
    assert "Something went wrong" in response.text and "Try again" in response.text and 'href="/"' in response.text
    assert SECRET not in response.text and "KeyError" not in response.text


def test_the_same_problem_keeps_its_code_and_is_logged_once(monkeypatch, _state):
    client = _client()
    monkeypatch.setattr("ravel_web.app.joblist.job_list", _breaks(RuntimeError("one")))
    codes = {client.get("/api/jobs").get_json()["code"] for _ in range(3)}
    assert len(codes) == 1 and _log(_state).count("Traceback") == 1
    monkeypatch.setattr("ravel_web.app.joblist.job_list", _breaks(RuntimeError("two")))
    assert client.get("/api/jobs").get_json()["code"] not in codes


def test_an_unwritable_log_still_answers(monkeypatch, capsys):
    client = _client()
    monkeypatch.setattr("ravel_web.app.joblist.job_list", _breaks(RuntimeError(SECRET)))
    monkeypatch.setattr(errors, "_write", _breaks(OSError(errno.ENOSPC, "full")))
    response = client.get("/api/jobs")
    assert response.status_code == 500 and SECRET not in response.text
    assert SECRET in capsys.readouterr().err  # the details go to the terminal instead


def test_the_log_starts_afresh_when_big(monkeypatch, _state):
    monkeypatch.setattr(errors, "MAX_LOG_BYTES", 10)
    errors.record(RuntimeError("first"))
    errors.record(RuntimeError("second"))
    assert "first" in (_state / "web.log.1").read_text() and "second" in _log(_state)


@pytest.mark.skipif(os.name == "nt", reason="Windows has no file modes")
def test_only_ravels_user_can_read_the_log(_state):
    errors.record(RuntimeError("x"))
    assert (_state / "web.log").stat().st_mode & 0o077 == 0


def test_account_link_secrets_stay_out_of_the_log(monkeypatch, _state):
    client = create_app().test_client()
    monkeypatch.setattr("ravel_web.app.accounts.lookup_link", _breaks(RuntimeError("x")))
    assert client.get("/account/the-secret-token").status_code == 500
    assert "GET '/account/...'" in _log(_state)
    assert "the-secret-token" not in _log(_state)


# --- Known causes -----------------------------------------------------------------------------

@pytest.mark.parametrize(
    "exc, words",
    [
        (sqlite3.OperationalError("database is locked"), errors.BUSY),
        (sqlite3.OperationalError("database or disk is full"), errors.DISK_FULL),
        (sqlite3.OperationalError("unable to open database file"), errors.CANT_OPEN),
        (sqlite3.OperationalError("attempt to write a readonly database"), errors.CANT_OPEN),
        (sqlite3.DatabaseError("file is not a database"), errors.DAMAGED),
        (OSError(errno.ENOSPC, "No space left on device"), errors.DISK_FULL),
        (PermissionError(errno.EACCES, SECRET), errors.CANT_OPEN),
    ],
)
def test_known_causes_say_what_to_do(monkeypatch, exc, words):
    client = _client()
    monkeypatch.setattr("ravel_web.app.joblist.job_list", _breaks(exc))
    response = client.get("/api/jobs")
    assert response.status_code == 503
    assert response.get_json()["error"].startswith(words)
    assert str(exc) not in response.text


def test_a_damaged_database_still_gets_a_page(_state):
    client = create_app().test_client()
    (_state / "ravel.db").write_bytes(b"not a database at all" * 100)
    for url in ("/", "/new", "/login"):
        response = client.get(url)
        assert response.status_code == 503 and "database is damaged" in response.text


# --- Addresses and requests that don't work ----------------------------------------------------------

def test_missing_pages_and_wrong_methods():
    client = _client()
    page = client.get("/nope")
    assert page.status_code == 404 and "There's no page here" in page.text.replace("&#39;", "'")
    api = client.get("/api/nope")
    assert api.status_code == 404 and "Jobs page" in api.get_json()["error"]
    wrong = client.delete("/api/jobs", headers={"X-CSRF-Token": client.token})
    assert wrong.status_code == 405 and wrong.get_json()["error"] and "GET" in wrong.headers["Allow"]


def test_a_stale_page_says_to_reload(team):
    response = _client("maya").post("/api/jobs", json={}, headers={"X-CSRF-Token": "old"})
    assert response.status_code == 403 and "Reload it" in response.get_json()["error"]


# --- Starting jobs --------------------------------------------------------------------------------------

def test_a_queued_job_is_never_reported_as_failed(monkeypatch):
    client = _client()
    monkeypatch.setattr("ravel_web.app._ensure_daemon", _breaks(OSError(SECRET)))
    response = _post(client, "/api/jobs", {"command": "echo hi"})
    assert response.status_code == 201
    assert "ravel daemon start" in response.get_json()["warning"] and SECRET not in response.text
    assert len(store.list_jobs()) == 1


def test_an_unknown_error_while_starting_says_to_look_first(monkeypatch):
    client = _client()
    monkeypatch.setattr("ravel_web.app.add_job", _breaks(RuntimeError(SECRET)))
    error = _post(client, "/api/jobs", {"command": "echo hi"}).get_json()["error"]
    assert "Look for it on the Jobs page before you run it again" in error


@pytest.mark.parametrize("field", ["gpus", "priority", "retries", "time_limit"])
@pytest.mark.parametrize("value", [10**30, "9" * 17, "9" * 40])
def test_huge_numbers_are_a_field_error(field, value):
    response = _post(_client(), "/api/jobs", {"command": "echo hi", field: value})
    assert response.status_code == 400
    assert [e["field"] for e in response.get_json()["errors"]] == [field]


# --- Failures outside the web server --------------------------------------------------------------------

def test_a_failed_stop_hides_the_exception(monkeypatch, _state):
    client = _client()
    job_id = store.add_job(["echo"], gpus=0, owner="cli")
    store.try_claim_job(job_id, [])
    store.set_job_pid(job_id, 4242, 1.0)
    monkeypatch.setattr(procs, "is_job_process", lambda *a: True)
    monkeypatch.setattr(procs, "request_stop", _breaks(PermissionError(SECRET)))
    response = _post(client, f"/api/jobs/{job_id}/stop", {})
    assert response.status_code == 500
    assert "4242" in response.get_json()["error"] and SECRET not in response.text
    assert SECRET in _log(_state)


def test_a_job_whose_folder_is_gone_says_so(_state, capfd):
    gone = str(_state / "gone")
    job_id = store.add_job([sys.executable, "-c", "1"], gpus=0, cwd=gone)
    store.try_claim_job(job_id, [])
    daemon._run_job(job_id, [])
    status = explain.explain(store.get_job(job_id))
    assert status["reason"] == f"Its working folder, {gone}, isn't there any more."
    assert status["next_step"] == "Fix that, then run it again."
    err = capfd.readouterr().err
    assert job_id in err and "Traceback" in err


def test_other_start_failures_point_at_the_daemon_log(monkeypatch, _state):
    monkeypatch.setattr(procs, "spawn_job", _breaks(RuntimeError(SECRET)))
    job_id = store.add_job(["echo"], gpus=0)
    store.try_claim_job(job_id, [])
    daemon._run_job(job_id, [])
    text = _client().get(f"/api/jobs/{job_id}").text
    assert SECRET not in text and f"look for job {job_id}" in text


@pytest.mark.parametrize(
    "exc, words",
    [
        (FileNotFoundError(errno.ENOENT, "No such file"), "There's no program called nope-x."),
        (PermissionError(errno.EACCES, "denied"), "isn't allowed to run"),
        (OSError(errno.ENOEXEC, "Exec format error"), "isn't a program this machine can run"),
        (OSError(errno.E2BIG, "Argument list too long"), "too long"),
        (OSError(errno.EIO, "I/O error"), "couldn't be started (system error"),
    ],
)
def test_programs_that_cant_start_say_why(exc, words):
    text = runner.why_not_started("nope-x", exc)
    assert words in text and exc.strerror not in text and "Errno" not in text


def test_a_broken_log_stream_sends_a_problem():
    def stream():
        yield "event: log\ndata: {}\n\n"
        raise RuntimeError(SECRET)

    sent = list(errors.guard_stream(stream()))
    assert len(sent) == 2 and sent[1].startswith("event: problem\n") and "code " in sent[1] and SECRET not in sent[1]


# --- Recipe files ------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text, words",
    [
        ("name: X\ncommand: echo\ndescription: 2026-13-45\n", "date that doesn't exist"),
        ("name: X\ncommand: echo\n? [a, b]\n: 1\n", "can't be read"),
        ("name: X\ncommand: e\ngpus: !!int abc\n", "can't be read"),
        ("a: " + "[" * 3000, "The file"),
        ("name: X\ncommand: e\ngpus: " + "9" * 30 + "\n", "at most 1,000"),
        ("name: X\ncommand: e\ntime_limit: 99999999999d\n", "at most 3,650 days"),
        ("name: X\n\tcommand: y\n", "spaces, not tabs"),
        ("name: a: b\ncommand: x\n", "quotes around text that has a colon"),
        ("name: \"X\ncommand: echo\n", "A quote isn't closed"),
        ("name: X\ncommand: echo 'a\n", "quote that isn't closed"),
        ("name: !!python/object:os.system x\ncommand: e\n", "starts with * or !"),
        ("name: X\ncommand: e\n---\nname: Y\n", "one recipe in each file"),
        ("name: \x01\ncommand: e\n", "character that can't be shown"),
    ],
)
def test_one_bad_recipe_never_hides_the_others(_state, text, words):
    folder = _state / "recipes"
    folder.mkdir()
    (folder / "good.yaml").write_text(recipes.SAMPLE_RECIPE)
    (folder / "bad.yaml").write_text(text)
    response = _client().get("/api/recipes")
    assert response.status_code == 200
    data = response.get_json()
    assert [r["id"] for r in data["recipes"]] == ["good"]
    assert [p["file"] for p in data["problems"]] == ["bad.yaml"] and words in data["problems"][0]["message"]
