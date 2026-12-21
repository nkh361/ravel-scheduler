import json
import os
import subprocess
import sys

import pytest
from click.testing import CliRunner

from ravel import cmdline, recipes
from ravel.cli import main as cli_main
from ravel.recipes import RecipeValuesError

# Prints the arguments it was given, as JSON: shows exactly what a job receives.
ECHO_ARGS = "import json, sys; print(json.dumps(sys.argv[1:]))"

# Shell-style tricks. Each would only create a marker file in the test's temp
# folder if a shell ever ran it, so a regression is caught without harm.
INJECTIONS = [
    "x; touch {marker}",
    "$(touch {marker})",
    "`touch {marker}`",
    "x && touch {marker}",
    "x || touch {marker}",
    "x | touch {marker}",
    "x > {marker}",
    "'quoted' \"double\" \\back",
    "{rows} {0} {} {{",
    "* ? [a-z] ~",
    "x\u00a0y",  # a non-breaking space is just a character
]


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    recipes._cache.clear()
    return tmp_path


@pytest.fixture
def results(tmp_path):
    path = tmp_path / "results"
    path.mkdir()
    return path


@pytest.fixture
def recipe(tmp_path, results):
    data = {
        "name": "Echo",
        "command": [sys.executable, "-c", ECHO_ARGS, "--rows", "{rows}", "--tag={tag}", "{note}", "--out", "{out}"],
        "working_dir": str(tmp_path),
        "fields": {
            "rows": {"type": "number", "whole": True, "min": 1, "max": 1000, "default": 50},
            "tag": {"type": "text", "max_length": 500, "default": "run"},
            "note": {"type": "text", "max_length": 500},
            "out": {"type": "folder", "within": [str(results)], "default": str(results)},
        },
    }
    return recipes.parse_recipe(json.dumps(data), "echo")  # JSON is YAML


def _fill(recipe, **values):
    values.setdefault("note", "hello")
    return recipes.fill_recipe(recipe, values)


def _errors(recipe, **values):
    with pytest.raises(RecipeValuesError) as exc:
        _fill(recipe, **values)
    return {e["field"]: e["message"] for e in exc.value.errors}


def _run_like_a_job(filled, tmp_path):
    """Run the command the way the daemon does: through ravel's runner, no shell."""
    exit_file = str(tmp_path / "exit")
    result = subprocess.run(
        [sys.executable, "-m", "ravel.runner", exit_file, "--", *filled.command],
        cwd=filled.cwd, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


# --- Filling ---------------------------------------------------------------------------------

def test_values_fill_their_own_arguments(recipe, results):
    filled = _fill(recipe, rows="200", tag="exp 1", note="two words")
    assert filled.command[3:] == ("--rows", "200", "--tag=exp 1", "two words", "--out", str(results))
    assert filled.values == {"rows": 200, "tag": "exp 1", "note": "two words", "out": str(results)}
    assert filled.cwd == recipe.working_dir and filled.gpus == 1 and filled.timeout is None


def test_blank_or_missing_values_take_defaults(recipe):
    filled = _fill(recipe, rows="  ", tag=None)
    assert filled.values["rows"] == 50 and filled.values["tag"] == "run"


def test_field_without_default_is_needed(recipe):
    assert _errors(recipe, note="") == {"note": "Note is needed."}


def test_unknown_field_is_refused(recipe):
    assert _errors(recipe, colour="red") == {"colour": 'This recipe has no field called "colour".'}


def test_every_problem_is_reported_at_once(recipe):
    errors = _errors(recipe, rows="lots", tag="-x", note="", out="/etc")
    assert set(errors) == {"rows", "tag", "note", "out"}


def test_filling_does_not_change_the_recipe(recipe):
    before = recipe.command
    _fill(recipe, note="x")
    assert recipe.command == before


# --- Numbers ---------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, value", [("200", 200), (200, 200), ("200.0", 200), (200.0, 200), (" 7 ", 7), ("1e2", 100)])
def test_whole_numbers(recipe, raw, value):
    assert _fill(recipe, rows=raw).values["rows"] == value


@pytest.mark.parametrize(
    "raw, message",
    [
        ("lots", "Rows must be a whole number, like 50."),
        ("2.5", "Rows must be a whole number, like 50."),
        ("5,000", "Write rows without commas, like 50."),
        ("0x10", "Rows must be a whole number, like 50."),
        ("1_000", "Rows must be a whole number, like 50."),
        ("nan", "Rows must be a whole number, like 50."),
        ("inf", "Rows must be a whole number, like 50."),
        (float("nan"), "Rows must be a whole number, like 50."),
        (True, "Rows must be a whole number, like 50."),
        ([1], "Rows must be a whole number, like 50."),
        ("5; touch marker", "Rows must be a whole number, like 50."),
        ("$(id)", "Rows must be a whole number, like 50."),
        ("0", "Rows must be at least 1."),
        ("-5", "Rows must be at least 1."),
        ("1001", "Rows must be at most 1000."),
        ("9" * 41, "Rows must be a whole number, like 50."),
    ],
)
def test_bad_numbers(recipe, raw, message):
    assert _errors(recipe, rows=raw) == {"rows": message}


def test_decimal_numbers_and_negative_values():
    recipe = recipes.parse_recipe(
        "name: N\ncommand: echo {x}\nfields:\n  x: {type: number, min: -1, max: 1}\n", "n"
    )
    assert recipes.fill_recipe(recipe, {"x": "-0.25"}).command == ("echo", "-0.25")
    assert recipes.fill_recipe(recipe, {"x": ".5"}).command == ("echo", "0.5")
    assert recipes.fill_recipe(recipe, {"x": "1e-3"}).command == ("echo", "0.001")
    with pytest.raises(RecipeValuesError, match="must be a number, like -1"):
        recipes.fill_recipe(recipe, {"x": "half"})


# --- Choices ---------------------------------------------------------------------------------

def test_choices_match_text_or_numbers():
    recipe = recipes.parse_recipe(
        "name: C\ncommand: echo {dim} {mode}\nfields:\n"
        "  dim: {type: choice, choices: [32, 64]}\n  mode: {type: choice, choices: [fast, full]}\n",
        "c",
    )
    assert recipes.fill_recipe(recipe, {"dim": "64", "mode": "full"}).command == ("echo", "64", "full")
    assert recipes.fill_recipe(recipe, {"dim": 32, "mode": " fast "}).values == {"dim": 32, "mode": "fast"}
    with pytest.raises(RecipeValuesError) as exc:
        recipes.fill_recipe(recipe, {"dim": "48", "mode": "fast; touch marker"})
    assert exc.value.errors == [
        {"field": "dim", "message": "Dim must be one of: 32, 64."},
        {"field": "mode", "message": "Mode must be one of: fast, full."},
    ]


# --- Text ------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw, message",
    [
        ("line\nbreak", "can't contain line breaks"),
        ("tab\there", "can't contain line breaks"),
        ("nul\x00byte", "can't contain line breaks"),
        ("escape\x1b[31m", "can't contain line breaks"),
        ("para\u2029graph", "can't contain line breaks"),
        ("--output=/elsewhere", "can't start with a dash"),
        ("-v", "can't start with a dash"),
        ("x" * 501, "at most 500 characters"),
        (["a"], "must be text"),
        (False, "must be text"),
    ],
)
def test_bad_text(recipe, raw, message):
    assert message in _errors(recipe, note=raw)["note"]


def test_dash_inside_text_is_fine(recipe):
    assert _fill(recipe, note="a-b --c").command[6] == "a-b --c"


def test_min_length():
    recipe = recipes.parse_recipe("name: T\ncommand: echo {t}\nfields:\n  t: {type: text, min_length: 3}\n", "t")
    with pytest.raises(RecipeValuesError, match="at least 3 characters"):
        recipes.fill_recipe(recipe, {"t": "ab"})


# --- Folders ---------------------------------------------------------------------------------

def test_folder_inside_within(recipe, results):
    assert _fill(recipe, out=str(results / "run1")).values["out"] == os.path.realpath(results / "run1")
    assert _fill(recipe, out=f"{results}/a/../b").values["out"] == os.path.realpath(results / "b")


@pytest.mark.parametrize(
    "raw",
    ["/etc", "{results}/../../etc", "{results}/../", "{results}-evil", "relative/path", "../results", "~", "{results}/x\ny"],
)
def test_folders_outside_within_are_refused(recipe, results, raw):
    message = _errors(recipe, out=raw.format(results=results))["out"]
    assert "inside" in message or "control characters" in message


def link_folder(link, target):
    """A symlink, or on Windows a junction, which doesn't need admin rights."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target)


def test_symlink_out_of_within_is_refused(recipe, results, tmp_path):
    outside = tmp_path / "secret"
    outside.mkdir()
    link_folder(results / "link", outside)
    assert "must be inside" in _errors(recipe, out=str(results / "link"))["out"]
    assert "must be inside" in _errors(recipe, out=str(results / "link" / "deeper"))["out"]


def test_default_folder_swapped_for_link_outside_is_refused(tmp_path):
    # The default was fine when the recipe was read; then it became a link elsewhere.
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    (tmp_path / "outside").mkdir()
    recipe = recipes.parse_recipe(
        f"name: F\ncommand: echo {{out}}\nfields:\n  out: {{type: folder, within: [{allowed}], default: {allowed}/out}}\n",
        "f",
    )
    link_folder(allowed / "out", tmp_path / "outside")
    with pytest.raises(RecipeValuesError, match="must be inside"):
        recipes.fill_recipe(recipe)


def test_within_folder_that_is_itself_a_link(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link_folder(tmp_path / "data", real)
    recipe = recipes.parse_recipe(
        f"name: F\ncommand: echo {{out}}\nfields:\n  out: {{type: folder, within: [{tmp_path}/data]}}\n", "f"
    )
    filled = recipes.fill_recipe(recipe, {"out": f"{tmp_path}/data/run"})
    assert filled.command[1] == os.path.realpath(real / "run")


def test_folder_must_be_text(recipe):
    assert "must be a folder inside" in _errors(recipe, out=5)["out"]


# --- Injection attempts, run for real ----------------------------------------------------------

@pytest.mark.parametrize("attempt", INJECTIONS)
def test_injection_text_is_passed_literally(recipe, tmp_path, attempt):
    marker = tmp_path / "marker"
    value = attempt.replace("{marker}", str(marker))
    filled = _fill(recipe, tag=value, note=value)
    received = _run_like_a_job(filled, tmp_path)
    assert received[0:2] == ["--rows", "50"]
    assert received[2] == f"--tag={value}"  # exactly one argument, unchanged
    assert received[3] == value
    assert len(received) == 6  # nothing added or split
    assert not marker.exists()


def test_braces_in_a_value_are_not_filled_in(recipe):
    filled = _fill(recipe, note="{rows}", tag="{tag}{note}")
    assert filled.command[5:7] == ("--tag={tag}{note}", "{rows}")


def test_daemon_runs_jobs_without_a_shell():
    import inspect

    from ravel import daemon, runner

    for module in (daemon, runner):
        assert "shell=True" not in inspect.getsource(module)


# --- ravel recipes try -------------------------------------------------------------------------

@pytest.fixture
def installed(_state):
    folder = _state / "recipes"
    folder.mkdir()
    (folder / "hello.yaml").write_text(
        "name: Hello\ncommand: echo {greeting} {times}\nfields:\n"
        "  greeting: {type: text, default: hi}\n  times: {type: number, whole: true, min: 1, max: 3, default: 1}\n"
    )
    (folder / "broken.yaml").write_text("name: Broken\n")
    return folder


def _try(*args):
    result = CliRunner().invoke(cli_main, ["recipes", "try", *args])
    return result.exit_code, " ".join(result.output.split())


def test_try_shows_the_command(installed):
    code, output = _try("hello", "greeting=hello there", "times=2")
    assert code == 0
    assert "✓ Hello would run" in output
    assert cmdline.join(["echo", "hello there", "2"]) in output
    assert "1 'hello there'" in output


def test_try_reports_each_bad_value(installed):
    code, output = _try("hello", "greeting=-x", "times=9")
    assert code == 1
    assert "✗ greeting: Greeting can't start with a dash" in output
    assert "✗ times: Times must be at most 3." in output


def test_try_explains_missing_or_skipped_recipes(installed):
    assert _try("nope") == (1, "There's no recipe called nope. Recipes: hello")
    code, output = _try("broken")
    assert code == 1 and "broken.yaml is skipped: The recipe needs a command." in output
    code, output = _try("hello", "oops")
    assert code == 1 and "name=value" in output
