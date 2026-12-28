import errno
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from typing import Mapping, Optional

from . import explain, gpu_limits, history, procs, queue_order, runner
from .store import (
    MAX_WORKERS_META,
    CLI_OWNER,
    RAVEL_ACTOR,
    add_job,
    db_path,
    get_job,
    job_exit_path,
    job_log_path,
    list_jobs,
    list_ready_jobs,
    mark_blocked_jobs_due_to_failed_deps,
    purge_removed_jobs,
    read_log_tail,
    requeue_unstarted_job,
    set_job_finished,
    set_meta,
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


PURGE_INTERVAL_SECONDS = 3600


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
            try:
                proc = psutil.Process(pid)
                proc.terminate()
                proc.wait(timeout=10)
            except psutil.NoSuchProcess:
                raise ProcessLookupError(pid) from None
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
    recovered = recover_running_jobs()
    for kind, job_ids in recovered.items():
        if job_ids:
            console.print(f"[yellow]Recovery: {kind} {', '.join(job_ids)}[/]")
    max_workers = _get_max_workers()
    set_meta(MAX_WORKERS_META, str(max_workers))  # so pages can say why a job waits
    executor = ThreadPoolExecutor(max_workers=max_workers)
    active: set[Future] = set()
    next_purge = 0.0
    while True:
        if time.time() >= next_purge:
            # Jobs removed more than RESTORE_DAYS ago can't be restored any more.
            purge_removed_jobs()
            next_purge = time.time() + PURGE_INTERVAL_SECONDS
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
    if active_futures is None:
        active_futures = set()
    if executor is None and not inline:
        executor = ThreadPoolExecutor(max_workers=max_workers)

    mark_blocked_jobs_due_to_failed_deps()

    did_work = False
    running = list_jobs(["running"])
    # Every job this daemon has started is already 'running' in the store
    # (claimed before it's submitted), and so are adopted jobs, so the store's
    # count alone is the number of busy slots. Adding len(active_futures)
    # would count each of this daemon's jobs twice.
    slots = max(0, max_workers - len(running))
    if slots <= 0:
        return False

    memory_limits = _parse_memory_limits(os.getenv("RAVEL_MEMORY_LIMITS", ""))
    running_by_tag = _count_running_by_memory_tag(running)
    reserved_gpus = _reserved_gpus(running)

    usage = gpu_limits.Usage(running)
    # Try only the first few jobs in line. Ones held back by their owner's GPU
    # limit don't count, or a long queue of them would block everyone behind.
    tries = slots * 2

    line = queue_order.Line(list_ready_jobs(), running)
    for job in line:
        if slots <= 0 or tries <= 0:
            break
        if usage.hold(job):
            continue
        tries -= 1
        if not _memory_tag_available(job.get("memory_tag"), memory_limits, running_by_tag):
            continue
        free = get_free_gpus(job["gpus"], reserved=reserved_gpus)
        if len(free) < job["gpus"]:
            continue
        if not try_claim_job(job["id"], free):
            continue

        reserved_gpus.update(free)
        usage.add(job)
        line.started(job)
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
    if os.name == "nt":
        # Logs are read as UTF-8, but Python writes redirected output in the
        # Windows code page unless told otherwise.
        env.setdefault("PYTHONIOENCODING", "utf-8")

    log_path = job_log_path(job_id)
    exit_path = job_exit_path(job_id)
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    _remove_quietly(exit_path)

    timeout = job.get("timeout")
    timed_out = False

    try:
        with open(log_path, "w", buffering=1) as log_file:
            proc = procs.spawn_job(
                job["command"],
                exit_path,
                log_file,
                cwd=job.get("cwd") or None,
                env=env,
            )
            if not set_job_pid(job_id, proc.pid, procs.process_create_time(proc.pid)):
                # `ravel stop` marked the job stopped before its PID was
                # recorded, so nobody else knows to kill it.
                procs.kill_tree(proc.pid)
                proc.kill()
            try:
                returncode = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                procs.kill_tree(proc.pid)
                proc.kill()
                proc.wait()
                timed_out = True
                returncode = None
    except Exception as exc:
        # The job's page says what happened in plain words; the details go here,
        # in daemon.log, under the job's ID.
        print(f"job {job_id}: ravel couldn't run it", file=sys.stderr)
        traceback.print_exc()
        _finish_job(job, None, stderr=_why_not_run(job, exc), read_output=False)
        return

    if timed_out:
        _finish_job(job, None, stderr=f"timed out after {timeout}s", event=_timed_out(timeout))
    else:
        # Prefer the wrapper's record of the command's own exit code.
        recorded = runner.read_exit_code(exit_path)
        _finish_job(job, recorded if recorded is not None else returncode)


def _why_not_run(job: dict, exc: Exception) -> str:
    """Plain words for a job ravel itself couldn't run (see explain.py)."""
    cwd = job.get("cwd")
    if cwd and not os.path.isdir(cwd):
        why = f"Its working folder, {cwd}, isn't there any more."
    elif cwd and not os.access(cwd, os.R_OK | os.X_OK):
        why = f"ravel isn't allowed to open its working folder, {cwd}."
    elif isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        why = "The disk ravel uses is full."
    elif isinstance(exc, OSError) and (exc.errno == errno.E2BIG or getattr(exc, "winerror", None) == 206):
        why = "Its command is too long for this machine."
    else:
        return "couldn't start"  # explain.py points at daemon.log
    return explain.COULD_NOT_RUN + why


def _finish_job(
    job: dict,
    returncode: Optional[int],
    stderr: str = "",
    read_output: bool = True,
    event: Optional[tuple[str, dict]] = None,
) -> None:
    """Record a job's outcome, then apply its retry policy if it failed.

    ``event`` is ravel's (action, detail) for the job's history, such as a
    timeout. It's recorded only if this call set the outcome, so a job someone
    stopped first isn't also shown as timed out.
    """
    job_id = job["id"]
    # Store only the end of the output; the full log stays on disk.
    stdout = read_log_tail(job_log_path(job_id)) if read_output else ""

    status = "done" if returncode == 0 and not stderr else "failed"
    applied = set_job_finished(
        job_id=job_id,
        status=status,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )
    _remove_quietly(job_exit_path(job_id))
    if not applied:
        # `ravel stop` already gave the job its final status. Keep that
        # status, save the output, and don't retry a job the user stopped.
        set_stopped_job_exit(job_id, returncode, stdout)
        return
    if event:
        action, detail = event
        history.record(job_id, action, RAVEL_ACTOR, **detail)

    if status == "failed":
        retry_count = job.get("retry_count", 0)
        max_retries = job.get("max_retries", 0)
        if retry_count < max_retries:
            attempt = {"attempt": retry_count + 1, "of": max_retries}
            new_job_id = add_job(
                job["command"],
                gpus=job["gpus"],
                priority=job["priority"],
                memory_tag=job.get("memory_tag"),
                cwd=job.get("cwd"),
                retried_from=job_id,
                timeout=job.get("timeout"),
                max_retries=max_retries,
                retry_count=retry_count + 1,
                owner=job.get("owner") or CLI_OWNER,
                recipe=job.get("recipe"),
                recipe_values=job.get("recipe_values"),
                submitted_by=RAVEL_ACTOR,
                submit_detail={"retry_of": job_id, **attempt},
            )
            history.record(job_id, history.RETRIED, RAVEL_ACTOR, new_job=new_job_id, **attempt)


def _timed_out(limit: Optional[int]) -> tuple[str, dict]:
    return history.TIMED_OUT, {"limit": limit}


# --- Recovery after the daemon restarts ----------------------------------

LOST_JOB_MESSAGE = (
    "lost: the daemon stopped while this job was running, and the job ended "
    "without recording an exit status"
)


def recover_running_jobs(watch: bool = True) -> dict[str, list[str]]:
    """Reconcile jobs left 'running' by a daemon that is no longer alive.

    Call once at daemon startup, before scheduling anything. For each job:
    - never started (no PID): put back in the queue;
    - still running: adopt it, i.e. watch it until it ends (and enforce its
      timeout), keeping its GPUs reserved meanwhile;
    - ended while no daemon was watching: finish it from the exit code the
      wrapper recorded, or mark it failed if there is none. Failed jobs follow
      their retry policy as usual.
    """
    summary: dict[str, list[str]] = {"requeued": [], "adopted": [], "finished": []}
    for job in list_jobs(["running"]):
        job_id = job["id"]
        if not job.get("pid"):
            if requeue_unstarted_job(job_id):
                history.record(job_id, history.REQUEUED, RAVEL_ACTOR)
                summary["requeued"].append(job_id)
            continue
        if procs.is_job_process(job["pid"], job.get("pid_created")):
            history.record(job_id, history.ADOPTED, RAVEL_ACTOR)
            summary["adopted"].append(job_id)
            if watch:
                threading.Thread(
                    target=_watch_adopted_job,
                    args=(job,),
                    name=f"ravel-adopted-{job_id}",
                    daemon=True,
                ).start()
            continue
        _finish_ended_job(job)
        summary["finished"].append(job_id)
    return summary


def _finish_ended_job(job: dict, after_restart: bool = True) -> None:
    """Finish a job whose process ended while no daemon was waiting on it.

    After a restart, ravel records in the job's history that it recorded the
    finish. For a job this daemon adopted and watched to the end, there's only
    something to say if the wrapper left no exit code.
    """
    returncode = runner.read_exit_code(job_exit_path(job["id"]))
    if returncode is None:
        _finish_job(job, None, stderr=LOST_JOB_MESSAGE, event=(history.RECOVERED, {"lost": True}))
    else:
        _finish_job(job, returncode, event=(history.RECOVERED, {}) if after_restart else None)


def _watch_adopted_job(job: dict, poll_interval: float = 1.0) -> None:
    """Wait for a job this daemon didn't start (so can't wait() on) to end."""
    pid, pid_created = job["pid"], job.get("pid_created")
    timeout = job.get("timeout")
    deadline = None
    if timeout and job.get("started_at"):
        started = datetime.fromisoformat(job["started_at"]).timestamp()
        deadline = started + timeout

    while procs.is_job_process(pid, pid_created):
        if deadline is not None and time.time() >= deadline:
            procs.kill_tree(pid)
            _finish_job(job, None, stderr=f"timed out after {timeout}s", event=_timed_out(timeout))
            return
        time.sleep(poll_interval)
    _finish_ended_job(job, after_restart=False)


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass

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
