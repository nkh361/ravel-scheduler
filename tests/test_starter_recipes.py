"""Starter recipes and `ravel recipes init` (D3, #43)."""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from ravel import cmdline, recipes, starter
from ravel.cli import main as cli_main

ROOT = Path(__file__).resolve().parent.parent
IDS = ["feature-pipeline", "feature-report"]


@pytest.fixture(autouse=True)
def state(monkeypatch, tmp_path):
    # A space and an apostrophe in the path must not matter.
    folder = tmp_path / "ravel's state"
    monkeypatch.setenv("RAVEL_STATE_DIR", str(folder))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    recipes._cache.clear()
    return folder


def _init():
    result = CliRunner().invoke(cli_main, ["recipes", "init"])
    return result.exit_code, " ".join(result.output.split())


def _run(recipe_id, **values):
    filled = recipes.fill_recipe(recipes.load_recipes().get(recipe_id), values)
    return subprocess.run(filled.command, cwd=filled.cwd, capture_output=True, text=True, timeout=60)


def test_init_adds_two_recipes_that_load(state):
    code, output = _init()
    assert code == 0 and output.count("Added") == 3 and "New job page" in output
    book = recipes.load_recipes()
    assert sorted(book.recipes) == IDS and not book.problems
    assert sorted(os.listdir(state / "recipes")) == ["feature-pipeline.yaml", "feature-report.yaml"]
    assert os.listdir(state / "examples") == ["feature_pipeline.py"]


def test_together_they_show_every_kind_of_field():
    _init()
    book = recipes.load_recipes()
    assert {f.type for r in book.recipes.values() for f in r.fields} == set(recipes.FIELD_TYPES)
    assert all(f.label != f.name for r in book.recipes.values() for f in r.fields)


def test_feature_pipeline_runs():
    _init()
    result = _run("feature-pipeline", rows="100", dim="32", sleep="0")
    assert result.returncode == 0, result.stderr
    assert "count: 100.0000" in result.stdout


def test_feature_report_saves_a_new_file_every_time(tmp_path):
    _init()
    title = "It's 100% {mine}; \"ok\" $(x)"
    for _ in range(2):
        result = _run("feature-report", title=title)
        assert result.returncode == 0, result.stderr
    reports = list((tmp_path / "home" / "ravel-results").iterdir())
    assert len(reports) == 2
    saved = json.loads(reports[0].read_text(encoding="utf-8"))
    assert saved["title"] == title and saved["metrics"]["count"] == 1000


def test_init_never_changes_existing_files(state):
    _init()
    mine = state / "recipes" / "feature-pipeline.yaml"
    script = state / "examples" / "feature_pipeline.py"
    mine.write_text("name: Mine\ncommand: echo\n")
    script.write_text("# mine")
    (state / "recipes" / "feature-report.yaml").unlink()
    code, output = _init()
    assert code == 0 and output.count("Kept yours") == 2 and output.count("Added") == 1
    assert mine.read_text() == "name: Mine\ncommand: echo\n" and script.read_text() == "# mine"
    code, output = _init()
    assert code == 0 and "Nothing to add" in output


def test_a_yml_with_the_same_id_counts_as_existing(state):
    (state / "recipes").mkdir(parents=True)
    (state / "recipes" / "feature-pipeline.yml").write_text("name: Mine\ncommand: echo\n")
    _init()
    book = recipes.load_recipes()
    assert not book.problems and book.get("feature-pipeline").name == "Mine"


def test_init_says_why_it_cant_write(state):
    state.write_text("a file, not a folder")
    code, output = _init()
    assert code == 1 and "couldn't be added" in output


@pytest.mark.parametrize(
    "python",
    ["/usr/bin/python3", "/opt/my tools/python3", "/opt/it's/python3", "/opt/a: b #c/python3", "/opt/{x}/python3"]
    + ([r"C:\Program Files\Python\python.exe", r"C:\Users\it's me\python.exe"] if cmdline.IS_WINDOWS else []),
)
def test_any_path_to_python_survives(monkeypatch, python):
    monkeypatch.setattr(starter.sys, "executable", python)
    _init()
    book = recipes.load_recipes()
    assert not book.problems
    assert recipes.fill_recipe(book.get("feature-pipeline"), {}).command[:2] == (python, "feature_pipeline.py")


def test_originals_work_as_they_are():
    """Copied by hand, on the default setup."""
    for name in starter.RECIPE_FILES:
        text = (ROOT / "examples" / "recipes" / name).read_text(encoding="utf-8")
        assert starter.WORKING_DIR_LINE in text and f"\n{starter.COMMAND_START}" in text
        assert recipes.parse_recipe(text, name[: -len(".yaml")])


def test_the_guide_shows_the_real_recipe_and_explains_every_field():
    guide = (ROOT / "docs" / "recipes.md").read_text(encoding="utf-8")
    original = (ROOT / "examples" / "recipes" / "feature-pipeline.yaml").read_text(encoding="utf-8")
    assert re.search(r"```yaml\n(.*?)```", guide, re.S).group(1) == original
    recipe = recipes.parse_recipe(original, "feature-pipeline")
    for spec in recipe.fields:
        assert f"**`{spec.name}`: " in guide


def test_empty_recipe_list_points_at_init():
    assert "ravel recipes init" in " ".join(CliRunner().invoke(cli_main, ["recipes", "check"]).output.split())
