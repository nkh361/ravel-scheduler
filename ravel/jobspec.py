"""Checking what a job is asked to be, in one place.

`ravel run`, `ravel submit`, `ravel validate` (Ravelfiles and jobs files) and
the web UI's submit API all check job settings and typed commands here, so a
value that's refused in one is refused in all of them, with the same words.

Problems come back per field, ``{"field": ..., "message": ...}``, so a form
can show each message next to its box.
"""

from __future__ import annotations

import os
import shlex
from typing import Any, Dict, List, Optional

from . import recipes

MAX_COMMAND_CHARS = 10_000

# Field names, as forms and errors use them.
COMMAND = "command"
GPUS = "gpus"
PRIORITY = "priority"
TIMEOUT = "time_limit"
RETRIES = "retries"
MEMORY_TAG = "memory_tag"
WORKING_DIR = "working_dir"

LABELS = {
    COMMAND: "Command",
    GPUS: "GPUs",
    PRIORITY: "Priority",
    TIMEOUT: "Time limit",
    RETRIES: "Retries",
    MEMORY_TAG: "Memory tag",
    WORKING_DIR: "Working folder",
}


class JobSpecError(Exception):
    """Some settings don't work. ``errors`` lists each one, per field."""

    def __init__(self, errors: List[Dict[str, str]]):
        super().__init__("; ".join(e["message"] for e in errors))
        self.errors = errors


def _whole(value: Any) -> Optional[int]:
    """An int from an int or its text, or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("+-").isdigit() and len(text) <= 18:
            return int(text)
    return None


def check_gpus(value: Any) -> int:
    number = _whole(value)
    if number is None or number < 0:
        raise ValueError("GPUs must be a whole number, 0 or more, like 1. Use 0 for jobs that don't need a GPU.")
    return number


def check_priority(value: Any) -> int:
    number = _whole(value)
    if number is None:
        raise ValueError("Priority must be a whole number, like 0 or 10. Higher runs first.")
    return number


def check_timeout(value: Any) -> Optional[int]:
    """Seconds, from a number of seconds or text like 90s, 30m, 2h or 1h 30m. None for no limit."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    try:
        return recipes.parse_time_limit(value)
    except recipes.RecipeError:
        raise ValueError(
            "Time limit must be like 90s, 30m, 2h or 1h 30m, or a number of seconds. Leave it empty for no limit."
        ) from None


def check_retries(value: Any) -> int:
    number = _whole(value)
    if number is None or number < 0:
        raise ValueError("Retries must be a whole number, 0 or more: how many times to try again if the job fails.")
    return number


def check_memory_tag(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or any(not c.isprintable() for c in value):
        raise ValueError("Memory tag must be a short word, like large.")
    return value.strip() or None


def check_working_dir(value: Any) -> str:
    """A folder that exists, as a full path (~ allowed)."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Working folder must be a folder, like ~/project.")
    path = os.path.expanduser(value.strip())
    if not os.path.isabs(path):
        raise ValueError(f"Working folder must be a full path, like ~/project or /data/project, not \"{value}\".")
    if not os.path.isdir(path):
        raise ValueError(f"There's no folder {path} on this machine.")
    return os.path.normpath(path)


def parse_command(text: Any, cwd: str) -> List[str]:
    """Split a typed command into arguments, the way `ravel run` does.

    No shell is involved: pipes and redirects aren't available. A ``.py``
    file on its own, or as the first argument after the program, is made
    a full path from ``cwd`` so the job finds it wherever it runs.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Type a command to run, like python3 train.py --epochs 5.")
    if len(text) > MAX_COMMAND_CHARS:
        raise ValueError(f"The command is longer than {MAX_COMMAND_CHARS:,} characters.")
    if "\x00" in text:
        raise ValueError("The command can't contain a NUL character.")
    text = text.strip()
    if text.endswith(".py") and not any(c.isspace() for c in text):
        return ["python3", os.path.normpath(os.path.join(cwd, os.path.expanduser(text)))]
    try:
        parts = shlex.split(text)
    except ValueError:
        raise ValueError("The command has a quote that isn't closed. Check its ' and \" marks.") from None
    if not parts:
        raise ValueError("Type a command to run, like python3 train.py --epochs 5.")
    if len(parts) >= 2 and parts[1].endswith(".py") and not os.path.isabs(parts[1]):
        parts[1] = os.path.normpath(os.path.join(cwd, parts[1]))
    return parts


_CHECKS = {
    GPUS: check_gpus,
    PRIORITY: check_priority,
    TIMEOUT: check_timeout,
    RETRIES: check_retries,
    MEMORY_TAG: check_memory_tag,
    WORKING_DIR: check_working_dir,
}


def check_job_options(**values: Any) -> Dict[str, Any]:
    """Check each given setting (gpus, priority, time_limit, retries, memory_tag,
    working_dir) and return them cleaned. Raises JobSpecError with every problem."""
    cleaned: Dict[str, Any] = {}
    errors: List[Dict[str, str]] = []
    for name, value in values.items():
        try:
            cleaned[name] = _CHECKS[name](value)
        except ValueError as exc:
            errors.append({"field": name, "message": str(exc)})
    if errors:
        raise JobSpecError(errors)
    return cleaned


def check_setting(name: str, value: Any) -> Any:
    """Check one setting; raises ValueError with the plain reason."""
    return _CHECKS[name](value)


# --- Jobs from the web UI ----------------------------------------------------------------

RECIPE_REQUEST_KEYS = {"recipe", "fields"}
COMMAND_REQUEST_KEYS = {COMMAND, GPUS, TIMEOUT, WORKING_DIR}


def _unknown_keys(request: Dict[str, Any], allowed: set) -> List[Dict[str, str]]:
    return [
        {"field": str(key), "message": f"\"{key}\" isn't something you can set here."}
        for key in request
        if key not in allowed
    ]


def recipe_job(request: Dict[str, Any], book: Optional["recipes.RecipeBook"] = None) -> Dict[str, Any]:
    """The job to queue for ``{"recipe": <id>, "fields": {<name>: <value>}}``.

    Returns keyword arguments for store.add_job (all but the owner). Raises
    JobSpecError with every problem, per field.
    """
    errors = _unknown_keys(request, RECIPE_REQUEST_KEYS)
    recipe_id = request.get("recipe")
    fields = request.get("fields", {})
    if fields is None:
        fields = {}
    if not isinstance(fields, dict):
        errors.append({"field": "fields", "message": "Send the recipe's values as {\"field name\": value}."})
        fields = {}
    if not isinstance(recipe_id, str) or not recipe_id.strip():
        errors.append({"field": "recipe", "message": "Choose a recipe."})
        raise JobSpecError(errors)

    book = book or recipes.load_recipes()
    recipe = book.get(recipe_id.strip())
    if recipe is None:
        skipped = any(os.path.splitext(p.file)[0] == recipe_id for p in book.problems)
        message = (
            f"The {recipe_id} recipe has a mistake in its file, so it can't be used until an admin fixes it."
            if skipped
            else f"There's no recipe called {recipe_id}. It may have been renamed or removed."
        )
        errors.append({"field": "recipe", "message": message})
        raise JobSpecError(errors)

    try:
        filled = recipes.fill_recipe(recipe, fields)
    except recipes.RecipeValuesError as exc:
        errors.extend(exc.errors)
    if errors:
        raise JobSpecError(errors)
    return {
        "command": list(filled.command),
        "gpus": filled.gpus,
        "timeout": filled.timeout,
        "cwd": filled.cwd,
        "recipe": recipe.id,
        "recipe_values": filled.values,
    }


def command_job(request: Dict[str, Any]) -> Dict[str, Any]:
    """The job to queue for a typed command:
    ``{"command": ..., "gpus": 1, "time_limit": "30m", "working_dir": "~/project"}``.

    Only gpus, time limit and working folder can be set; they default to 1 GPU,
    no limit and the home folder. Raises JobSpecError with every problem.
    """
    errors = _unknown_keys(request, COMMAND_REQUEST_KEYS)
    options: Dict[str, Any] = {}
    try:
        options = check_job_options(
            gpus=request.get(GPUS, 1),
            time_limit=request.get(TIMEOUT),
            working_dir=request.get(WORKING_DIR) or "~",
        )
    except JobSpecError as exc:
        errors.extend(exc.errors)
    command: List[str] = []
    try:
        command = parse_command(request.get(COMMAND), options.get(WORKING_DIR) or os.path.expanduser("~"))
    except ValueError as exc:
        errors.append({"field": COMMAND, "message": str(exc)})
    if errors:
        raise JobSpecError(errors)
    return {
        "command": command,
        "gpus": options[GPUS],
        "timeout": options[TIMEOUT],
        "cwd": options[WORKING_DIR],
    }
