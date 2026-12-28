"""Per-person GPU limits (E1, #44)."""
import re
import sqlite3

import pytest
from click.testing import CliRunner

from ravel import accounts, daemon, explain, gpu_limits, joblist, recipes, store
from ravel.cli import main as cli_main
from ravel_web.app import create_app

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "8")
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
    monkeypatch.setattr("ravel.cli.start_daemon", lambda: None)
    monkeypatch.setattr("ravel.cli.daemon_running", lambda: True)
    recipes._cache.clear()
    return tmp_path


@pytest.fixture
def machine(monkeypatch):
    """A machine with 4 GPUs whose jobs keep running until told otherwise."""
    monkeypatch.setattr(daemon, "_run_job", lambda job_id, gpus_assigned: None)
    free = lambda n, reserved=None: [g for g in range(4) if g not in reserved][:n]
    monkeypatch.setattr(daemon, "get_free_gpus", free)


@pytest.fixture
def team():
    accounts.create_admin("root", PASSWORD)
    for name in ("maya", "sam"):
        accounts.accept_link(accounts.invite_user(name, accounts.POWER_USER), PASSWORD, PASSWORD)


def _job(owner="maya", gpus=1, **kwargs):
    return store.add_job(["echo"], gpus=gpus, owner=owner, **kwargs)


def _running():
    return {j["id"] for j in store.list_jobs(["running"])}


def _schedule():
    daemon.run_once(inline=True)
    return _running()


def _finish(job_id):
    store.set_job_finished(job_id, "done", 0, "", "")


def _client(username):
    client = create_app().test_client()
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
    client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": token})
    client.token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
    return client


def _post(client, url, body):
    return client.post(url, json=body, headers={"X-CSRF-Token": client.token})


# --- The daemon ---------------------------------------------------------------------------

def test_no_limit_by_default_so_one_person_can_use_everything(machine, team):
    jobs = {_job("root") for _ in range(4)}
    assert _schedule() == jobs


def test_no_accounts_means_no_limits(machine):
    jobs = {_job("cli") for _ in range(4)}
    assert _schedule() == jobs


def test_a_limit_holds_jobs_until_one_finishes(machine, team):
    accounts.set_gpu_limit("maya", 2)
    first, second, third = _job(), _job("MAYA"), _job()
    assert _schedule() == {first, second}
    assert _schedule() == {first, second}
    _finish(first)
    assert _schedule() == {second, third}


def test_a_limit_holds_across_a_restart_and_counts_gpus_not_jobs(machine, team):
    accounts.set_gpu_limit("maya", 3)
    first = _job(gpus=2)
    assert _schedule() == {first}
    too_big, fits = _job(gpus=2), _job(gpus=1)
    assert _schedule() == {first, fits}  # counted afresh from the database every time
    assert store.get_job(too_big)["status"] == "queued"


def test_a_long_held_queue_doesnt_block_others(machine, team, monkeypatch):
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "3")
    accounts.set_gpu_limit("maya", 1)
    mine = [_job() for _ in range(30)]
    sams = _job("sam")
    assert _schedule() == {mine[0], sams}


def test_jobs_without_gpus_are_never_held(machine, team):
    accounts.set_gpu_limit("maya", 0)
    gpu, cpu = _job(), _job(gpus=0)
    assert _schedule() == {cpu}


def test_admins_can_be_limited_and_unlimited_again(machine, team):
    accounts.set_gpu_limit("root", 1)
    jobs = {_job("root") for _ in range(3)}
    assert len(_schedule()) == 1
    accounts.set_gpu_limit("root", None)
    assert _schedule() == jobs


def test_lowering_a_limit_leaves_running_jobs_alone(machine, team):
    jobs = {_job() for _ in range(3)}
    _schedule()
    accounts.set_gpu_limit("maya", 1)
    _job()
    assert _schedule() == jobs


# --- Saying why -------------------------------------------------------------------------------

def _reason(job_id, viewer="maya"):
    return explain.explain(store.get_job(job_id), daemon_running=True, viewer=viewer)["reason"]


def test_a_held_job_says_why(machine, team, monkeypatch):
    monkeypatch.setattr("ravel.daemon.daemon_running", lambda: True)
    accounts.set_gpu_limit("maya", 2)
    for _ in range(2):
        _job()
    _schedule()
    held = _job()
    assert _reason(held).startswith("You're using 2 of your 2 GPUs. It can start when")
    assert _reason(held, "sam").startswith("maya is using 2 of their 2 GPUs.")
    page = _client("maya").get(f"/api/jobs/{held}").get_json()["status"]["reason"]
    assert "You're using 2 of your 2 GPUs" in page
    notes = {j["id"]: j["note"] for j in joblist.job_list("maya")["jobs"]}
    assert notes[held] == "for your GPU limit: using 2 of 2"


def test_a_job_bigger_than_a_lowered_limit_says_it_wont_start(team):
    big = _job(gpus=3)
    accounts.set_gpu_limit("maya", 2)
    assert "so it can't start" in _reason(big) and "fewer GPUs" in _reason(big)


def test_held_jobs_dont_count_as_ahead_of_others(machine, team):
    accounts.set_gpu_limit("maya", 1)
    _job()
    _schedule()
    held = [_job(priority=1) for _ in range(3)]  # in front of sam, if they could start
    sams = _job("sam")
    assert _reason(sams, "sam").startswith("It's next in line")
    assert [j["id"] for j in joblist.job_list("sam", show="waiting")["jobs"]] == [*held, sams]
    accounts.set_gpu_limit("maya", None)
    assert "3 jobs are ahead of it" in _reason(sams, "sam")


# --- Starting a job that could never run ----------------------------------------------------------

def test_the_form_catches_too_many_gpus(team):
    accounts.set_gpu_limit("maya", 2)
    client = _client("maya")
    response = _post(client, "/api/jobs", {"command": "echo", "gpus": 3})
    assert response.status_code == 400
    assert response.get_json()["errors"] == [{
        "field": "gpus",
        "message": "You can use up to 2 GPUs at a time, and this job needs 3. Use fewer, or ask an admin to raise your limit.",
    }]
    assert _post(client, "/api/jobs", {"command": "echo", "gpus": 2}).status_code == 201
    assert "Your limit is 2 at a time" in client.get("/new").text
    assert "Your limit is" not in _client("sam").get("/new").text


def test_the_command_line_refuses_too(monkeypatch, team, tmp_path):
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "maya")
    accounts.set_gpu_limit("maya", 1)
    result = CliRunner().invoke(cli_main, ["run", "--gpus", "2", "--no-wait", "echo hi"])
    assert result.exit_code == 1 and "up to 1 GPU at a time" in " ".join(result.output.split())
    batch = tmp_path / "jobs.txt"
    batch.write_text("gpus=1 -- echo a\ngpus=2 -- echo b\n")
    result = CliRunner().invoke(cli_main, ["submit", str(batch), "--no-wait"])
    assert result.exit_code == 1 and "job 2: You can use up to 1 GPU" in " ".join(result.output.split())
    assert store.list_jobs() == []


# --- Setting limits -----------------------------------------------------------------------------------

def test_set_and_show_from_the_command_line(team):
    def run(*args):
        result = CliRunner().invoke(cli_main, ["user", *args])
        return result.exit_code, " ".join(result.output.split())

    assert run("gpu-limit", "maya") == (0, "maya has no GPU limit.")
    assert run("gpu-limit", "Maya", "2") == (0, "maya can use up to 2 GPUs at a time.")
    assert "(GPU limit 2)" in run("list")[1]
    assert run("gpu-limit", "maya", "none") == (0, "maya has no GPU limit.")
    assert run("gpu-limit", "nobody", "2")[0] == 1
    for bad in ("two", "1.5", "99999"):
        code, output = run("gpu-limit", "maya", bad)
        assert code == 1 and "whole number" in output


def test_admins_set_limits_on_the_web(machine, team):
    _job(gpus=3)
    _schedule()
    client = _client("root")
    people = {p["username"]: p for p in client.get("/api/people").get_json()["people"]}
    assert people["maya"]["using"] == 3 and people["maya"]["limit"] is None and set(people) == {"root", "maya", "sam"}
    data = _post(client, "/api/people/maya/gpu-limit", {"limit": "2"}).get_json()
    assert data["limit"] == 2 and data["message"].startswith("maya can use up to 2 GPUs at a time. Jobs using 3 GPUs are already running")
    assert accounts.gpu_limits() == {"maya": 2}
    assert _post(client, "/api/people/maya/gpu-limit", {"limit": ""}).get_json()["limit"] is None
    for bad in ("x", -1, 1.5, True, [2], 10**12):
        assert _post(client, "/api/people/maya/gpu-limit", {"limit": bad}).status_code == 400
    assert _post(client, "/api/people/maya/gpu-limit", {}).status_code == 400
    assert _post(client, "/api/people/nobody/gpu-limit", {"limit": 1}).status_code == 404
    assert accounts.gpu_limits() == {}


def test_only_admins_see_or_change_limits(team):
    client = _client("maya")
    page = client.get("/people")
    assert page.status_code == 403 and "Only admins" in page.text
    assert client.get("/api/people").status_code == 403
    assert _post(client, "/api/people/maya/gpu-limit", {"limit": 9}).status_code == 403
    assert 'href="/people"' not in client.get("/").text
    assert 'href="/people"' in _client("root").get("/").text
    assert create_app().test_client().get("/api/people").status_code == 401


def test_the_page_never_builds_html_from_names(team):
    assert "innerHTML" not in _client("root").get("/people").text


def test_a_new_invite_keeps_the_limit(team):
    accounts.invite_user("lee")
    accounts.set_gpu_limit("lee", 1)
    accounts.invite_user("lee")
    assert accounts.get_user("lee")["gpu_limit"] == 1


def test_older_databases_get_the_column(team, _state):
    with sqlite3.connect(_state / "ravel.db") as conn:
        conn.execute("ALTER TABLE users DROP COLUMN gpu_limit") if sqlite3.sqlite_version_info >= (3, 35) else pytest.skip("old SQLite")
        conn.execute("UPDATE meta SET value = '11' WHERE key = 'schema_version'")
    assert accounts.gpu_limits() == {}
    assert accounts.set_gpu_limit("maya", 2)["gpu_limit"] == 2
