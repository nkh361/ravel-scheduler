import os
import re
import textwrap

import pytest
from click.testing import CliRunner

from ravel import accounts, recipes
from ravel.cli import main as cli_main
from ravel.recipes import RecipeError

PASSWORD = "correct horse battery"
HOME = os.path.expanduser("~")
# A full path needs a drive on Windows.
DATA = "C:/data" if os.name == "nt" else "/data"
ETC = "C:/etc" if os.name == "nt" else "/etc"

FULL = """
name: Feature pipeline
description: Builds features from synthetic records.
command: python examples/feature_pipeline.py --rows {rows} --mode {mode} --tag "{tag}" --out={out}/run.json
working_dir: ~/ravel-scheduler
gpus: 0
time_limit: 1h 30m
fields:
  rows:
    type: number
    whole: true
    min: 100
    max: 1000000
    default: 5000
    help: How many records to generate.
  mode:
    type: choice
    choices: [fast, full]
    default: fast
  tag:
    type: text
    label: Run name
    max_length: 40
  out:
    type: folder
    within: [~/results, DATA_DIR]
    default: ~/results/features
""".replace("DATA_DIR", DATA)


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
    recipes._cache.clear()
    return tmp_path


@pytest.fixture
def folder(_state):
    path = _state / "recipes"
    path.mkdir()
    return path


def _parse(text, recipe_id="r"):
    return recipes.parse_recipe(textwrap.dedent(text), recipe_id)


def _problem(text):
    with pytest.raises(RecipeError) as exc:
        _parse(text)
    return str(exc.value)


# --- A good recipe -----------------------------------------------------------------------

def test_full_recipe_parses():
    recipe = _parse(FULL, "features")
    assert recipe.id == "features"
    assert recipe.name == "Feature pipeline"
    assert recipe.command == (
        "python", "examples/feature_pipeline.py", "--rows", "{rows}", "--mode", "{mode}",
        "--tag", "{tag}", "--out={out}/run.json",
    )
    assert recipe.gpus == 0
    assert recipe.time_limit == 5400
    assert recipe.working_dir == os.path.join(HOME, "ravel-scheduler")
    assert [f.name for f in recipe.fields] == ["rows", "mode", "tag", "out"]  # file order kept

    rows, mode, tag, out = recipe.fields
    assert (rows.type, rows.min, rows.max, rows.whole, rows.default) == ("number", 100, 1000000, True, 5000)
    assert rows.label == "Rows" and rows.help == "How many records to generate."
    assert mode.choices == ("fast", "full") and mode.default == "fast"
    assert tag.label == "Run name" and tag.required and tag.max_length == 40
    assert out.within == (os.path.join(HOME, "results"), os.path.normpath(DATA))
    assert out.default == os.path.join(HOME, "results", "features")
    assert not rows.required


def test_minimal_recipe_uses_safe_defaults():
    recipe = _parse("name: Hello\ncommand: echo hello\n")
    assert recipe.fields == ()
    assert recipe.gpus == 1
    assert recipe.time_limit is None
    assert recipe.working_dir == HOME
    assert recipe.description == ""


def test_command_as_a_list_keeps_each_item_one_argument():
    recipe = _parse("""
        name: L
        command: [python, "my script.py", "{n}", 3]
        fields:
          n: {type: number}
    """)
    assert recipe.command == ("python", "my script.py", "{n}", "3")


def test_double_braces_are_literal():
    recipe = _parse('name: B\ncommand: echo "{{not a field}}"\n')
    assert recipe.command == ("echo", "{{not a field}}")


def test_to_dict_for_the_web_ui():
    data = _parse(FULL, "features").to_dict()
    assert data["id"] == "features"
    assert data["command"].startswith("python examples/feature_pipeline.py --rows {rows}")
    assert data["fields"][0] == {
        "name": "rows", "type": "number", "label": "Rows", "help": "How many records to generate.",
        "required": False, "default": 5000, "min": 100, "max": 1000000, "whole": True,
    }
    assert data["fields"][2]["required"] is True and "default" not in data["fields"][2]


@pytest.mark.parametrize(
    "value, seconds",
    [(90, 90), ("90s", 90), ("30m", 1800), ("2h", 7200), ("1h 30m", 5400), ("1d", 86400), ("1H30M", 5400), (None, None)],
)
def test_time_limits(value, seconds):
    assert recipes.parse_time_limit(value) == seconds


@pytest.mark.parametrize("value", ["soon", "", "30 minutes", 0, "0m", -5, True, 1.5])
def test_bad_time_limits(value):
    with pytest.raises(RecipeError):
        recipes.parse_time_limit(value)


# --- Mistakes, each with a plain reason -------------------------------------------------------

@pytest.mark.parametrize(
    "text, message",
    [
        ("- just\n- a list\n", "set of `key: value` lines"),
        ("command: echo\n", "needs a name"),
        ("name: X\n", "needs a command"),
        ("name: X\ncommand: ''\n", "needs a command"),
        ("name: X\ncommand: echo\nfileds: {}\n", 'unknown setting "fileds"'),
        ("name: X\ncommand: echo\nname: Y\n", 'Line 3: "name" appears twice'),
        ("name: X\n  command: [\n", "Line 2: The file isn't valid YAML"),
        ("name: Yes\ncommand: echo\n", "read as true/false"),
        ("name: X\ncommand: echo 'unclosed\n", "quote that isn't closed"),
        ("name: X\ncommand: {a: b}\n", "one line of text, or a list"),
        ("name: X\ncommand: echo\ngpus: -1\n", "gpus must be a whole number"),
        ("name: X\ncommand: echo\ngpus: two\n", "gpus must be a whole number"),
        ("name: X\ncommand: echo\nworking_dir: scratch\n", "must be a full path"),
        ("name: X\ncommand: echo {nope}\n", 'no field called "nope"'),
        ("name: X\ncommand: '{prog} run'\nfields:\n  prog: {type: text}\n", "first word must be the program"),
        ("name: X\ncommand: echo {a.__class__}\nfields:\n  a: {type: text}\n", "can only be a field name"),
        ("name: X\ncommand: echo {a!r}\nfields:\n  a: {type: text}\n", "can only be a field name"),
        ("name: X\ncommand: echo {a:>10}\nfields:\n  a: {type: text}\n", "can only be a field name"),
        ("name: X\ncommand: echo {0}\n", "can only be a field name"),
        ("name: X\ncommand: echo {}\n", "can only be a field name"),
        ("name: X\ncommand: 'echo {oops'\n", "unmatched"),
        ("name: X\ncommand: echo\nfields:\n  a: {type: text}\n", '"a" isn\'t used in the command'),
        ("name: X\ncommand: echo\nfields: [a, b]\n", "list each field by name"),
    ],
)
def test_recipe_mistakes(text, message):
    assert message in _problem(text)


def _field_problem(spec, command="echo {f}"):
    return _problem(f"name: X\ncommand: {command}\nfields:\n  f: {spec}\n")


@pytest.mark.parametrize(
    "spec, message",
    [
        ("{}", "needs a type"),
        ("{type: date}", "needs a type: one of text, number, choice, folder"),
        ("plain", "settings indented below it"),
        ("{type: text, choices: [a]}", 'unknown setting "choices"'),
        ("{type: number, min: 10, max: 5}", "min (10) bigger than max (5)"),
        ("{type: number, min: low}", "min for the field \"f\" must be a number"),
        ("{type: number, default: lots}", "must be a number"),
        ("{type: number, default: 2.5, whole: true}", "must be a whole number"),
        ("{type: number, default: 50, max: 10}", "outside its min and max"),
        ("{type: number, whole: maybe}", "true or false"),
        ("{type: text, max_length: -1}", "0 or more"),
        ("{type: text, min_length: 5, max_length: 2}", "min_length bigger than max_length"),
        ("{type: text, default: [a]}", "must be text"),
        ("{type: text, default: no}", "read as true/false"),
        ("{type: text, max_length: 3, default: toolong}", "length limits"),
        ("{type: choice}", "needs choices"),
        ("{type: choice, choices: []}", "needs choices"),
        ("{type: choice, choices: [yes, no]}", 'put them in quotes, like "yes"'),
        ("{type: choice, choices: [a, a]}", "same choice twice"),
        ("{type: choice, choices: [[a]]}", "word or number"),
        ("{type: choice, choices: [a, b], default: c}", "isn't one of its choices"),
        ("{type: folder}", "needs within"),
        ("{type: folder, within: []}", "needs within"),
        ("{type: folder, within: [data]}", "must be a full path"),
        (f"{{type: folder, within: [{DATA}], default: {ETC}}}", "isn't inside any folder in within"),
        (f"{{type: folder, within: [{DATA}], default: {DATA}/../etc}}", "isn't inside any folder in within"),
        (f"{{type: folder, within: [{DATA}], default: {DATA}base}}", "isn't inside any folder in within"),
    ],
)
def test_field_mistakes(spec, message):
    assert message in _field_problem(spec)


def test_bad_field_name():
    assert "can't be a field name" in _problem("name: X\ncommand: echo {f}\nfields:\n  my-field: {type: text}\n")


def test_quoted_yes_no_choices_work():
    recipe = _parse('name: X\ncommand: echo {f}\nfields:\n  f: {type: choice, choices: ["yes", "no"], default: "no"}\n')
    assert recipe.fields[0].choices == ("yes", "no")


def test_folder_within_accepts_one_path_and_default_inside():
    recipe = _parse(
        "name: X\ncommand: echo {f}\nfields:\n"
        f"  f: {{type: folder, within: {DATA}, default: {DATA}/a/../b}}\n"
    )
    assert recipe.fields[0].within == (os.path.normpath(DATA),)
    assert recipe.fields[0].default == os.path.normpath(f"{DATA}/b")


# --- The recipes folder --------------------------------------------------------------------------

def test_no_folder_means_no_recipes():
    book = recipes.load_recipes()
    assert book.recipes == {} and book.problems == []


def test_folder_loads_good_and_reports_bad(folder):
    (folder / "features.yaml").write_text(FULL)
    (folder / "hello.yml").write_text("name: Hello\ncommand: echo hi\n")
    (folder / "broken.yaml").write_text("name: Broken\n")
    (folder / "README.md").write_text("notes")
    (folder / "features.yaml~").write_text("backup")
    (folder / ".hidden.yaml").write_text("x")
    book = recipes.load_recipes()
    assert sorted(book.recipes) == ["features", "hello"]
    assert [(p.file, p.message) for p in book.problems] == [("broken.yaml", "The recipe needs a command.")]
    assert str(book.problems[0]) == "broken.yaml: The recipe needs a command."


def test_file_name_must_make_a_good_id(folder):
    (folder / "My Recipe.yaml").write_text("name: X\ncommand: echo\n")
    assert "lowercase letters" in recipes.load_recipes().problems[0].message


def test_same_id_in_yaml_and_yml(folder):
    (folder / "train.yaml").write_text("name: A\ncommand: echo\n")
    (folder / "train.yml").write_text("name: B\ncommand: echo\n")
    book = recipes.load_recipes()
    assert book.get("train").name == "A"
    assert book.problems[0].file == "train.yml"
    assert "already uses the id" in book.problems[0].message


def test_big_or_binary_files_are_refused(folder):
    (folder / "big.yaml").write_text("name: X\ncommand: echo\n# " + "x" * recipes.MAX_RECIPE_BYTES)
    (folder / "binary.yaml").write_bytes(b"name: \xff\xfe\n")
    messages = {p.file: p.message for p in recipes.load_recipes().problems}
    assert "bigger than 64 KiB" in messages["big.yaml"]
    assert "isn't UTF-8" in messages["binary.yaml"]


def test_yaml_cannot_build_python_objects(folder):
    (folder / "evil.yaml").write_text("name: !!python/object/apply:os.system [echo hacked]\ncommand: echo\n")
    assert "isn't valid YAML" in recipes.load_recipes().problems[0].message


def test_changes_are_picked_up_without_restart(folder):
    path = folder / "train.yaml"
    path.write_text("name: Train\ncommand: echo\n")
    assert recipes.load_recipes().get("train").name == "Train"

    path.write_text("name: Train v2\ncommand: echo {x}\n")  # now broken
    book = recipes.load_recipes()
    assert book.get("train") is None and "no field called" in book.problems[0].message

    path.write_text("name: Train v3\ncommand: echo\n")  # fixed again
    assert recipes.load_recipes().get("train").name == "Train v3"

    path.unlink()
    assert recipes.load_recipes().recipes == {}


def test_unchanged_files_are_not_parsed_again(folder, monkeypatch):
    (folder / "train.yaml").write_text("name: Train\ncommand: echo\n")
    recipes.load_recipes()
    monkeypatch.setattr(recipes, "parse_recipe", lambda *a, **k: pytest.fail("parsed again"))
    assert recipes.load_recipes().get("train").name == "Train"


# --- ravel recipes check -----------------------------------------------------------------------

def _check(*args):
    """Run `ravel recipes check`; output with rich's line wrapping undone."""
    result = CliRunner().invoke(cli_main, ["recipes", "check", *args])
    return result.exit_code, " ".join(result.output.split())


def test_check_with_no_recipes():
    code, output = _check()
    assert code == 0
    assert "No recipes yet" in output


def test_check_lists_recipes_and_problems(folder):
    (folder / "features.yaml").write_text(FULL)
    (folder / "broken.yaml").write_text("name: X\ncommand: echo\nfields:\n  f: {type: choice, choices: [a]}\n")
    code, output = _check()
    assert code == 1
    assert "✓ features Feature pipeline (4 fields)" in output
    assert '✗ broken.yaml: The field "f" isn\'t used in the command' in output
    assert "1 recipe file skipped" in output


def test_check_all_good(folder):
    (folder / "features.yaml").write_text(FULL)
    code, output = _check()
    assert code == 0
    assert "are fine" in output


def test_check_one_file_before_installing_it(tmp_path):
    good = tmp_path / "draft.yaml"
    good.write_text(FULL)
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: X\ncommand: echo {y}\n")
    assert _check(str(good))[0] == 0
    code, output = _check(str(bad))
    assert code == 1
    assert 'no field called "y"' in output


def test_check_output_keeps_square_brackets(folder):
    (folder / "r.yaml").write_text("name: X\ncommand: echo {f}\nfields:\n  f: {type: folder}\n")
    assert f"[{os.path.normpath(DATA)}, ~/results]" in _check()[1]


# --- The web UI ---------------------------------------------------------------------------------

def _client(username=None):
    from ravel_web.app import create_app

    client = create_app().test_client()
    if username:
        page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": token})
    return client


@pytest.fixture
def web_recipes(folder):
    (folder / "features.yaml").write_text(FULL)
    (folder / "broken.yaml").write_text("name: Broken\n")


def test_admin_sees_recipes_and_problems(web_recipes, folder):
    accounts.create_admin("root", PASSWORD)
    data = _client("root").get("/api/recipes").get_json()
    assert [r["id"] for r in data["recipes"]] == ["features"]
    assert data["problems"] == [{"file": "broken.yaml", "message": "The recipe needs a command."}]
    assert data["directory"] == str(folder)


@pytest.mark.parametrize("role", [accounts.MEMBER, accounts.POWER_USER])
def test_others_see_only_working_recipes(web_recipes, role):
    accounts.create_admin("root", PASSWORD)
    accounts.accept_link(accounts.invite_user("maya", role), PASSWORD, PASSWORD)
    data = _client("maya").get("/api/recipes").get_json()
    assert [r["id"] for r in data["recipes"]] == ["features"]
    assert "problems" not in data and "directory" not in data


def test_single_user_install_sees_problems(web_recipes):
    assert len(_client().get("/api/recipes").get_json()["problems"]) == 1


def test_recipes_need_sign_in(web_recipes):
    accounts.create_admin("root", PASSWORD)
    assert _client().get("/api/recipes").status_code == 401


def test_web_picks_up_new_recipes_without_restart(folder):
    client = _client()
    assert client.get("/api/recipes").get_json()["recipes"] == []
    (folder / "hello.yaml").write_text("name: Hello\ncommand: echo hi\n")
    assert client.get("/api/recipes").get_json()["recipes"][0]["name"] == "Hello"


def test_dashboard_has_recipe_problem_notice():
    page = _client().get("/").text
    assert 'id="recipe-problems"' in page
    assert "innerHTML" not in page  # messages quote the file, so they go in as text
