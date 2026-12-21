"""Windows paths, output and daemon handling (#72).

The Windows splitting rules are plain Python, so they're tested on every
system; what needs real Windows is marked.
"""
import os
import subprocess
import sys

import pytest
from click.testing import CliRunner

from ravel import actions, cmdline, daemon, jobspec, recipes, store
from ravel.cli import main as cli_main
from ravel_web import logstream

windows_only = pytest.mark.skipif(os.name != "nt", reason="needs Windows")
posix_only = pytest.mark.skipif(os.name == "nt", reason="needs Linux or macOS")


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_TEST_MODE", "1")
    (tmp_path / "logs").mkdir()
    # `ravel run` and `ravel submit` would leave a real daemon behind.
    monkeypatch.setattr("ravel.cli.start_daemon", lambda: None)
    return tmp_path


# --- Splitting and joining ----------------------------------------------------------------

@pytest.mark.parametrize(
    "text, args",
    [
        (r"python C:\Users\me\train.py --out C:\data\new", ["python", r"C:\Users\me\train.py", "--out", r"C:\data\new"]),
        (r'python "C:\my work\train.py"', ["python", r"C:\my work\train.py"]),
        (r"python 'C:\my work\train.py'", ["python", r"C:\my work\train.py"]),
        (r'dir "C:\my work\" next', ["dir", "C:\\my work\\", "next"]),
        (r"python \\server\share\train.py", ["python", r"\\server\share\train.py"]),
        (r"python scripts\train.py # not a comment", ["python", r"scripts\train.py", "#", "not", "a", "comment"]),
        (r"""python -c 'print("hi")' "" """, ["python", "-c", 'print("hi")', ""]),
        (r'x --out="C:\a b\c"', ["x", r"--out=C:\a b\c"]),
    ],
)
def test_windows_split(text, args):
    assert cmdline._split_windows(text) == args


def test_windows_split_refuses_an_open_quote():
    with pytest.raises(ValueError):
        cmdline._split_windows(r'python "C:\work')


@pytest.mark.parametrize(
    "arg",
    ["", "plain", r"C:\a\b", "C:\\a b\\", r"\\server\share\x", 'say "hi"', "it's", """both ' and " \\ """, "a\nb", "é ✓", "#x"],
)
def test_windows_quoting_round_trips(arg):
    line = " ".join(cmdline._quote_windows(a) for a in ["x", arg, "y"])
    assert cmdline._split_windows(line) == ["x", arg, "y"]


def test_windows_paths_are_shown_as_typed():
    assert cmdline._quote_windows(r"C:\a\b") == r"C:\a\b"
    assert cmdline._quote_windows(r"C:\a b") == r'"C:\a b"'


@posix_only
def test_posix_rules_are_unchanged():
    assert cmdline.split(r"echo a\ b 'c d'") == ["echo", "a b", "c d"]
    assert cmdline.join(["echo", "a b"]) == "echo 'a b'"
    assert cmdline.is_full_path("/data") and not cmdline.is_full_path("data")


# --- Paths reach the job unchanged --------------------------------------------------------

COMMAND = r"python C:\work\train.py --out C:\data\new"
ARGS = ["python", r"C:\work\train.py", "--out", r"C:\data\new"]


@windows_only
@pytest.mark.parametrize("words", [[COMMAND], ["--", *ARGS]])
def test_run_keeps_backslashes(words):
    result = CliRunner().invoke(cli_main, ["run", "--no-wait", *words])
    assert result.exit_code == 0, result.output
    assert store.list_jobs()[0]["command"] == ARGS


@windows_only
def test_relative_script_is_made_a_full_path(tmp_path):
    assert jobspec.parse_command(r"python scripts\train.py", str(tmp_path))[1] == str(tmp_path / "scripts" / "train.py")


@windows_only
def test_web_command_and_rerun_give_the_same_command(tmp_path):
    spec = jobspec.command_job({"command": COMMAND + r' --name "my run"', "working_dir": str(tmp_path)})
    assert spec["command"] == [*ARGS, "--name", "my run"]
    job = store.get_job(store.add_job(spec["command"], cwd=spec["cwd"]))
    form = actions.rerun_form(job)["form"]
    assert jobspec.parse_command(form["command"], form["working_dir"]) == spec["command"]


@windows_only
def test_recipe_keeps_backslashes():
    recipe = recipes.parse_recipe(f"name: X\ncommand: {COMMAND}\n", "x")
    assert list(recipe.command) == ARGS


def test_batch_file_keeps_backslashes_and_accents(tmp_path):
    batch = tmp_path / "Ravelfile"
    batch.write_text("JOB name=a -- python C:\\café\\train.py\n", encoding="utf-8-sig")
    result = CliRunner().invoke(cli_main, ["submit", "--no-wait", str(batch)])
    assert result.exit_code == 0, result.output
    assert store.list_jobs()[0]["command"][-1] == "python C:\\café\\train.py"


def test_batch_file_that_is_not_utf8_is_refused(tmp_path):
    batch = tmp_path / "jobs.txt"
    batch.write_bytes(b"echo caf\xe9\n")
    result = CliRunner().invoke(cli_main, ["validate", str(batch)])
    assert result.exit_code == 1
    assert "Save it as UTF-8" in " ".join(result.output.split())


@windows_only
def test_folders_need_a_drive_or_share():
    for path in (r"C:\data", "C:/data", r"\\server\share", r"\\server\share\x"):
        assert cmdline.is_full_path(path)
    for path in (r"\data", "/data", "C:data", "data"):
        assert not cmdline.is_full_path(path)
    with pytest.raises(ValueError, match="must be a full path"):
        jobspec.check_working_dir("/data")
    with pytest.raises(recipes.RecipeError, match="must be a full path"):
        recipes.parse_recipe("name: X\ncommand: echo {f}\nfields:\n  f: {type: folder, within: /data}\n", "x")


@windows_only
def test_folder_case_does_not_matter(tmp_path):
    recipe = recipes.parse_recipe(
        f"name: X\ncommand: echo {{f}}\nfields:\n  f: {{type: folder, within: '{str(tmp_path).upper()}'}}\n", "x"
    )
    assert recipes.fill_recipe(recipe, {"f": str(tmp_path / "run").lower()}).command[0] == "echo"
    with pytest.raises(recipes.RecipeValuesError):
        recipes.fill_recipe(recipe, {"f": str(tmp_path) + "-evil"})


# --- Output -------------------------------------------------------------------------------

def test_python_output_with_accents_is_stored_and_printed():
    job_id = store.add_job([sys.executable, "-c", "print('caf\\u00e9 \\u2713')"], gpus=0)
    daemon.run_once(inline=True)
    assert store.get_job(job_id)["stdout"] == "café ✓\n"
    result = subprocess.run(
        [sys.executable, "-c", "from ravel.cli import main; main()", "tail", job_id], capture_output=True
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(b"caf")


def test_log_stream_makes_windows_line_endings_plain(tmp_path, monkeypatch):
    monkeypatch.setattr(logstream, "CHUNK_BYTES", 4)
    (tmp_path / "logs" / "j.log").write_bytes(b"abc\r\ndefghi\r\nx")
    text, offset = "", 0
    while True:
        new, offset = logstream.read_new("j", offset, whole_lines=False)
        if not new:
            break
        text += new
    assert text == "abc\ndefghi\nx"
    assert offset == 14  # offsets still count the file's own bytes


# --- The daemon ---------------------------------------------------------------------------

def test_stopping_a_daemon_that_already_died(tmp_path):
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    pid_file = tmp_path / "daemon.pid"
    pid_file.write_text(str(gone.pid))
    del gone
    result = CliRunner().invoke(cli_main, ["daemon", "stop"])
    assert result.exit_code == 0, result.output
    assert not pid_file.exists()
