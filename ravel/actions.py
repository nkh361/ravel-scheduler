"""What an actor can do to a job that already exists: stop, cancel, undo a
cancel, remove, restore, and get a pre-filled form to rerun it.

The command line and the web UI both come here. Permissions are not checked
here: the web UI checks them first (ravel/permissions.py), and the command
line isn't limited. Every change is made in one conditional UPDATE in the
store, so if the job moved on in the meantime (the daemon started it,
someone else stopped it) the action is refused with the reason instead of
overwriting what happened. Each action that changes a job records who did it
in the job's history.
"""
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from . import cmdline, history, jobspec, permissions, procs, store

STOP_GRACE_SECONDS = 10  # after asking nicely, how long before forcing a job to end


class ActionRefused(Exception):
    """The action can't be done to the job as it is now; the message says why
    and what to do instead. ``status`` is the HTTP status the web UI answers."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass
class Outcome:
    message: str
    ok: bool = True  # False: the job's status changed, but something went wrong after
    extra: Dict = field(default_factory=dict)
    problem: Optional[Exception] = None  # what went wrong, for the log; never shown


def _job(job_id: str) -> Dict:
    job = store.get_job(job_id)
    if not job:
        raise ActionRefused(f"There's no job {job_id}. It may have been cleared.", status=404)
    return job


# How a refusal says what state a job is in: never ravel's own status words.
_IN_WORDS = {
    "queued": "it's still waiting to start",
    "blocked": "it can't start, because a job it depends on didn't finish",
    "done": "it has already finished",
    "failed": "it has already ended, with an error",
    "stopped": "it has already been stopped",
    "canceled": "it was canceled before it started",
}


def _in_words(job: Optional[Dict]) -> str:
    return _IN_WORDS.get(job["status"], "it has already ended") if job else "it's gone"


def _not_removed(job: Dict) -> None:
    if job.get("removed_at"):
        raise ActionRefused(f"Job {job['id']} was removed. An admin can restore it first.")


def available(job: Dict) -> List[str]:
    """The actions the job's state allows now, before permissions: what the
    web UI may offer as buttons once permissions.job_action_problem agrees."""
    if job.get("removed_at"):
        return [permissions.RERUN, permissions.RESTORE]
    status = job["status"]
    if status == "running":
        return [permissions.STOP, permissions.RERUN]
    if status in ("queued", "blocked"):
        return [permissions.CANCEL, permissions.RERUN]
    if status == "canceled" and undo_until(job):
        return [permissions.UNDO_CANCEL, permissions.RERUN, permissions.REMOVE]
    return [permissions.RERUN, permissions.REMOVE]


def unavailable_reason(job: Dict, action: str) -> Optional[str]:
    """Why the job's state doesn't allow ``action`` now, or None if it does."""
    if action in available(job):
        return None
    if job.get("removed_at"):
        return "This job was removed. An admin can restore it first."
    status = job["status"]
    if action == permissions.STOP:
        return "It hasn't started yet. Cancel it instead." if status in ("queued", "blocked") else "It isn't running any more."
    if action == permissions.CANCEL:
        return "It has already started. Stop it instead." if status == "running" else "It has already ended."
    if action == permissions.UNDO_CANCEL:
        if status == "canceled":
            return f"A cancel can only be undone for {store.UNDO_CANCEL_SECONDS} seconds. Run it again instead."
        return "It isn't canceled."
    if action == permissions.REMOVE:
        return "It hasn't ended yet."
    return "It isn't removed."


# --- Stop --------------------------------------------------------------------

def stop(job_id: str, actor: str, wait: bool = True) -> Outcome:
    """Stop a running job: mark it stopped first, then end its process.

    The daemon only records a final status while the job is still running, so
    once the stopped status lands it can't be overwritten as failed or retried
    (see #16). With ``wait``, returns once the process has ended (forcing it
    after STOP_GRACE_SECONDS); without, asks it to end and forces it from a
    background thread, so a web request doesn't wait.
    """
    job = _job(job_id)
    _not_removed(job)
    if job["status"] != "running":
        hint = " Cancel it instead." if job["status"] in ("queued", "blocked") else ""
        raise ActionRefused(f"Job {job_id} isn't running: {_in_words(job)}.{hint}")
    pid = job.get("pid")

    if not store.set_job_finished(job_id, "stopped", None, "", "stopped by user"):
        raise ActionRefused(f"There's nothing to stop in job {job_id}: {_in_words(store.get_job(job_id))}.")
    history.record(job_id, history.STOPPED, actor)

    if not pid:
        # Claimed but its process hasn't started yet; the daemon sees the
        # stopped status and won't start it (or kills it straight away).
        return Outcome(f"Stopped {job_id} before its process started.")

    pid_created = job.get("pid_created")
    if not procs.is_job_process(pid, pid_created):
        return Outcome(f"Stopped {job_id} (its process had already exited).")

    try:
        # Ask nicely: the job wrapper passes SIGTERM on to the command.
        procs.request_stop(pid)
        if not wait:
            threading.Thread(
                target=_force_stop_if_needed, args=(pid, pid_created), name=f"ravel-stop-{job_id}", daemon=True
            ).start()
            return Outcome(f"Stopped {job_id}.")
        if _wait_for_exit(pid, pid_created, STOP_GRACE_SECONDS):
            return Outcome(f"Stopped {job_id}.")
        # Then force it, along with any processes the job started.
        procs.kill_tree(pid)
        if _wait_for_exit(pid, pid_created, STOP_GRACE_SECONDS):
            return Outcome(f"Killed {job_id} (it didn't exit within {STOP_GRACE_SECONDS}s).")
        raise OSError("process still running after SIGKILL")
    except OSError as exc:
        end = f"taskkill /F /T /PID {pid}" if cmdline.IS_WINDOWS else f"kill -9 {pid}"
        return Outcome(
            f"Marked {job_id} stopped, but its process is still running and ravel couldn't end it. "
            f"On the machine ravel runs on, end it with: {end}",
            ok=False,
            problem=exc,
        )


def _force_stop_if_needed(pid: int, pid_created: Optional[float]) -> None:
    if _wait_for_exit(pid, pid_created, STOP_GRACE_SECONDS):
        return
    try:
        procs.kill_tree(pid)
    except OSError:
        pass


def _wait_for_exit(pid: int, pid_created: Optional[float], timeout: float) -> bool:
    deadline = time.time() + timeout
    while procs.is_job_process(pid, pid_created):
        if time.time() >= deadline:
            return False
        time.sleep(0.05)
    return True


# --- Cancel and undo ---------------------------------------------------------

def cancel(job_id: str, actor: str) -> Outcome:
    """Cancel a job that hasn't started (queued or blocked). It can be undone
    for store.UNDO_CANCEL_SECONDS."""
    job = _job(job_id)
    _not_removed(job)
    if not store.cancel_waiting_job(job_id):
        job = _job(job_id)
        if job["status"] == "running":
            raise ActionRefused(f"Job {job_id} has already started. Stop it instead.")
        if job["status"] == "canceled":
            raise ActionRefused(f"Job {job_id} is already canceled.")
        raise ActionRefused(f"There's nothing to cancel in job {job_id}: {_in_words(job)}.")
    history.record(job_id, history.CANCELED, actor)
    seconds = store.UNDO_CANCEL_SECONDS
    return Outcome(
        f"Canceled job {job_id}. You can undo this for {seconds} seconds.",
        extra={"undo_until": undo_until(store.get_job(job_id))},
    )


def undo_until(job: Dict) -> Optional[str]:
    """When a canceled job's cancel stops being undoable, or None if it already has."""
    if job.get("status") != "canceled" or not job.get("canceled_at"):
        return None
    until = datetime.fromisoformat(job["canceled_at"]) + timedelta(seconds=store.UNDO_CANCEL_SECONDS)
    return until.isoformat(timespec="milliseconds") if until > datetime.now() else None


def undo_cancel(job_id: str, actor: str) -> Outcome:
    job = _job(job_id)
    _not_removed(job)
    if job["status"] != "canceled":
        raise ActionRefused(f"Job {job_id} isn't canceled, so there's nothing to undo.")
    if not store.undo_cancel(job_id):
        raise ActionRefused(
            f"It's been more than {store.UNDO_CANCEL_SECONDS} seconds, so this cancel can't be "
            "undone. Rerun the job instead."
        )
    history.record(job_id, history.CANCEL_UNDONE, actor)
    return Outcome(f"Job {job_id} is back in the queue.")


# --- Remove and restore ------------------------------------------------------

def remove(job_id: str, actor: str) -> Outcome:
    """Hide a finished job from the lists; an admin can restore it for store.RESTORE_DAYS."""
    job = _job(job_id)
    if not store.remove_job(job_id, actor):
        job = _job(job_id)
        if job.get("removed_at"):
            raise ActionRefused(f"Job {job_id} is already removed.")
        if job["status"] == "running":
            raise ActionRefused(f"Job {job_id} is still running. Stop it first, then remove it.")
        raise ActionRefused(f"Job {job_id} hasn't run yet. Cancel it first, then remove it.")
    history.record(job_id, history.REMOVED, actor)
    return Outcome(
        f"Removed job {job_id} from the lists. An admin can restore it within {store.RESTORE_DAYS} days."
    )


def restore(job_id: str, actor: str) -> Outcome:
    job = _job(job_id)
    if not job.get("removed_at"):
        raise ActionRefused(f"Job {job_id} isn't removed, so there's nothing to restore.")
    if not store.restore_job(job_id):
        raise ActionRefused(
            f"Job {job_id} was removed more than {store.RESTORE_DAYS} days ago, so it can't be restored."
        )
    history.record(job_id, history.RESTORED, actor)
    return Outcome(f"Restored job {job_id}.")


# --- Rerun -------------------------------------------------------------------

def rerun_form(job: Dict) -> Dict:
    """The new-job form, filled in from ``job``, for the actor to check and send.

    Nothing is queued: the form goes back to ``POST /api/jobs`` as it is or
    changed, with ``rerun_of`` linking the two jobs in their history. It's
    checked against today's recipe and folders, so ``errors`` lists anything
    that would be refused now, like a field the recipe no longer has.

    The web form has no memory tag or dependencies, so a rerun from it starts
    without them.
    """
    timeout = job.get("timeout")
    options = {
        "gpus": job.get("gpus", 1),
        "time_limit": history.format_duration(timeout) if timeout else "",
        "retries": job.get("max_retries") or 0,
        "priority": job.get("priority") or 0,
    }
    if job.get("recipe"):
        kind = "recipe"
        form = {"recipe": job["recipe"], "fields": dict(job.get("recipe_values") or {}), **options}
    else:
        kind = "command"
        form = {"command": cmdline.join(job["command"]), "working_dir": job.get("cwd") or "~", **options}
    errors: List[Dict] = []
    try:
        if kind == "recipe":
            jobspec.recipe_job(form)
        else:
            jobspec.command_job(form)
    except jobspec.JobSpecError as exc:
        errors = exc.errors
    form["rerun_of"] = job["id"]
    if errors:
        message = f"Here's job {job['id']} again. Fix what's marked, then run it."
    else:
        message = f"Here's job {job['id']} again. Change anything you like, then run it."
    return {"kind": kind, "form": form, "errors": errors, "message": message}
