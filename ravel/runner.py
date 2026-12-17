"""Job wrapper: ``python -m ravel.runner <exit_file> -- <command...>``.

The daemon starts every job through this wrapper. It runs the command,
passes stop signals on to it, and writes the command's exit code to
``exit_file`` when it ends. That file lets a daemon that restarted while the
job was running (and so isn't the job's parent) still learn how it ended.

The exit file holds the command's return code as Popen reports it: 0 for
success, N for ``exit(N)``, -N when killed by signal N, and 127 when the
command couldn't be started at all.
"""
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


def main(argv: List[str]) -> int:
    if len(argv) < 3 or argv[1] != "--":
        print("usage: python -m ravel.runner <exit_file> -- <command...>", file=sys.stderr)
        return 2
    exit_path, command = argv[0], argv[2:]

    try:
        child = subprocess.Popen(command)
    except OSError as exc:
        print(f"ravel: could not start {command[0]!r}: {exc}", file=sys.stderr, flush=True)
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
