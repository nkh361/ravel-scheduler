import os
import signal
import subprocess
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Mapping, Optional

from .store import (
    add_job,
    db_path,
    get_job,
    list_jobs,
    list_ready_jobs,
    mark_blocked_jobs_due_to_failed_deps,
    set_job_finished,
    set_job_pid,
    set_stopped_job_exit,
    try_claim_job,
)
from .utils import console, get_free_gpus


def _state_dir() -> str:
    return os.environ.get(
        "RAVEL_STATE_DIR",
        os.path.join(os.path.expanduser("~"), ".ravel"),
    )


def job_log_path(job_id: str) -> str:
    return os.path.join(_state_dir(), "logs", f"{job_id}.log")

def _pid_path() -> str:
    return os.path.join(_state_dir(), "daemon.pid")

def _log_path() -> str:
    return os.path.join(_state_dir(), "daemon.log")

def daemon_running() -> bool:
    pid = _read_pid()
    if not pid:
        return False
    if os.name == "nt":
        try:
            import psutil
            if psutil.pid_exists(pid):
                return True
        except Exception:
            pass
        _clear_pid()
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        _clear_pid()
        return False

def start_daemon() -> None:
    os.makedirs(_state_dir(), exist_ok=True)
    if daemon_running():
        console.print("[yellow]Daemon already running[/]")
        return
    log = open(_log_path(), "a", buffering=1)
    proc = subprocess.Popen(
        [sys.executable, "-m", "ravel.daemon"],
        stdout=log,
        stderr=log,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    _write_pid(proc.pid)
    console.print(f"[green]Daemon started[/] (pid {proc.pid})")

def stop_daemon() -> None:
    pid = _read_pid()
    if not pid:
        console.print("[yellow]Daemon not running[/]")
        return
    try:
        if os.name == "nt":
            import psutil
            proc = psutil.Process(pid)
            proc.terminate()
            proc.wait(timeout=10)
        else:
            os.kill(pid, signal.SIGTERM)
        console.print("[green]Daemon stopped[/]")
    except OSError:
        console.print("[yellow]Daemon already stopped[/]")
    _clear_pid()

def daemon_status() -> str:
    if daemon_running():
        return "running"
    return "stopped"

def run_daemon_forever(poll_interval: float = 1.0) -> None:
    _ensure_stdio()
    console.print(f"[dim]ravel daemon using db at {db_path()}[/]")
    max_workers = _get_max_workers()
    executor = ThreadPoolExecutor(max_workers=max_workers)
    active: set[Future] = set()
    while True:
        active = {f for f in active if not f.done()}
        did_work = run_once(executor=executor, active_futures=active)
        if not did_work:
            time.sleep(poll_interval)

def run_once(
    executor: Optional[ThreadPoolExecutor] = None,
    active_futures: Optional[set[Future]] = None,
    inline: bool = False,
) -> bool:
    max_workers = _get_max_workers()
    active_futures = active_futures or set()
    if executor is None and not inline:
        executor = ThreadPoolExecutor(max_workers=max_workers)

    mark_blocked_jobs_due_to_failed_deps()

    did_work = False
    running = list_jobs(["running"])
    running_count = len(running)
    slots = max(0, max_workers - running_count - len(active_futures))
    if slots <= 0:
        return False

    memory_limits = _parse_memory_limits(os.getenv("RAVEL_MEMORY_LIMITS", ""))
    running_by_tag = _count_running_by_memory_tag(running)
    reserved_gpus = _reserved_gpus(running)

    for job in list_ready_jobs(limit=slots * 2 or 1):
        if slots <= 0:
            break
        if not _memory_tag_available(job.get("memory_tag"), memory_limits, running_by_tag):
            continue
        free = get_free_gpus(job["gpus"], reserved=reserved_gpus)
        if len(free) < job["gpus"]:
            continue
        if not try_claim_job(job["id"], free):
            continue

        reserved_gpus.update(free)
        if job.get("memory_tag"):
            running_by_tag[job["memory_tag"]] = running_by_tag.get(job["memory_tag"], 0) + 1

        if executor and not inline:
            future = executor.submit(_run_job, job_id=job["id"], gpus_assigned=free)
            active_futures.add(future)
        else:
            _run_job(job_id=job["id"], gpus_assigned=free)
        did_work = True
        slots -= 1

    return did_work

def _run_job(job_id: str, gpus_assigned: list[int]) -> None:
    job = get_job(job_id)
    if not job or job["status"] != "running":
        # Stopped (or removed) between being claimed and reaching a worker.
        return

    env = _gpu_env(os.environ, gpus_assigned)

    log_path = job_log_path(job_id)
    os.makedirs(os.path.dirname(log_path), exist_ok=True)

    timeout = job.get("timeout")
    timed_out = False

    try:
        with open(log_path, "w", buffering=1) as log_file:
            proc = subprocess.Popen(
                job["command"],
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=log_file,
                cwd=job.get("cwd") or None,
                env=env,
            )
            if not set_job_pid(job_id, proc.pid):
                # `ravel stop` marked the job stopped before its PID was
                # recorded, so nobody else knows to kill it.
                proc.kill()
            try:
                returncode = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                timed_out = True
                returncode = None

        with open(log_path) as f:
            output = f.read()

        if timed_out:
            status = "failed"
            stdout = output
            stderr = f"timed out after {timeout}s"
        else:
            status = "done" if returncode == 0 else "failed"
            stdout = output
            stderr = ""
    except Exception as exc:
        status = "failed"
        stdout = ""
        stderr = str(exc)
        returncode = None

    applied = set_job_finished(
        job_id=job_id,
        status=status,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )
    if not applied:
        # `ravel stop` already gave the job its final status. Keep that
        # status, save the output, and don't retry a job the user stopped.
        set_stopped_job_exit(job_id, returncode, stdout)
        return

    if status == "failed":
        retry_count = job.get("retry_count", 0)
        max_retries = job.get("max_retries", 0)
        if retry_count < max_retries:
            add_job(
                job["command"],
                gpus=job["gpus"],
                priority=job["priority"],
                memory_tag=job.get("memory_tag"),
                cwd=job.get("cwd"),
                retried_from=job_id,
                timeout=job.get("timeout"),
                max_retries=max_retries,
                retry_count=retry_count + 1,
            )

def _gpu_env(base_env: Mapping[str, str], gpus_assigned: list[int]) -> dict[str, str]:
    """Build a job's environment restricted to its assigned GPUs.

    CUDA_VISIBLE_DEVICES is what CUDA (and PyTorch/TensorFlow/JAX) reads in a
    normal process; NVIDIA_VISIBLE_DEVICES only matters to the NVIDIA container
    runtime. CUDA_DEVICE_ORDER=PCI_BUS_ID makes CUDA's indices match the
    nvidia-smi indices that get_free_gpus() hands out (CUDA's default order is
    fastest-first, which can differ on mixed-GPU machines).

    An empty assignment (gpus=0) yields an empty CUDA_VISIBLE_DEVICES, which
    hides all GPUs from the job.
    """
    env = dict(base_env)
    visible = ",".join(map(str, gpus_assigned))
    env["CUDA_VISIBLE_DEVICES"] = visible
    env["NVIDIA_VISIBLE_DEVICES"] = visible
    env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    return env

def _ensure_stdio() -> None:
    for fd, mode in ((0, os.O_RDONLY), (1, os.O_WRONLY), (2, os.O_WRONLY)):
        try:
            os.fstat(fd)
        except OSError:
            devnull = os.open(os.devnull, mode)
            os.dup2(devnull, fd)
            os.close(devnull)

def _get_max_workers() -> int:
    try:
        value = int(os.getenv("RAVEL_MAX_WORKERS", "1"))
        return max(1, value)
    except ValueError:
        return 1

def _parse_memory_limits(value: str) -> dict[str, int]:
    limits: dict[str, int] = {}
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            continue
        key, raw = part.split("=", 1)
        key = key.strip()
        try:
            limits[key] = int(raw.strip())
        except ValueError:
            continue
    return limits

def _count_running_by_memory_tag(running: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for job in running:
        tag = job.get("memory_tag")
        if not tag:
            continue
        counts[tag] = counts.get(tag, 0) + 1
    return counts

def _memory_tag_available(
    tag: Optional[str],
    limits: dict[str, int],
    counts: dict[str, int],
) -> bool:
    if not tag:
        return True
    if tag not in limits:
        return True
    return counts.get(tag, 0) < limits[tag]

def _reserved_gpus(running: list[dict]) -> set[int]:
    reserved: set[int] = set()
    for job in running:
        for gpu in job.get("gpus_assigned", []):
            reserved.add(gpu)
    return reserved

def _write_pid(pid: int) -> None:
    with open(_pid_path(), "w") as handle:
        handle.write(str(pid))

def _read_pid() -> Optional[int]:
    try:
        with open(_pid_path(), "r") as handle:
            data = handle.read().strip()
            return int(data) if data else None
    except FileNotFoundError:
        return None
    except ValueError:
        return None

def _clear_pid() -> None:
    try:
        os.remove(_pid_path())
    except FileNotFoundError:
        pass

def main() -> None:
    run_daemon_forever()

if __name__ == "__main__":
    main()
