import json
import os
import re

import pytest

from ravel import accounts, jobspec, store

PASSWORD = "correct horse battery"
HOME = os.path.expanduser("~")
PIPELINE = """\
name: Feature pipeline
description: Builds features from the raw records.
fields:
  rows:
    type: number
    whole: true
    min: 100
    default: 5000
command: python3 pipeline.py --rows {rows}
gpus: 1
"""
QUICK = """\
name: Quick check
fields: {}
command: echo ok
gpus: 0
time_limit: 10m
"""


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
    (tmp_path / "recipes").mkdir()
    (tmp_path / "recipes" / "pipeline.yaml").write_text(PIPELINE)
    (tmp_path / "recipes" / "quick.yaml").write_text(QUICK)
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
        assert client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": token}).status_code == 302
    token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text)
    client.csrf = token.group(1) if token else None
    return client


def _post(client, path, body):
    return client.post(path, json=body, headers={"X-CSRF-Token": client.csrf})


def _settings(page_text):
    return json.loads(re.search(r"const SETTINGS = (\{.*?\});", page_text).group(1))


# --- The sentence above Run --------------------------------------------------------------

def _spec(**overrides):
    spec = {"command": ["python3", "train.py"], "cwd": HOME, "gpus": 1, "timeout": 86400, "max_retries": 0, "priority": 0}
    spec.update(overrides)
    return spec


@pytest.mark.parametrize(
    "spec, recipe, sentence",
    [
        (_spec(), "Feature pipeline", "Runs Feature pipeline on 1 GPU and stops it after 24 hours if it's still running."),
        (_spec(gpus=0, timeout=600), "Quick check", "Runs Quick check without a GPU and stops it after 10 minutes if it's still running."),
        (_spec(gpus=4, timeout=None), "Big run", "Runs Big run on 4 GPUs, with no time limit."),
        (
            _spec(max_retries=2, priority=3, timeout=5400),
            "Feature pipeline",
            "Runs Feature pipeline on 1 GPU and stops it after 1 hour 30 minutes if it's still running. "
            "If it fails, ravel tries again up to 2 times. Priority 3: it goes ahead of waiting jobs with a lower priority.",
        ),
        (
            _spec(max_retries=1, priority=-1),
            "X",
            "Runs X on 1 GPU and stops it after 24 hours if it's still running. If it fails, ravel tries again up to "
            "1 time. Priority -1: waiting jobs with a higher priority go first.",
        ),
        (_spec(), None, "Runs “python3 train.py” in your home folder on 1 GPU and stops it after 24 hours if it's still running."),
        (
            _spec(cwd=os.path.join(HOME, "project")),
            None,
            f"Runs “python3 train.py” in ~{os.sep}project on 1 GPU and stops it after 24 hours if it's still running.",
        ),
        (
            _spec(cwd="/data/run"),
            None,
            "Runs “python3 train.py” in /data/run on 1 GPU and stops it after 24 hours if it's still running.",
        ),
    ],
)
def test_summary_sentences(spec, recipe, sentence):
    assert jobspec.summarize(spec, recipe) == sentence


def test_long_commands_are_shortened_in_the_summary():
    sentence = jobspec.summarize(_spec(command=["python3", "train.py", "--name", "x" * 200]))
    assert "…”" in sentence
    assert len(re.search(r"“(.*)”", sentence).group(1)) == jobspec.SUMMARY_COMMAND_CHARS


@pytest.mark.parametrize("seconds, text", [(86400, "24 hours"), (3600, "1 hour"), (5400, "1 hour 30 minutes"), (90, "1 minute 30 seconds"), (1, "1 second")])
def test_long_duration(seconds, text):
    assert jobspec.long_duration(seconds) == text


# --- More options -------------------------------------------------------------------------

def test_recipe_jobs_default_to_the_recipe_or_24_hours():
    pipeline = jobspec.recipe_job({"recipe": "pipeline"})
    assert (pipeline["gpus"], pipeline["timeout"], pipeline["max_retries"], pipeline["priority"]) == (1, 86400, 0, 0)
    quick = jobspec.recipe_job({"recipe": "quick"})
    assert (quick["gpus"], quick["timeout"]) == (0, 600)


def test_recipe_jobs_take_every_option():
    spec = jobspec.recipe_job({"recipe": "pipeline", "gpus": "2", "time_limit": "2h", "retries": "3", "priority": "4"})
    assert (spec["gpus"], spec["timeout"], spec["max_retries"], spec["priority"]) == (2, 7200, 3, 4)


def test_an_empty_time_limit_means_none():
    assert jobspec.recipe_job({"recipe": "quick", "time_limit": ""})["timeout"] is None
    assert jobspec.command_job({"command": "echo", "time_limit": ""})["timeout"] is None
    assert jobspec.command_job({"command": "echo"})["timeout"] == 86400


def test_option_errors_come_with_field_errors():
    with pytest.raises(jobspec.JobSpecError) as exc:
        jobspec.recipe_job({"recipe": "pipeline", "fields": {"rows": "5"}, "gpus": "-1", "retries": "lots"})
    assert [e["field"] for e in exc.value.errors] == ["rows", "gpus", "retries"]


# --- POST /api/jobs/check ------------------------------------------------------------------

def test_check_sums_up_without_queueing(team):
    client = _client("maya")
    response = _post(client, "/api/jobs/check", {"recipe": "pipeline", "fields": {"rows": "300"}})
    assert response.status_code == 200
    assert response.get_json() == {
        "ok": True,
        "errors": [],
        "summary": "Runs Feature pipeline on 1 GPU and stops it after 24 hours if it's still running.",
    }
    assert store.list_jobs() == []


def test_check_gives_the_same_errors_run_would(team):
    client = _client("maya")
    body = {"recipe": "pipeline", "fields": {"rows": "5"}, "time_limit": "soon"}
    check = _post(client, "/api/jobs/check", body).get_json()
    run = _post(client, "/api/jobs", body).get_json()
    assert check["ok"] is False and check["summary"] is None
    assert check["errors"] == run["errors"]
    assert [e["field"] for e in check["errors"]] == ["rows", "time_limit"]
    assert store.list_jobs() == []


def test_check_refuses_what_run_would(team):
    response = _post(_client("maya"), "/api/jobs/check", {"command": "echo hi"})
    assert response.status_code == 403
    assert response.get_json()["error"].startswith("Only power users and admins can type their own commands")


def test_run_answers_with_the_summary_too(team):
    response = _post(_client("priya"), "/api/jobs", {"command": "echo hi", "gpus": "0", "retries": "1"})
    assert response.status_code == 201
    data = response.get_json()
    assert data["summary"] == (
        "Runs “echo hi” in your home folder without a GPU and stops it after 24 hours if it's still running. "
        "If it fails, ravel tries again up to 1 time."
    )
    job = store.get_job(data["job"]["id"])
    assert (job["max_retries"], job["timeout"]) == (1, 86400)


# --- Priority limits -----------------------------------------------------------------------

def test_members_can_set_priority_up_to_five(team):
    client = _client("maya")
    assert _post(client, "/api/jobs", {"recipe": "quick", "priority": "5"}).status_code == 201

    response = _post(client, "/api/jobs", {"recipe": "quick", "priority": "6", "gpus": "x"})
    assert response.status_code == 400
    assert response.get_json()["errors"][-1] == {
        "field": "priority",
        "message": "Members can set priority up to 5. Ask a power user or admin if this job needs to go sooner.",
    }
    assert len(store.list_jobs()) == 1


@pytest.mark.parametrize("username", ["priya", "root"])
def test_power_users_and_admins_set_any_priority(team, username):
    response = _post(_client(username), "/api/jobs", {"recipe": "quick", "priority": "50"})
    assert response.status_code == 201
    assert store.get_job(response.get_json()["job"]["id"])["priority"] == 50


def test_a_bad_priority_is_reported_once(team):
    errors = _post(_client("maya"), "/api/jobs/check", {"recipe": "quick", "priority": "high"}).get_json()["errors"]
    assert [e["field"] for e in errors] == ["priority"]


# --- The page ------------------------------------------------------------------------------

def test_members_get_recipes_only_and_a_priority_cap(team):
    page = _client("maya").get("/new")
    assert page.status_code == 200
    assert '<label for="in-gpus">GPUs</label>' in page.text
    assert _settings(page.text) == {
        "can_type_commands": False,
        "max_priority": 5,
        "default_gpus": 1,
        "default_time_limit": 86400,
        "is_admin": False,
        "rerun": None,
    }


def test_power_users_and_admins_get_the_command_tab(team):
    assert _settings(_client("priya").get("/new").text)["can_type_commands"] is True
    settings = _settings(_client("root").get("/new").text)
    assert settings["can_type_commands"] is True and settings["max_priority"] is None and settings["is_admin"] is True


def test_single_user_install_can_do_everything():
    settings = _settings(_client().get("/new").text)
    assert settings["can_type_commands"] is True and settings["max_priority"] is None


def test_rerun_id_reaches_the_page_safely(team):
    page = _client("maya").get("/new?rerun=</script><script>alert(1)</script>")
    assert "<script>alert(1)" not in page.text
    assert _settings(page.text)["rerun"] == "</script><script>alert(1)</script>"


def test_the_page_needs_sign_in(team):
    response = _client().get("/new")
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/login?next=/new")


def test_every_input_has_a_label(team):
    page = _client("root").get("/new").text
    for input_id in re.findall(r'<(?:input|textarea|select)[^>]*\bid="([^"]+)"', page):
        assert f'for="{input_id}"' in page, input_id


def test_the_dashboard_links_to_the_form(team):
    assert 'href="/new"' in _client("maya").get("/").text


# --- Rerun forms carry the options -----------------------------------------------------------

def test_a_rerun_form_sent_back_keeps_retries_and_priority(team):
    client = _client("maya")
    first = _post(client, "/api/jobs", {"recipe": "pipeline", "retries": "2", "priority": "3", "time_limit": "1h"})
    job_id = first.get_json()["job"]["id"]

    form = _post(client, f"/api/jobs/{job_id}/rerun", {}).get_json()["form"]
    assert {k: form[k] for k in ("gpus", "time_limit", "retries", "priority")} == {
        "gpus": 1, "time_limit": "1h", "retries": 2, "priority": 3,
    }
    again = _post(client, "/api/jobs", form)
    assert again.status_code == 201, again.get_json()
    job = store.get_job(again.get_json()["job"]["id"])
    assert (job["max_retries"], job["priority"], job["timeout"]) == (2, 3, 3600)
