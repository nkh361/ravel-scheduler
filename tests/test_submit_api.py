import os
import re

import pytest
from click.testing import CliRunner

from ravel import accounts, cmdline, jobspec, recipes, store
from ravel.cli import main as cli_main

PASSWORD = "correct horse battery"
HOME = os.path.expanduser("~")
NO_FOLDER = r"C:\no\such\folder" if os.name == "nt" else "/no/such/folder"

RECIPE = """
name: Train
command: python3 train.py --rows {{rows}} --mode {{mode}} --tag {{tag}} --out {{out}}
working_dir: {work}
gpus: 2
time_limit: 30m
fields:
  rows: {{type: number, whole: true, min: 1, max: 1000, default: 10}}
  mode: {{type: choice, choices: [fast, full], default: fast}}
  tag: {{type: text, max_length: 20}}
  out: {{type: folder, within: [{work}], default: {work}}}
"""


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
    monkeypatch.setattr("ravel.cli.daemon_running", lambda: True)
    recipes._cache.clear()
    return tmp_path


@pytest.fixture
def work(tmp_path):
    path = tmp_path / "work"
    path.mkdir()
    return os.path.realpath(path)


@pytest.fixture
def recipe_folder(_state, work):
    folder = _state / "recipes"
    folder.mkdir()
    (folder / "train.yaml").write_text(RECIPE.format(work=work))
    (folder / "broken.yaml").write_text("name: Broken\n")
    return folder


def _client(username=None):
    from ravel_web.app import create_app

    client = create_app().test_client()
    if username:
        page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        assert client.post(
            "/login", data={"username": username, "password": PASSWORD, "csrf_token": token}
        ).status_code == 302
    client.csrf = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
    return client


def _submit(body, client=None):
    client = client or _client()
    if isinstance(body, dict):
        return client.post("/api/jobs", json=body, headers={"X-CSRF-Token": client.csrf})
    return client.post("/api/jobs", data=body, headers={"X-CSRF-Token": client.csrf, "Content-Type": "application/json"})


def _errors(response):
    assert response.status_code == 400, response.get_json()
    return {e["field"]: e["message"] for e in response.get_json()["errors"]}


# --- Starting from a recipe ------------------------------------------------------------------

def test_recipe_job_is_queued(recipe_folder, work, _web_never_starts_a_real_daemon):
    response = _submit({"recipe": "train", "fields": {"rows": "200", "tag": "exp1"}})
    assert response.status_code == 201
    data = response.get_json()
    job = store.get_job(data["job"]["id"])
    assert data["message"] == f"Job {job['id']} is in line to run."
    assert job["command"] == ["python3", "train.py", "--rows", "200", "--mode", "fast", "--tag", "exp1", "--out", work]
    assert job["cwd"] == work and job["gpus"] == 2 and job["timeout"] == 1800
    assert job["status"] == "queued" and job["owner"] == "cli"
    assert job["recipe"] == "train"
    assert job["recipe_values"] == {"rows": 200, "mode": "fast", "tag": "exp1", "out": work}
    assert data["job"]["recipe"] == "train" and data["job"]["time_limit"] == 1800
    assert _web_never_starts_a_real_daemon == [True]  # makes sure the daemon is running


def test_recipe_job_belongs_to_signed_in_actor(recipe_folder):
    accounts.create_admin("root", PASSWORD)
    accounts.accept_link(accounts.invite_user("maya"), PASSWORD, PASSWORD)
    response = _submit({"recipe": "train", "fields": {"tag": "mine"}}, _client("maya"))
    assert response.get_json()["job"]["owner"] == "maya"


@pytest.mark.parametrize(
    "body, field, message",
    [
        ({}, "recipe", "Choose a recipe."),
        ({"recipe": "  "}, "recipe", "Choose a recipe."),
        ({"recipe": 5}, "recipe", "Choose a recipe."),
        ({"recipe": "nope"}, "recipe", "There's no recipe called nope. It may have been renamed or removed."),
        ({"recipe": "broken"}, "recipe", "The broken recipe has a mistake in its file, so it can't be used until an admin fixes it."),
        ({"recipe": "train", "fields": ["tag"]}, "fields", 'Send the recipe\'s values as {"field name": value}.'),
        ({"recipe": "train", "fields": {"tag": "x", "colour": "red"}}, "colour", 'This recipe has no field called "colour".'),
        ({"recipe": "train", "fields": {}}, "tag", "Tag is needed."),
        ({"recipe": "train", "fields": {"tag": "x", "rows": "lots"}}, "rows", "Rows must be a whole number, like 10."),
        ({"recipe": "train", "fields": {"tag": "x", "rows": "5000"}}, "rows", "Rows must be at most 1000."),
        ({"recipe": "train", "fields": {"tag": "x", "mode": "turbo"}}, "mode", "Mode must be one of: fast, full."),
        ({"recipe": "train", "fields": {"tag": "--force"}}, "tag", "Tag can't start with a dash, so it can't be mistaken for an option."),
        ({"recipe": "train", "fields": {"tag": "x" * 21}}, "tag", "Tag can be at most 20 characters."),
        ({"recipe": "train", "fields": {"tag": "x", "out": "/etc"}}, "out", None),
        ({"recipe": "train", "fields": {"tag": "x"}, "working_dir": "/"}, "working_dir", '"working_dir" isn\'t something you can set here.'),
    ],
)
def test_recipe_errors_per_field(recipe_folder, body, field, message):
    before = len(store.list_jobs())
    errors = _errors(_submit(body))
    assert field in errors
    if message:
        assert errors[field] == message
    assert len(store.list_jobs()) == before  # nothing queued


def test_all_recipe_problems_come_back_together(recipe_folder):
    response = _submit({"recipe": "train", "fields": {"rows": "0", "mode": "x", "tag": ""}})
    assert set(_errors(response)) == {"rows", "mode", "tag"}
    assert response.get_json()["error"] == "Fix these 3 things and try again."


def test_one_problem_summary(recipe_folder):
    assert _submit({"recipe": "nope"}).get_json()["error"] == "Fix this and try again."


# --- Starting from a typed command -------------------------------------------------------------

def test_command_job_with_defaults():
    response = _submit({"command": "echo 'hello there'"})
    assert response.status_code == 201
    job = store.get_job(response.get_json()["job"]["id"])
    assert job["command"] == ["echo", "hello there"]
    assert job["gpus"] == 1 and job["timeout"] == 24 * 3600 and job["cwd"] == HOME
    assert job["max_retries"] == 0 and job["priority"] == 0
    assert job["recipe"] is None and job["recipe_values"] is None


def test_command_job_with_settings(work):
    response = _submit({"command": "python3 train.py --n 5", "gpus": "0", "time_limit": "1h 30m", "working_dir": work})
    job = store.get_job(response.get_json()["job"]["id"])
    assert job["command"] == ["python3", os.path.join(work, "train.py"), "--n", "5"]
    assert (job["gpus"], job["timeout"], job["cwd"]) == (0, 5400, work)


def test_command_is_not_run_through_a_shell():
    response = _submit({"command": "echo a; touch marker && echo $(id)"})
    job = store.get_job(response.get_json()["job"]["id"])
    assert job["command"] == ["echo", "a;", "touch", "marker", "&&", "echo", "$(id)"]


@pytest.mark.parametrize(
    "body, field, message",
    [
        ({"command": ""}, "command", "Type a command to run, like python3 train.py --epochs 5."),
        ({"command": "   "}, "command", "Type a command to run, like python3 train.py --epochs 5."),
        ({"command": 5}, "command", "Type a command to run, like python3 train.py --epochs 5."),
        ({"command": "echo 'oops"}, "command", "The command has a quote that isn't closed. Check its ' and \" marks."),
        ({"command": "echo " + "x" * 10_000}, "command", "The command is longer than 10,000 characters."),
        ({"command": "echo \x00"}, "command", "The command can't contain a NUL character."),
        ({"command": "echo", "gpus": "two"}, "gpus", "GPUs must be a whole number, 0 or more, like 1. Use 0 for jobs that don't need a GPU."),
        ({"command": "echo", "gpus": -1}, "gpus", "GPUs must be a whole number, 0 or more, like 1. Use 0 for jobs that don't need a GPU."),
        ({"command": "echo", "gpus": 1.5}, "gpus", "GPUs must be a whole number, 0 or more, like 1. Use 0 for jobs that don't need a GPU."),
        ({"command": "echo", "gpus": True}, "gpus", "GPUs must be a whole number, 0 or more, like 1. Use 0 for jobs that don't need a GPU."),
        ({"command": "echo", "time_limit": "soon"}, "time_limit", "Time limit must be like 90s, 30m, 2h or 1h 30m, or a number of seconds. Leave it empty for no limit."),
        ({"command": "echo", "time_limit": 0}, "time_limit", "Time limit must be like 90s, 30m, 2h or 1h 30m, or a number of seconds. Leave it empty for no limit."),
        ({"command": "echo", "working_dir": "project"}, "working_dir", f'Working folder must be a full path, like ~/project or {cmdline.EXAMPLE_PROJECT}, not "project".'),
        ({"command": "echo", "working_dir": NO_FOLDER}, "working_dir", f"There's no folder {NO_FOLDER} on this machine."),
        ({"command": "echo", "working_dir": 7}, "working_dir", "Working folder must be a folder, like ~/project."),
        ({"command": "echo", "memory_tag": "big"}, "memory_tag", '"memory_tag" isn\'t something you can set here.'),
        ({"command": "echo", "recipe": "train"}, "recipe", '"recipe" isn\'t something you can set here.'),
    ],
)
def test_command_errors_per_field(body, field, message):
    errors = _errors(_submit(body))
    assert errors[field] == message
    assert store.list_jobs() == []


def test_command_problems_come_back_together():
    errors = _errors(_submit({"command": "", "gpus": "x", "time_limit": "y", "working_dir": "z"}))
    assert set(errors) == {"command", "gpus", "time_limit", "working_dir"}


def test_request_must_be_a_json_object():
    for body in ("not json", "[1, 2]", '"text"'):
        response = _submit(body)
        assert response.status_code == 400
        assert response.get_json()["error"] == "Send the job as JSON: a recipe with its fields, or a command."


def test_queued_job_shows_in_the_list(recipe_folder):
    _submit({"recipe": "train", "fields": {"tag": "x"}})
    listed = _client().get("/api/jobs").get_json()["jobs"]
    assert listed[0]["recipe"] == "train" and listed[0]["recipe_values"]["tag"] == "x"


# --- The shared checks -------------------------------------------------------------------------

@pytest.mark.parametrize("value, result", [(0, 0), ("3", 3), (" 2 ", 2), (4.0, 4)])
def test_check_gpus(value, result):
    assert jobspec.check_gpus(value) == result


@pytest.mark.parametrize("value", [-1, "-1", "x", "1.5", 1.5, True, None, "", "9" * 19])
def test_check_gpus_refuses(value):
    with pytest.raises(ValueError, match="GPUs must be a whole number"):
        jobspec.check_gpus(value)


@pytest.mark.parametrize("value, result", [(None, None), ("", None), ("90", 90), (90, 90), ("30m", 1800), ("2h", 7200)])
def test_check_timeout(value, result):
    assert jobspec.check_timeout(value) == result


def test_check_priority_and_retries():
    assert jobspec.check_priority("-5") == -5
    with pytest.raises(ValueError, match="Priority must be a whole number"):
        jobspec.check_priority("high")
    assert jobspec.check_retries("2") == 2
    with pytest.raises(ValueError, match="Retries must be a whole number, 0 or more"):
        jobspec.check_retries(-1)


def test_check_memory_tag():
    assert jobspec.check_memory_tag(" large ") == "large"
    assert jobspec.check_memory_tag("") is None
    with pytest.raises(ValueError, match="short word"):
        jobspec.check_memory_tag("a\nb")


def test_check_working_dir(tmp_path):
    assert jobspec.check_working_dir("~") == HOME
    assert jobspec.check_working_dir(f"{tmp_path}/./") == str(tmp_path)


def test_parse_command(tmp_path):
    cwd = str(tmp_path)
    assert jobspec.parse_command("train.py", cwd) == ["python3", os.path.join(cwd, "train.py")]
    assert jobspec.parse_command("python3 sub/../train.py -x", cwd) == ["python3", os.path.join(cwd, "train.py"), "-x"]
    full = "C:/abs/train.py" if os.name == "nt" else "/abs/train.py"
    assert jobspec.parse_command(f"python3 {full}", cwd) == ["python3", full]
    assert jobspec.parse_command("echo 'a b' c", cwd) == ["echo", "a b", "c"]


def test_check_job_options_reports_every_field():
    with pytest.raises(jobspec.JobSpecError) as exc:
        jobspec.check_job_options(gpus="x", priority="y", time_limit="z", retries="-1")
    assert [e["field"] for e in exc.value.errors] == ["gpus", "priority", "time_limit", "retries"]


# --- The CLI uses the same checks ------------------------------------------------------------------

def _cli(*args):
    result = CliRunner().invoke(cli_main, list(args))
    return result.exit_code, " ".join(result.output.split())


def test_run_refuses_bad_settings():
    code, output = _cli("run", "--gpus", "-1", "--timeout", "soon", "--no-wait", "echo hi")
    assert code == 1
    assert "GPUs must be a whole number, 0 or more" in output
    assert "Time limit must be like 90s" in output
    assert store.list_jobs() == []


def test_run_accepts_time_limit_text():
    assert _cli("run", "--timeout", "30m", "--no-wait", "echo hi")[0] == 0
    assert store.list_jobs()[0]["timeout"] == 1800


def test_run_keeps_every_word_when_not_quoted():
    # Before, only the first word ran: `ravel run python3 x.py --n 5` ran `python3`.
    assert _cli("run", "--no-wait", "--", "echo", "a b", "--n", "5")[0] == 0
    assert store.list_jobs()[0]["command"] == ["echo", "a b", "--n", "5"]


def test_run_single_string_is_split():
    _cli("run", "--no-wait", "echo 'a b' c")
    assert store.list_jobs()[0]["command"] == ["echo", "a b", "c"]


def test_run_unclosed_quote():
    code, output = _cli("run", "--no-wait", "echo 'oops")
    assert code == 1 and "quote that isn't closed" in output


def test_submit_queues_nothing_if_any_line_is_wrong(tmp_path):
    jobs_file = tmp_path / "jobs.txt"
    jobs_file.write_text("echo one\ngpus=abc -- echo two\nSET COLOUR red\n")
    code, output = _cli("submit", str(jobs_file), "--no-wait")
    assert code == 1
    assert "Nothing was queued" in output
    assert "job 2: gpus=abc: GPUs must be a whole number" in output
    assert "line 3: SET COLOUR isn't a setting" in output
    assert store.list_jobs() == []


def test_submit_still_works(tmp_path):
    jobs_file = tmp_path / "jobs.txt"
    jobs_file.write_text("SET TIMEOUT 2m\nname=a gpus=0 -- echo one\nafter=a retries=2 -- echo two\n")
    assert _cli("submit", str(jobs_file), "--no-wait")[0] == 0
    jobs = sorted(store.list_jobs(), key=lambda j: j["created_at"])
    assert [j["gpus"] for j in jobs] == [0, 1]
    assert [j["timeout"] for j in jobs] == [120, 120]
    assert jobs[1]["max_retries"] == 2


def test_validate_uses_the_same_messages(tmp_path):
    ravelfile = tmp_path / "Ravelfile"
    ravelfile.write_text("SET GPUS -1\nJOB timeout=soon -- echo b\n")
    code, output = _cli("validate", str(ravelfile))
    assert code == 1
    assert "line 1: SET GPUS -1: GPUs must be a whole number" in output
    assert "job 1: timeout=soon: Time limit must be like 90s" in output


def test_example_ravelfile_is_still_valid():
    root = os.path.dirname(os.path.dirname(__file__))
    assert _cli("validate", os.path.join(root, "examples", "Ravelfile"))[0] == 0


def test_retry_keeps_the_recipe(recipe_folder):
    job_id = _submit({"recipe": "train", "fields": {"tag": "x"}}).get_json()["job"]["id"]
    assert store.try_claim_job(job_id, [])
    assert store.set_job_finished(job_id, "failed", 1, "", "")
    assert _cli("retry", job_id, "--no-wait")[0] == 0
    retried = next(j for j in store.list_jobs() if j["id"] != job_id)
    assert retried["recipe"] == "train" and retried["recipe_values"]["tag"] == "x"
