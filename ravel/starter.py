"""Starter recipes: working examples for an admin to copy and change.

``ravel recipes init`` puts the recipes from ``examples/recipes/`` in the
recipes folder, and the script they run in ``examples/`` inside ravel's folder.
The recipes are ready to use as they are, except for two things that depend on
the machine, which init fills in: which Python to run, and where the script is.

A file that's already there is never changed.
"""
import os
import sys
import tempfile
from dataclasses import dataclass, field
from typing import List

import yaml

from . import cmdline, recipes, store

SCRIPT = "feature_pipeline.py"
RECIPE_FILES = ("feature-pipeline.yaml", "feature-report.yaml")

# These lines, as the files have them, are what init fills in.
COMMAND_START = "command: python3 "
WORKING_DIR_LINE = "working_dir: ~/.ravel/examples\n"


@dataclass
class Added:
    added: List[str] = field(default_factory=list)  # full paths
    kept: List[str] = field(default_factory=list)  # were already there


def source_dir() -> str:
    """Where the originals are: inside an installed ravel (see pyproject.toml),
    or examples/ when running from a clone."""
    here = os.path.dirname(os.path.abspath(__file__))
    packaged = os.path.join(here, "_starter")
    return packaged if os.path.isdir(packaged) else os.path.join(os.path.dirname(here), "examples")


def examples_dir() -> str:
    return os.path.join(store.state_dir(), "examples")


def init() -> Added:
    """Copy the starter files that aren't there yet. Raises OSError if it can't."""
    done = Added()
    # The script first: a recipe shows up in the web UI as soon as it's there.
    _add(done, os.path.join(examples_dir(), SCRIPT), _read(SCRIPT))
    for name in RECIPE_FILES:
        path = os.path.join(recipes.recipes_dir(), name)
        # feature-pipeline.yml would have the same id, so ravel would skip one of them.
        other = os.path.splitext(path)[0] + ".yml"
        if os.path.lexists(other):
            done.kept.append(other)
        else:
            _add(done, path, recipe_text(name))
    return done


def recipe_text(name: str) -> str:
    """A starter recipe with this machine's Python and folder filled in."""
    lines = []
    for line in _read(os.path.join("recipes", name)).splitlines(keepends=True):
        if line.startswith(COMMAND_START):
            # The Python ravel runs on: it's sure to be there, and the script needs nothing else.
            python = cmdline.quote(sys.executable).replace("{", "{{").replace("}", "}}")
            line = f"command: {_yaml_text(f'{python} {line[len(COMMAND_START):].strip()}')}\n"
        elif line == WORKING_DIR_LINE:
            line = f"working_dir: {_yaml_text(os.path.abspath(examples_dir()))}\n"
        lines.append(line)
    return "".join(lines)


def original(name: str) -> str:
    """A starter recipe as it ships, with nothing about this machine in it."""
    return _read(os.path.join("recipes", name))


def _yaml_text(text: str) -> str:
    """Text as YAML: as it is if that reads back the same, or in single quotes."""
    try:
        if yaml.safe_load(f"x: {text}") == {"x": text}:
            return text
    except yaml.YAMLError:
        pass
    return "'" + text.replace("'", "''") + "'"


def _read(name: str) -> str:
    with open(os.path.join(source_dir(), name), encoding="utf-8") as f:
        return f.read()


def _add(done: Added, path: str, text: str) -> None:
    if os.path.lexists(path):
        done.kept.append(path)
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Written in full, then renamed, so ravel web never reads half a recipe.
    fd, partial = tempfile.mkstemp(prefix=".starter-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(partial, 0o644)  # mkstemp makes it private; other admins may want to read it
        os.replace(partial, path)
    except BaseException:
        os.unlink(partial)
        raise
    done.added.append(path)
