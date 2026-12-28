"""Starting, identifying and signalling job processes.

Each job runs as ``python -m ravel.runner`` (see runner.py) in its own process
group (POSIX) so the whole job, including processes it starts, can be ended
together. The PID stored for a job is the wrapper's, which is also the
group's ID.

Windows has no signals: a job ravel ends there exits with code 15, where Linux
and macOS record -15 (stopped) or -9 (killed). Whether a job was stopped or
timed out comes from its status and message, never from that code.
"""
import os
import signal
import subprocess
import sys
from typing import IO, Dict, List, Optional

IS_WINDOWS = os.name == "nt"

# How far a process's start time may differ from the one recorded for the job
# before we decide the PID now belongs to a different process.
CREATE_TIME_TOLERANCE = 1.0


def wrapper_command(command: List[str], exit_path: str) -> List[str]:
    return [sys.executable, "-m", "ravel.runner", exit_path, "--", *command]


def spawn_job(
    command: List[str],
    exit_path: str,
    log_file: IO[str],
    cwd: Optional[str],
    env: Dict[str, str],
) -> subprocess.Popen:
    kwargs = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(
        wrapper_command(command, exit_path),
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=log_file,
        stderr=log_file,
        cwd=cwd,
        env=env,
        **kwargs,
    )


def process_create_time(pid: int) -> Optional[float]:
    try:
        import psutil

        return psutil.Process(pid).create_time()
    except Exception:
        return None


def is_job_process(pid: Optional[int], expected_create_time: Optional[float]) -> bool:
    """True if ``pid`` is alive and is the process recorded for the job.

    Comparing start times guards against PID reuse: after a crash, the job's
    PID may now belong to an unrelated process.
    """
    if not pid:
        return False
    try:
        import psutil

        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
        create_time = proc.create_time()
    except Exception:
        return False
    if expected_create_time is None:
        # Recorded before ravel stored start times; can't verify.
        return True
    return abs(create_time - expected_create_time) <= CREATE_TIME_TOLERANCE


def request_stop(pid: int) -> None:
    """Ask a job to stop: SIGTERM to the wrapper, which passes it to the command once."""
    if IS_WINDOWS:
        _windows_kill_tree(pid, force=False)
        return
    os.kill(pid, signal.SIGTERM)


def kill_tree(pid: int) -> None:
    """Forcefully end a job: SIGKILL its whole process group.

    The group ID is the wrapper's PID, so this also reaches processes the job
    started, even after the wrapper itself has died. Callers must make sure
    ``pid`` still refers to the job (an unreaped child, or is_job_process()).
    """
    if IS_WINDOWS:
        _windows_kill_tree(pid, force=True)
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _windows_kill_tree(pid: int, force: bool) -> None:
    import psutil

    try:
        parent = psutil.Process(pid)
        procs = parent.children(recursive=True) + [parent]
    except psutil.NoSuchProcess:
        return
    refused = False
    for proc in procs:
        try:
            proc.kill() if force else proc.terminate()
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            refused = refused or proc.is_running()
    if refused and not force:  # forcing ignores this on Unix too; callers check that it ended
        raise PermissionError(f"not allowed to end process {pid}")
