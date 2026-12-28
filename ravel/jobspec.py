"""Checking what a job is asked to be, in one place.

`ravel run`, `ravel submit`, `ravel validate` (Ravelfiles and jobs files) and
the web UI's submit API all check job settings and typed commands here, so a
value that's refused in one is refused in all of them, with the same words.

Problems come back per field, ``{"field": ..., "message": ...}``, so a form
can show each message next to its box.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from . import cmdline, recipes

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


MAX_PRIORITY = 1_000_000
MAX_RETRIES = 1000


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
    if number > recipes.MAX_GPUS:
        raise ValueError(f"GPUs can be at most {recipes.MAX_GPUS:,}.")
    return number


def check_priority(value: Any) -> int:
    number = _whole(value)
    if number is None:
        raise ValueError("Priority must be a whole number, like 0 or 10. Higher runs first.")
    if abs(number) > MAX_PRIORITY:
        raise ValueError(f"Priority must be between -{MAX_PRIORITY:,} and {MAX_PRIORITY:,}.")
    return number


def check_timeout(value: Any) -> Optional[int]:
    """Seconds, from a number of seconds or text like 90s, 30m, 2h or 1h 30m. None for no limit."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, str) and value.strip().isdigit() and len(value.strip()) <= 18:
        value = int(value.strip())
    try:
        return recipes.parse_time_limit(value)
    except recipes.RecipeError as exc:
        if str(exc) == recipes.TIME_LIMIT_TOO_LONG:
            raise ValueError(
                f"Time limit can be at most {recipes.MAX_TIME_LIMIT_DAYS:,} days. Leave it empty for no limit."
            ) from None
        raise ValueError(
            "Time limit must be like 90s, 30m, 2h or 1h 30m, or a number of seconds. Leave it empty for no limit."
        ) from None


def check_retries(value: Any) -> int:
    number = _whole(value)
    if number is None or number < 0:
        raise ValueError("Retries must be a whole number, 0 or more: how many times to try again if the job fails.")
    if number > MAX_RETRIES:
        raise ValueError(f"Retries can be at most {MAX_RETRIES:,}.")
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
    if not cmdline.is_full_path(path):
        raise ValueError(
            f"Working folder must be a full path, like ~/project or {cmdline.EXAMPLE_PROJECT}, not \"{value}\"."
        )
    if not os.path.isdir(path):
        raise ValueError(f"There's no folder {path} on this machine.")
    return os.path.normpath(path)


def parse_command(text: Any, cwd: str) -> List[str]:
    """Split a typed command into arguments, the way `ravel run` does.

    No shell is involved: pipes and redirects aren't available. On Windows,
    backslashes are kept as typed (see cmdline.py). A ``.py``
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
        parts = cmdline.split(text)
    except ValueError:
        raise ValueError("The command has a quote that isn't closed. Check its ' and \" marks.") from None
    if not parts:
        raise ValueError("Type a command to run, like python3 train.py --epochs 5.")
    if len(parts) >= 2 and parts[1].endswith(".py") and not cmdline.is_full_path(parts[1]):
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

# A web job stops after this long unless its recipe or the form says otherwise:
# a forgotten job shouldn't hold GPUs for good. An empty time limit means none.
DEFAULT_TIME_LIMIT = 24 * 3600
OPTION_KEYS = {GPUS, TIMEOUT, RETRIES, PRIORITY}
RECIPE_REQUEST_KEYS = {"recipe", "fields"} | OPTION_KEYS
COMMAND_REQUEST_KEYS = {COMMAND, WORKING_DIR} | OPTION_KEYS


def _unknown_keys(request: Dict[str, Any], allowed: set) -> List[Dict[str, str]]:
    return [
        {"field": str(key), "message": f"\"{key}\" isn't something you can set here."}
        for key in request
        if key not in allowed
    ]


def _options(request: Dict[str, Any], gpus: int, time_limit: Optional[int], errors: List[Dict[str, str]]) -> Dict[str, Any]:
    """The "More options" settings: GPUs, time limit, retries and priority.

    A setting left out takes its default (``gpus``, ``time_limit``, no retries,
    priority 0); a time limit sent empty means no limit.
    """
    try:
        return check_job_options(
            gpus=request.get(GPUS, gpus),
            time_limit=request[TIMEOUT] if TIMEOUT in request else time_limit,
            retries=request.get(RETRIES, 0),
            priority=request.get(PRIORITY, 0),
        )
    except JobSpecError as exc:
        errors.extend(exc.errors)
        return {}


def _add_job_options(options: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "gpus": options[GPUS],
        "timeout": options[TIMEOUT],
        "max_retries": options[RETRIES],
        "priority": options[PRIORITY],
    }


def recipe_job(request: Dict[str, Any], book: Optional["recipes.RecipeBook"] = None) -> Dict[str, Any]:
    """The job to queue for ``{"recipe": <id>, "fields": {<name>: <value>}}``,
    with optional ``gpus``, ``time_limit``, ``retries`` and ``priority``.

    GPUs and time limit default to the recipe's (24 hours if it sets none).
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

    filled = None
    try:
        filled = recipes.fill_recipe(recipe, fields)
    except recipes.RecipeValuesError as exc:
        errors.extend(exc.errors)
    options = _options(request, recipe.gpus, recipe.time_limit or DEFAULT_TIME_LIMIT, errors)
    if errors:
        raise JobSpecError(errors)
    return {
        "command": list(filled.command),
        "cwd": filled.cwd,
        "recipe": recipe.id,
        "recipe_values": filled.values,
        **_add_job_options(options),
    }


def command_job(request: Dict[str, Any]) -> Dict[str, Any]:
    """The job to queue for a typed command: ``{"command": ..., "working_dir":
    "~/project"}`` with optional ``gpus``, ``time_limit``, ``retries`` and
    ``priority``.

    Defaults: the home folder, 1 GPU, 24 hours, no retries, priority 0.
    Raises JobSpecError with every problem.
    """
    errors = _unknown_keys(request, COMMAND_REQUEST_KEYS)
    options = _options(request, 1, DEFAULT_TIME_LIMIT, errors)
    cwd = None
    try:
        cwd = check_working_dir(request.get(WORKING_DIR) or "~")
    except ValueError as exc:
        errors.append({"field": WORKING_DIR, "message": str(exc)})
    command: List[str] = []
    try:
        command = parse_command(request.get(COMMAND), cwd or os.path.expanduser("~"))
    except ValueError as exc:
        errors.append({"field": COMMAND, "message": str(exc)})
    if errors:
        raise JobSpecError(errors)
    return {"command": command, "cwd": cwd, **_add_job_options(options)}


# --- The sentence above Run ----------------------------------------------------------------

SUMMARY_COMMAND_CHARS = 60


def summarize(spec: Dict[str, Any], recipe_name: Optional[str] = None) -> str:
    """One sentence that sums a job up before it's run, from recipe_job or
    command_job's result, e.g. "Runs Feature pipeline on 1 GPU and stops it
    after 24 hours if it's still running."
    """
    if recipe_name:
        what = recipe_name
    else:
        text = cmdline.join(spec["command"])
        if len(text) > SUMMARY_COMMAND_CHARS:
            text = text[: SUMMARY_COMMAND_CHARS - 1] + "…"
        what = f"“{text}” in {_home_short(spec.get('cwd'))}"
    gpus = spec.get("gpus", 1)
    where = "without a GPU" if gpus == 0 else f"on {gpus} GPU{'s' if gpus != 1 else ''}"
    timeout = spec.get("timeout")
    if timeout:
        sentence = f"Runs {what} {where} and stops it after {long_duration(timeout)} if it's still running."
    else:
        sentence = f"Runs {what} {where}, with no time limit."
    retries = spec.get("max_retries") or 0
    if retries:
        sentence += f" If it fails, ravel tries again up to {retries} time{'s' if retries != 1 else ''}."
    priority = spec.get("priority") or 0
    if priority > 0:
        sentence += f" Priority {priority}: it goes ahead of waiting jobs with a lower priority."
    elif priority < 0:
        sentence += f" Priority {priority}: waiting jobs with a higher priority go first."
    return sentence


def long_duration(seconds: int) -> str:
    """86400 → "24 hours", 5400 → "1 hour 30 minutes", 90 → "1 minute 30 seconds"."""
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    parts = [
        f"{n} {unit}{'s' if n != 1 else ''}"
        for n, unit in ((hours, "hour"), (minutes, "minute"), (secs, "second"))
        if n
    ]
    return " ".join(parts) or "0 seconds"


def _home_short(path: Optional[str]) -> str:
    if not path:
        return "your home folder"
    home = os.path.expanduser("~")
    # normcase: Windows ignores case in paths, and accepts / as well as \.
    if os.path.normcase(path) == os.path.normcase(home):
        return "your home folder"
    if os.path.normcase(path).startswith(os.path.normcase(home + os.sep)):
        return "~" + path[len(home):]
    return path
