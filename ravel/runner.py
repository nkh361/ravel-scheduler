"""Job wrapper: ``python -m ravel.runner <exit_file> -- <command...>``.

The daemon starts every job through this wrapper. It runs the command,
passes stop signals on to it, and writes the command's exit code to
``exit_file`` when it ends. That file lets a daemon that restarted while the
job was running (and so isn't the job's parent) still learn how it ended.

The exit file holds the command's return code as Popen reports it: 0 for
success, N for ``exit(N)``, -N when killed by signal N, and 127 when the
command couldn't be started at all.
"""
import errno
import os
import signal
import subprocess
import sys
from typing import List, Optional

FORWARDED_SIGNALS = [
    sig
    for sig in (
        getattr(signal, "SIGTERM", None),
        getattr(signal, "SIGINT", None),
        getattr(signal, "SIGHUP", None),
    )
    if sig is not None
]


def write_exit_code(exit_path: str, returncode: int) -> None:
    """Write atomically so a reader never sees a half-written file."""
    tmp = f"{exit_path}.tmp"
    with open(tmp, "w") as handle:
        handle.write(str(returncode))
    os.replace(tmp, exit_path)


def read_exit_code(exit_path: str) -> Optional[int]:
    try:
        with open(exit_path) as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


def why_not_started(program: str, exc: OSError) -> str:
    """This goes in the job's log, so it's for the person whose job it is."""
    code = getattr(exc, "winerror", None) or exc.errno
    if isinstance(exc, FileNotFoundError):
        if os.path.exists(program):
            return f"{program} is there, but the program its first line names isn't installed."
        return f"There's no program called {program}. Check its name and that it's installed."
    if code in (errno.ENOEXEC, 193):
        return f"{program} isn't a program this machine can run. If it's a script, start it with its language, like python3 {program}."
    if isinstance(exc, PermissionError):
        return f"{program} isn't allowed to run. Check that it's a program, not a folder, and that you may run it."
    if code in (errno.E2BIG, 206):
        return "The command is too long for this machine."
    return f"{program} couldn't be started (system error {code})."


def main(argv: List[str]) -> int:
    if len(argv) < 3 or argv[1] != "--":
        print("usage: python -m ravel.runner <exit_file> -- <command...>", file=sys.stderr)
        return 2
    exit_path, command = argv[0], argv[2:]

    try:
        child = subprocess.Popen(command)
    except OSError as exc:
        print(f"ravel: {why_not_started(command[0], exc)}", file=sys.stderr, flush=True)
        write_exit_code(exit_path, 127)
        return 127

    def forward(signum, _frame):
        try:
            child.send_signal(signum)
        except (ProcessLookupError, OSError):
            pass

    for sig in FORWARDED_SIGNALS:
        signal.signal(sig, forward)

    returncode = child.wait()
    write_exit_code(exit_path, returncode)
    return returncode if returncode >= 0 else 128 - returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
