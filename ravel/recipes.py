"""Recipes: admin-written files that turn a command into a simple form.

Each recipe is a YAML file in ``~/.ravel/recipes/`` (``<id>.yaml`` or
``<id>.yml``)::

    name: Feature pipeline
    description: Builds features from synthetic records.
    command: python examples/feature_pipeline.py --rows {rows} --mode {mode}
    working_dir: ~/ravel-scheduler
    gpus: 0
    time_limit: 30m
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

The directory is read again whenever recipes are asked for, so edits show up
without restarting `ravel web`. A file with a mistake is skipped, and the
reason is reported to admins and by `ravel recipes check`; the other recipes
keep working.

fill_recipe() turns a recipe and an actor's values into the argument list a
job runs. It is the only way form values reach a command, and it is built so
the form can't be used to run something else:

- The command was split into arguments when the file was read; a value is
  pasted into its own argument and can never add, remove or split one.
- Jobs run without a shell, so ; | && $(...) and backticks mean nothing.
- Every value is checked against its field: numbers must be numbers in range,
  choices one of the listed ones, text free of control characters and not
  starting with a dash (so it can't pose as an option like --delete), and
  folders inside the folders the recipe allows, after following symlinks
  and "..".
"""

from __future__ import annotations

import os
import re
import string
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import yaml

from . import cmdline, store

# A first recipe to copy, shown when there are none. The name goes to the
# program as its own argument, not into the code, which is how recipes stay safe.
SAMPLE_RECIPE = f"""\
name: Say hello
description: Prints a greeting. Takes a second and needs no GPU.
command: {"python" if cmdline.IS_WINDOWS else "python3"} -c "import sys; print('Hello,', sys.argv[1])" {{who}}
gpus: 0
time_limit: 1m
fields:
  who:
    type: text
    label: Who to greet
    default: world
"""

CANT_READ_FILE = "ravel can't read this file. Check that ravel is allowed to open it."

# Far beyond real use; bigger numbers don't fit in the database or in dates.
MAX_GPUS = 1000
MAX_TIME_LIMIT_DAYS = 3650
TIME_LIMIT_TOO_LONG = f"time_limit can be at most {MAX_TIME_LIMIT_DAYS:,} days. Leave it out for no limit."

RECIPE_EXTENSIONS = (".yaml", ".yml")
MAX_RECIPE_BYTES = 64 * 1024
DEFAULT_GPUS = 1
DEFAULT_TEXT_MAX_LENGTH = 200

TEXT, NUMBER, CHOICE, FOLDER = "text", "number", "choice", "folder"
FIELD_TYPES = (TEXT, NUMBER, CHOICE, FOLDER)

RECIPE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
FIELD_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
TIME_LIMIT_PATTERN = re.compile(
    r"^(?:(?P<d>\d+)\s*d)?\s*(?:(?P<h>\d+)\s*h)?\s*(?:(?P<m>\d+)\s*m)?\s*(?:(?P<s>\d+)\s*s)?$"
)

RECIPE_KEYS = {"name", "description", "command", "working_dir", "gpus", "time_limit", "fields"}
COMMON_FIELD_KEYS = {"type", "label", "help", "default"}
FIELD_KEYS = {
    TEXT: COMMON_FIELD_KEYS | {"min_length", "max_length"},
    NUMBER: COMMON_FIELD_KEYS | {"min", "max", "whole"},
    CHOICE: COMMON_FIELD_KEYS | {"choices"},
    FOLDER: COMMON_FIELD_KEYS | {"within"},
}

YAML_BOOLEAN_HINT = (
    "YAML reads yes, no, on, off, true and false as true/false; "
    "put them in quotes, like \"yes\", to use them as words"
)


class RecipeError(Exception):
    """A mistake in a recipe file, in words its author can act on."""


@dataclass(frozen=True)
class Field:
    name: str
    type: str
    label: str
    help: str = ""
    default: Any = None
    has_default: bool = False
    min: Optional[float] = None
    max: Optional[float] = None
    whole: bool = False
    min_length: int = 0
    max_length: int = DEFAULT_TEXT_MAX_LENGTH
    choices: Tuple[Any, ...] = ()
    within: Tuple[str, ...] = ()

    @property
    def required(self) -> bool:
        """A field without a default must be filled in."""
        return not self.has_default

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "name": self.name,
            "type": self.type,
            "label": self.label,
            "help": self.help,
            "required": self.required,
        }
        if self.has_default:
            data["default"] = self.default
        if self.type == NUMBER:
            data.update(min=self.min, max=self.max, whole=self.whole)
        elif self.type == TEXT:
            data.update(min_length=self.min_length, max_length=self.max_length)
        elif self.type == CHOICE:
            data["choices"] = list(self.choices)
        elif self.type == FOLDER:
            data["within"] = list(self.within)
        return data


@dataclass(frozen=True)
class Recipe:
    id: str
    name: str
    description: str
    command: Tuple[str, ...]  # one template per argument, with {field} placeholders
    fields: Tuple[Field, ...]
    gpus: int
    time_limit: Optional[int]  # seconds; None means no limit
    working_dir: str
    path: str

    def field(self, name: str) -> Optional[Field]:
        return next((f for f in self.fields if f.name == name), None)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "command": " ".join(cmdline.quote(part) if "{" not in part else part for part in self.command),
            "fields": [f.to_dict() for f in self.fields],
            "gpus": self.gpus,
            "time_limit": self.time_limit,
            "working_dir": self.working_dir,
        }


@dataclass(frozen=True)
class RecipeProblem:
    file: str  # the file's name inside the recipes directory
    message: str

    def __str__(self) -> str:
        return f"{self.file}: {self.message}"


@dataclass
class RecipeBook:
    """Everything in the recipes directory: what loaded and what didn't."""

    directory: str
    recipes: Dict[str, Recipe] = field(default_factory=dict)
    problems: List[RecipeProblem] = field(default_factory=list)

    def get(self, recipe_id: str) -> Optional[Recipe]:
        return self.recipes.get(recipe_id)


def recipes_dir() -> str:
    return os.path.join(store.state_dir(), "recipes")


# Parsed files keyed by path, kept while the file's size and mtime are the same.
_cache: Dict[str, Tuple[Tuple[int, int], Any]] = {}


def load_recipes(directory: Optional[str] = None) -> RecipeBook:
    """Read every recipe file in the directory, afresh except for unchanged files."""
    directory = directory or recipes_dir()
    book = RecipeBook(directory=directory)
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError:
        return book
    except OSError:
        book.problems.append(RecipeProblem(".", "ravel can't read the recipes folder. Check that it's a folder ravel is allowed to open."))
        return book

    seen: Dict[str, str] = {}
    for name in names:
        stem, ext = os.path.splitext(name)
        if ext.lower() not in RECIPE_EXTENSIONS or name.startswith("."):
            continue  # editor backups, READMEs and the like
        path = os.path.join(directory, name)
        if not os.path.isfile(path):
            continue
        try:
            recipe = _load_cached(path, stem)
        except RecipeError as exc:
            book.problems.append(RecipeProblem(name, str(exc)))
            continue
        except FileNotFoundError:
            continue  # deleted just now
        except OSError:
            book.problems.append(RecipeProblem(name, CANT_READ_FILE))
            continue
        if recipe.id in seen:
            book.problems.append(
                RecipeProblem(name, f"{seen[recipe.id]} already uses the id \"{recipe.id}\". Rename one of them.")
            )
            continue
        seen[recipe.id] = name
        book.recipes[recipe.id] = recipe
    return book


def _load_cached(path: str, stem: str) -> Recipe:
    stat = os.stat(path)
    key = (stat.st_mtime_ns, stat.st_size)
    cached = _cache.get(path)
    if cached and cached[0] == key:
        result = cached[1]
    else:
        try:
            result = load_recipe(path, stem)
        except RecipeError as exc:
            result = exc
        _cache[path] = (key, result)
    if isinstance(result, RecipeError):
        raise result
    return result


def load_recipe(path: str, recipe_id: Optional[str] = None) -> Recipe:
    """Read and check one recipe file. Raises RecipeError."""
    recipe_id = recipe_id if recipe_id is not None else os.path.splitext(os.path.basename(path))[0]
    if not RECIPE_ID_PATTERN.match(recipe_id):
        raise RecipeError(
            "The file name becomes the recipe's id, so use only lowercase letters, digits, "
            "dashes and underscores, like train-model.yaml."
        )
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_RECIPE_BYTES + 1)
    except OSError:
        raise RecipeError(CANT_READ_FILE) from None
    if len(raw) > MAX_RECIPE_BYTES:
        raise RecipeError(f"The file is bigger than {MAX_RECIPE_BYTES // 1024} KiB; recipes should be short.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise RecipeError("The file isn't UTF-8 text.") from None
    return parse_recipe(text, recipe_id, path)


def parse_recipe(text: str, recipe_id: str, path: str = "") -> Recipe:
    data = _parse_yaml(text)
    if not isinstance(data, dict):
        raise RecipeError("A recipe must be a set of `key: value` lines, starting with name: and command:.")
    _check_keys(data, RECIPE_KEYS, "recipe")

    name = _required_text(data, "name", "the recipe")
    description = _optional_text(data, "description", "the recipe")
    fields = _parse_fields(data.get("fields"))
    command = _parse_command(data.get("command"), fields)
    return Recipe(
        id=recipe_id,
        name=name,
        description=description,
        command=command,
        fields=fields,
        gpus=_parse_gpus(data.get("gpus", DEFAULT_GPUS)),
        time_limit=parse_time_limit(data.get("time_limit")),
        working_dir=_full_path(data.get("working_dir", "~"), "working_dir"),
        path=path,
    )


# --- Pieces of a recipe --------------------------------------------------------------

class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses a key given twice, which YAML would quietly overwrite."""


def _construct_mapping(loader, node, deep=False):
    keys = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in keys:
            line = key_node.start_mark.line + 1
            raise RecipeError(f"Line {line}: \"{key}\" appears twice in the same place. Keep one.")
        keys.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def _parse_yaml(text: str) -> Any:
    try:
        return yaml.load(text, Loader=_StrictLoader)  # a SafeLoader: no Python objects
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"Line {mark.line + 1}: " if mark else ""
        raise RecipeError(f"{where}The file isn't valid YAML. {_yaml_hint(exc)}") from None
    except (ValueError, TypeError, RecursionError):
        # YAML reads some text as dates, numbers or lists, and fails if they're impossible.
        raise RecipeError(
            "The file has a value that can't be read, like a date that doesn't exist. "
            "Put quotes around text that looks like a date or a number."
        ) from None


def _yaml_hint(exc: yaml.YAMLError) -> str:
    """What to do about the YAML library's message, which isn't for people."""
    problem = f"{getattr(exc, 'context', None) or ''} {getattr(exc, 'problem', None) or ''}"
    if "\\t" in problem:
        return "Indent with spaces, not tabs."
    if "quoted scalar" in problem:
        return "A quote isn't closed."
    if "mapping values are not allowed" in problem:
        return "Check the indentation, and put quotes around text that has a colon in it."
    if "another document" in problem:
        return "Keep one recipe in each file, without --- between them."
    if "undefined alias" in problem or "constructor for the tag" in problem:
        return "Put quotes around text that starts with * or !."
    if isinstance(exc, yaml.reader.ReaderError):
        return "It has a character that can't be shown. Type that part again."
    return "Check the indentation, colons and brackets."


def _check_keys(data: dict, allowed: set, what: str) -> None:
    unknown = sorted(str(k) for k in data if k not in allowed)
    if unknown:
        listed = ", ".join(sorted(allowed))
        raise RecipeError(f"{what.capitalize()} has an unknown setting \"{unknown[0]}\". It can have: {listed}.")


def _required_text(data: dict, key: str, what: str) -> str:
    value = data.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise RecipeError(f"{what.capitalize()} needs a {key}.")
    return _text(value, key, what)


def _optional_text(data: dict, key: str, what: str) -> str:
    value = data.get(key)
    if value is None:
        return ""
    return _text(value, key, what)


def _text(value: Any, key: str, what: str) -> str:
    if isinstance(value, bool):
        raise RecipeError(f"The {key} of {what} is read as true/false. {YAML_BOOLEAN_HINT}.")
    if _is_number(value):
        return str(value)
    if not isinstance(value, str):
        raise RecipeError(f"The {key} of {what} must be text.")
    return value.strip()


def _parse_gpus(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RecipeError("gpus must be a whole number, 0 or more (0 for jobs that don't need a GPU).")
    if value > MAX_GPUS:
        raise RecipeError(f"gpus can be at most {MAX_GPUS:,}.")
    return value


def parse_time_limit(value: Any) -> Optional[int]:
    """Seconds from ``90``, ``"90s"``, ``"30m"``, ``"2h"`` or ``"1h 30m"``; None for no limit."""
    if value is None:
        return None
    hint = "time_limit must be like 90s, 30m, 2h or 1h 30m (or a number of seconds)."
    if isinstance(value, bool):
        raise RecipeError(hint)
    if isinstance(value, int):
        seconds = value
    elif isinstance(value, str) and value.strip():
        match = TIME_LIMIT_PATTERN.match(value.strip().lower())
        if not match or not any(match.groupdict().values()):
            raise RecipeError(hint)
        parts = {k: int(v or 0) for k, v in match.groupdict().items()}
        seconds = parts["d"] * 86400 + parts["h"] * 3600 + parts["m"] * 60 + parts["s"]
    else:
        raise RecipeError(hint)
    if seconds <= 0:
        raise RecipeError("time_limit must be more than 0. Leave it out for no limit.")
    if seconds > MAX_TIME_LIMIT_DAYS * 86400:
        raise RecipeError(TIME_LIMIT_TOO_LONG)
    return seconds


def _full_path(value: Any, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RecipeError(f"{key} must be a folder, like {cmdline.EXAMPLE_RESULTS} or ~/results.")
    path = os.path.expanduser(value.strip())
    if not cmdline.is_full_path(path):
        raise RecipeError(f"{key} must be a full path, like {cmdline.EXAMPLE_RESULTS} or ~/results, not \"{value}\".")
    return os.path.normpath(path)


def _parse_command(value: Any, fields: Tuple[Field, ...]) -> Tuple[str, ...]:
    if isinstance(value, str):
        try:
            parts = cmdline.split(value)
        except ValueError:
            raise RecipeError("The command has a quote that isn't closed. Check its ' and \" marks.") from None
    elif isinstance(value, list) and all(isinstance(p, (str, int, float)) and not isinstance(p, bool) for p in value):
        parts = [str(p) for p in value]
    elif value is None:
        raise RecipeError("The recipe needs a command.")
    else:
        raise RecipeError("The command must be one line of text, or a list with one item per argument.")
    if not parts or not parts[0].strip():
        raise RecipeError("The recipe needs a command.")

    names = {f.name for f in fields}
    used = set()
    for index, part in enumerate(parts):
        placeholders = command_placeholders(part)
        if index == 0 and placeholders:
            raise RecipeError(
                "The command's first word must be the program to run, not a {placeholder}, "
                "so the form can't be used to run something else."
            )
        for placeholder in placeholders:
            if placeholder not in names:
                raise RecipeError(
                    f"The command uses {{{placeholder}}}, but there's no field called \"{placeholder}\". "
                    f"Add it under fields:, or fix the spelling."
                )
            used.add(placeholder)
    unused = [f.name for f in fields if f.name not in used]
    if unused:
        raise RecipeError(
            f"The field \"{unused[0]}\" isn't used in the command, so its value would be ignored. "
            f"Add {{{unused[0]}}} to the command, or remove the field."
        )
    return tuple(parts)


def command_placeholders(part: str) -> List[str]:
    """The {field} names in one argument. Write {{ and }} for literal braces."""
    names = []
    try:
        parsed = list(string.Formatter().parse(part))
    except ValueError:
        raise RecipeError(
            f"\"{part}\" in the command has an unmatched {{ or }}. Write {{{{ or }}}} for a literal brace."
        ) from None
    for _, name, spec, conversion in parsed:
        if name is None:
            continue
        if not FIELD_NAME_PATTERN.match(name) or spec or conversion:
            written = name + (f"!{conversion}" if conversion else "") + (f":{spec}" if spec else "")
            raise RecipeError(
                f"The command has {{{written}}}; a placeholder can only be a field name, like {{rows}}."
            )
        names.append(name)
    return names


def _parse_fields(value: Any) -> Tuple[Field, ...]:
    if value is None:
        return ()
    if not isinstance(value, dict):
        raise RecipeError("fields: must list each field by name, with its settings indented below it.")
    return tuple(_parse_field(str(name), spec) for name, spec in value.items())


def _parse_field(name: str, spec: Any) -> Field:
    what = f"field \"{name}\""
    if not FIELD_NAME_PATTERN.match(name):
        raise RecipeError(f"\"{name}\" can't be a field name. Use letters, digits and underscores, like rows or out_dir.")
    if not isinstance(spec, dict):
        raise RecipeError(f"The {what} needs its settings indented below it, starting with type:.")
    kind = spec.get("type")
    if kind not in FIELD_TYPES:
        raise RecipeError(f"The {what} needs a type: one of {', '.join(FIELD_TYPES)}.")
    _check_keys(spec, FIELD_KEYS[kind], what)

    common = dict(
        name=name,
        type=kind,
        label=_optional_text(spec, "label", f"the {what}") or name.replace("_", " ").capitalize(),
        help=_optional_text(spec, "help", f"the {what}"),
        has_default="default" in spec,
    )
    default = spec.get("default")
    if kind == NUMBER:
        return _number_field(what, spec, default, common)
    if kind == TEXT:
        return _text_field(what, spec, default, common)
    if kind == CHOICE:
        return _choice_field(what, spec, default, common)
    return _folder_field(what, spec, default, common)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _number_field(what: str, spec: dict, default: Any, common: dict) -> Field:
    whole = spec.get("whole", False)
    if not isinstance(whole, bool):
        raise RecipeError(f"whole for the {what} must be true or false.")
    bounds = {}
    for key in ("min", "max"):
        bound = spec.get(key)
        if bound is not None and not _is_number(bound):
            raise RecipeError(f"{key} for the {what} must be a number.")
        bounds[key] = bound
    low, high = bounds["min"], bounds["max"]
    if low is not None and high is not None and low > high:
        raise RecipeError(f"The {what} has min ({low}) bigger than max ({high}).")
    if common["has_default"]:
        if not _is_number(default):
            raise RecipeError(f"The default for the {what} must be a number.")
        if whole and not float(default).is_integer():
            raise RecipeError(f"The default for the {what} must be a whole number, because whole is true.")
        if (low is not None and default < low) or (high is not None and default > high):
            raise RecipeError(f"The default for the {what} ({default}) is outside its min and max.")
        if whole:
            default = int(default)
    return Field(default=default, min=low, max=high, whole=whole, **common)


def _text_field(what: str, spec: dict, default: Any, common: dict) -> Field:
    lengths = {}
    for key, fallback in (("min_length", 0), ("max_length", DEFAULT_TEXT_MAX_LENGTH)):
        value = spec.get(key, fallback)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise RecipeError(f"{key} for the {what} must be a whole number, 0 or more.")
        lengths[key] = value
    if lengths["min_length"] > lengths["max_length"]:
        raise RecipeError(f"The {what} has min_length bigger than max_length.")
    if common["has_default"]:
        if isinstance(default, bool):
            raise RecipeError(f"The default for the {what} is read as true/false. {YAML_BOOLEAN_HINT}.")
        if _is_number(default):
            default = str(default)
        if not isinstance(default, str):
            raise RecipeError(f"The default for the {what} must be text.")
        if not lengths["min_length"] <= len(default) <= lengths["max_length"]:
            raise RecipeError(f"The default for the {what} is shorter or longer than its length limits.")
    return Field(default=default, **lengths, **common)


def _choice_field(what: str, spec: dict, default: Any, common: dict) -> Field:
    choices = spec.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RecipeError(f"The {what} needs choices: a list like [fast, full].")
    for choice in choices:
        if isinstance(choice, bool):
            raise RecipeError(f"The {what} has a true/false choice. {YAML_BOOLEAN_HINT}.")
        if not isinstance(choice, str) and not _is_number(choice):
            raise RecipeError(f"Each choice for the {what} must be a word or number.")
    if len({str(c) for c in choices}) != len(choices):
        raise RecipeError(f"The {what} lists the same choice twice.")
    if common["has_default"] and default not in choices:
        raise RecipeError(f"The default for the {what} ({default}) isn't one of its choices.")
    return Field(default=default, choices=tuple(choices), **common)


def _folder_field(what: str, spec: dict, default: Any, common: dict) -> Field:
    within = spec.get("within")
    if isinstance(within, str):
        within = [within]
    if not isinstance(within, list) or not within:
        raise RecipeError(
            f"The {what} needs within: the folders its value must be inside, like [{cmdline.EXAMPLE_DATA}, ~/results]. "
            "This stops the form being used to reach other folders."
        )
    roots = tuple(_full_path(root, f"Each folder in within for the {what}") for root in within)
    if common["has_default"]:
        path = _full_path(default, f"The default for the {what}")
        if not any(_is_inside(path, root) for root in roots):
            raise RecipeError(f"The default for the {what} ({default}) isn't inside any folder in within.")
        default = path
    return Field(default=default, within=roots, **common)


def _is_inside(path: str, root: str) -> bool:
    try:
        return os.path.normcase(os.path.commonpath([path, root])) == os.path.normcase(root)
    except ValueError:
        return False


# --- Filling a recipe in -------------------------------------------------------------------

MAX_NUMBER_CHARS = 40
NUMBER_PATTERN = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")


class RecipeValuesError(Exception):
    """Some values don't fit the recipe. ``errors`` has one entry per problem:
    ``{"field": <field name>, "message": <plain words>}``."""

    def __init__(self, errors: List[Dict[str, str]]):
        super().__init__("; ".join(e["message"] for e in errors))
        self.errors = errors


@dataclass(frozen=True)
class FilledRecipe:
    recipe: Recipe
    values: Dict[str, Any]  # each field's checked value
    command: Tuple[str, ...]  # the arguments to run, one per template argument

    @property
    def gpus(self) -> int:
        return self.recipe.gpus

    @property
    def timeout(self) -> Optional[int]:
        return self.recipe.time_limit

    @property
    def cwd(self) -> str:
        return self.recipe.working_dir


def fill_recipe(recipe: Recipe, values: Optional[Dict[str, Any]] = None) -> FilledRecipe:
    """Check ``values`` against the recipe's fields and build the command.

    ``values`` maps field names to what was entered: text from a form, or
    JSON strings and numbers. Missing or blank values take the field's default.
    Raises RecipeValuesError listing every problem at once.
    """
    values = dict(values or {})
    errors: List[Dict[str, str]] = []
    for name in values:
        if recipe.field(str(name)) is None:
            errors.append({"field": str(name), "message": f"This recipe has no field called \"{name}\"."})

    checked: Dict[str, Any] = {}
    for spec in recipe.fields:
        try:
            checked[spec.name] = check_value(spec, values.get(spec.name))
        except RecipeError as exc:
            errors.append({"field": spec.name, "message": str(exc)})
    if errors:
        raise RecipeValuesError(errors)

    command = tuple(_fill_argument(part, recipe, checked) for part in recipe.command)
    return FilledRecipe(recipe=recipe, values=checked, command=command)


def check_value(spec: Field, raw: Any) -> Any:
    """The checked value for one field, or RecipeError saying what's wrong."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if not spec.has_default:
            raise RecipeError(f"{spec.label} is needed.")
        if spec.type != FOLDER:
            return spec.default
        raw = spec.default  # checked again: a symlink may have changed since the file was read
    if spec.type == NUMBER:
        return _check_number(spec, raw)
    if spec.type == CHOICE:
        return _check_choice(spec, raw)
    if spec.type == FOLDER:
        return _check_folder(spec, raw)
    return _check_text(spec, raw)


def argument_text(value: Any) -> str:
    """How a checked value is written into an argument."""
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    return str(value)


def _fill_argument(part: str, recipe: Recipe, values: Dict[str, Any]) -> str:
    # Pieced together from the template's own parse, never str.format(): a
    # value is only ever pasted in, so braces inside it stay literal.
    pieces = []
    for literal, name, _, _ in string.Formatter().parse(part):
        pieces.append(literal)
        if name is not None:
            pieces.append(argument_text(values[name]))
    return "".join(pieces)


def _example(spec: Field) -> str:
    for candidate in (spec.default, spec.min, spec.max):
        if _is_number(candidate):
            return argument_text(int(candidate) if spec.whole else candidate)
    return "5000" if spec.whole else "2.5"


def _check_number(spec: Field, raw: Any) -> Any:
    kind = "a whole number" if spec.whole else "a number"
    if isinstance(raw, bool):
        raise RecipeError(f"{spec.label} must be {kind}, like {_example(spec)}.")
    if _is_number(raw):
        number = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if "," in text and len(text) <= MAX_NUMBER_CHARS:
            raise RecipeError(f"Write {spec.label.lower()} without commas, like {_example(spec)}.")
        if len(text) > MAX_NUMBER_CHARS or not NUMBER_PATTERN.match(text):
            raise RecipeError(f"{spec.label} must be {kind}, like {_example(spec)}.")
        number = float(text) if any(c in text for c in ".eE") else int(text)
    else:
        raise RecipeError(f"{spec.label} must be {kind}, like {_example(spec)}.")

    if isinstance(number, float) and (number != number or number in (float("inf"), float("-inf"))):
        raise RecipeError(f"{spec.label} must be {kind}, like {_example(spec)}.")
    if spec.whole:
        if isinstance(number, float) and not number.is_integer():
            raise RecipeError(f"{spec.label} must be a whole number, like {_example(spec)}.")
        number = int(number)
    if spec.min is not None and number < spec.min:
        raise RecipeError(f"{spec.label} must be at least {argument_text(spec.min)}.")
    if spec.max is not None and number > spec.max:
        raise RecipeError(f"{spec.label} must be at most {argument_text(spec.max)}.")
    return number


def _check_choice(spec: Field, raw: Any) -> Any:
    if not isinstance(raw, bool) and (isinstance(raw, str) or _is_number(raw)):
        wanted = str(raw).strip()
        for choice in spec.choices:
            if str(choice) == wanted or (_is_number(raw) and _is_number(choice) and raw == choice):
                return choice
    options = ", ".join(str(c) for c in spec.choices)
    raise RecipeError(f"{spec.label} must be one of: {options}.")


def _bad_characters(text: str) -> bool:
    return any(unicodedata.category(c) in ("Cc", "Zl", "Zp") for c in text)


def _check_text(spec: Field, raw: Any) -> str:
    if isinstance(raw, bool) or not (isinstance(raw, str) or _is_number(raw)):
        raise RecipeError(f"{spec.label} must be text.")
    text = str(raw).strip()
    if _bad_characters(text):
        raise RecipeError(f"{spec.label} can't contain line breaks, tabs or other control characters.")
    if text.startswith("-"):
        raise RecipeError(f"{spec.label} can't start with a dash, so it can't be mistaken for an option.")
    if len(text) < spec.min_length:
        raise RecipeError(f"{spec.label} must be at least {spec.min_length} characters.")
    if len(text) > spec.max_length:
        raise RecipeError(f"{spec.label} can be at most {spec.max_length} characters.")
    return text


def _check_folder(spec: Field, raw: Any) -> str:
    allowed = " or ".join(spec.within)
    if not isinstance(raw, str):
        raise RecipeError(f"{spec.label} must be a folder inside {allowed}.")
    text = raw.strip()
    if _bad_characters(text):
        raise RecipeError(f"{spec.label} can't contain line breaks, tabs or other control characters.")
    path = os.path.expanduser(text)
    if not cmdline.is_full_path(path):
        raise RecipeError(f"{spec.label} must be a full path inside {allowed}, like {os.path.join(spec.within[0], 'my-run')}.")
    # Follow symlinks and ".." on both sides, so neither can lead outside.
    real = os.path.realpath(path)
    if not any(_is_inside(real, os.path.realpath(root)) for root in spec.within):
        raise RecipeError(f"{spec.label} must be inside {allowed}.")
    return real
