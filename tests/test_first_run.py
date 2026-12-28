"""First run and empty states (C5, #39)."""
import html
import json
import re
import subprocess

import pytest

from ravel import accounts, actions, joblist, recipes, store
from ravel_web.app import create_app

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
    recipes._cache.clear()
    return tmp_path


@pytest.fixture
def team():
    accounts.create_admin("root", PASSWORD)
    for name, role in (("maya", accounts.MEMBER), ("priya", accounts.POWER_USER)):
        accounts.accept_link(accounts.invite_user(name, role), PASSWORD, PASSWORD)


def _client(username=None):
    client = create_app().test_client()
    if username:
        token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
        client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": token})
    return client


# --- The sample recipe ------------------------------------------------------------------

def test_sample_recipe_works_as_shown(_state):
    page = _client().get("/new").text
    sample = html.unescape(re.search(r'<pre id="sample-recipe"[^>]*>(.*?)</pre>', page, re.S).group(1))
    assert sample == recipes.SAMPLE_RECIPE
    (_state / "recipes").mkdir()
    (_state / "recipes" / "hello.yaml").write_text(sample)

    book = recipes.load_recipes()
    assert book.problems == [] or book.problems == ()
    filled = recipes.fill_recipe(book.get("hello"), {"who": """'); print("x"""})
    result = subprocess.run(filled.command, capture_output=True, text=True)
    assert result.stdout.strip() == """Hello, '); print("x"""  # the value is text, never code


# --- Who sees what with no recipes -----------------------------------------------------------

@pytest.mark.parametrize("path", ["/", "/new"])
def test_admins_see_how_to_add_a_recipe(team, path):
    page = _client("root").get(path).text
    assert "Add your first recipe" in page
    assert html.escape(recipes.recipes_dir()) in page


@pytest.mark.parametrize("path", ["/", "/new"])
@pytest.mark.parametrize("username", ["maya", "priya"])
def test_everyone_else_is_told_to_ask(team, path, username):
    page = _client(username).get(path).text
    assert "Ask your admin to add a recipe" in page
    assert "Add your first recipe" not in page
    assert recipes.recipes_dir() not in page and html.escape(recipes.recipes_dir()) not in page


def test_single_user_install_gets_the_steps():
    assert "Add your first recipe" in _client().get("/").text


# --- First visit -------------------------------------------------------------------------------

def _first_visit(username, who):
    return _client(username).get(f"/api/jobs?who={who}").get_json()["first_visit"]


def test_first_visit_is_per_person(team):
    assert _first_visit("maya", "mine") and _first_visit("maya", "everyone")
    store.add_job(["echo"], gpus=0, owner="root")
    assert _first_visit("maya", "mine")
    assert not _first_visit("maya", "everyone")
    store.add_job(["echo"], gpus=0, owner="maya")
    assert not _first_visit("maya", "mine")


def test_removing_every_job_is_not_a_first_visit(team):
    job_id = store.add_job(["echo"], gpus=0, owner="maya")
    store.try_claim_job(job_id, [])
    store.set_job_finished(job_id, "done", 0, "", "")
    actions.remove(job_id, "maya")
    assert not _first_visit("maya", "mine")


def test_every_filter_says_what_would_be_there(team):
    page = _client("root").get("/").text
    block = re.search(r"const EMPTY = \{(.*?)\n      \};", page, re.S).group(1)
    assert set(re.findall(r"^\s+(\w+): \[", block, re.M)) == {"all", *joblist.FILTERS, joblist.REMOVED}
    assert block.count("show here") == len(joblist.FILTERS) + 2


def test_settings_say_who_can_type_commands(team):
    for username, can in (("maya", False), ("priya", True), ("root", True)):
        settings = json.loads(re.search(r"const SETTINGS = (.*);", _client(username).get("/").text).group(1))
        assert settings["can_type_commands"] is can
