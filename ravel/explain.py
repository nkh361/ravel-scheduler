"""A job's status in plain words, with the reason: what the web UI shows at
the top of a job's page.

``explain(job)`` returns ``{"state", "label", "reason", "tone"}``:
- ``state`` is the job's status (or ``removed``), for code;
- ``label`` is a word or two for people, like "Waiting" or "Failed";
- ``reason`` says why, and what to do next when there's something to do;
- ``tone`` is ``waiting``, ``active``, ``good``, ``bad`` or ``neutral``, for colour;
- ``next_step``, for a failed job only, is what to try now.
"""
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from . import cmdline, gpu_limits, history, queue_order, recipes, store
from .history import at_time, by, format_duration, since

LABELS = {
    "queued": ("Waiting", "waiting"),
    "blocked": ("Can't run", "bad"),
    "running": ("Running", "active"),
    "done": ("Finished", "good"),
    "failed": ("Failed", "bad"),
    "stopped": ("Stopped", "neutral"),
    "canceled": ("Canceled", "neutral"),
}

NAME_CHARS = 60

# How the daemon marks a job it couldn't run; plain words follow. Jobs from
# earlier versions hold raw error text instead, which isn't shown.
COULD_NOT_RUN = "couldn't run: "

# Exit codes with a well-known meaning (see ravel/runner.py).
COULD_NOT_START = 127
NOT_EXECUTABLE = 126
SIGNAL_NAMES = {2: "an interrupt (SIGINT)", 9: "SIGKILL", 15: "SIGTERM", 6: "SIGABRT", 11: "a crash (SIGSEGV)"}


def explain(job: Dict, now: Optional[datetime] = None, daemon_running: Optional[bool] = None, viewer: str = "") -> Dict:
    """``viewer`` is who will read it, to say "you" to a job's own owner.
    ``daemon_running`` is looked up when not given; it matters only for waiting jobs."""
    now = now or datetime.now()
    status = job["status"]
    label, tone = LABELS.get(status, (status.capitalize(), "neutral"))
    events = store.list_job_events(job["id"])
    reason = _REASONS.get(status, lambda j, e, n, d: "")(job, events, now, daemon_running)
    if status == "queued" and not reason:
        reason = _in_line(job, viewer)
    if job.get("removed_at"):
        until = datetime.fromisoformat(job["removed_at"]) + timedelta(days=store.RESTORE_DAYS)
        removed = (
            f"Removed{by(job.get('removed_by') or '')} {at_time(job['removed_at'], now)}. "
            f"An admin can restore it until {until.day} {until:%b}."
        )
        return {"state": "removed", "label": "Removed", "reason": f"{removed} {reason}".strip(), "tone": "neutral"}
    result = {"state": status, "label": label, "reason": reason, "tone": tone}
    if status == "failed":
        result["next_step"] = _next_step(job, events)
    return result


def short_reason(job: Dict) -> str:
    """Why a failed job failed, in a few words for a list; "" if there's nothing short to say."""
    stderr = job.get("stderr") or ""
    code = job.get("returncode")
    if stderr.startswith("timed out after"):
        return "ran past its time limit"
    if stderr.startswith("lost:"):
        return "ended without saying how"
    if code in (COULD_NOT_START, NOT_EXECUTABLE) or (code is None and stderr):
        return "couldn't be started"
    return ""


def job_name(job: Dict, book: Optional[recipes.RecipeBook] = None) -> str:
    """What people call a job: its recipe's name, or the command it runs.
    Pass ``book`` when naming many jobs, so the recipes are only read once."""
    if job.get("recipe"):
        recipe = (book or recipes.load_recipes()).get(job["recipe"])
        return recipe.name if recipe else job["recipe"]
    text = cmdline.join(job["command"])
    return text if len(text) <= NAME_CHARS else text[: NAME_CHARS - 1] + "…"


# --- One reason per status ---------------------------------------------------

def _queued(job: Dict, events: List[Dict], now: datetime, daemon_running: Optional[bool]) -> str:
    unfinished = [d for d in _deps(job) if d["status"] != "done"]
    if unfinished:
        return f"Waits for {_list(_dep_text(d) for d in unfinished)} to finish."
    if daemon_running is None:
        from .daemon import daemon_running as _running

        daemon_running = _running()
    if not daemon_running:
        return (
            "ravel's scheduler isn't running, so nothing will start. Start it with "
            "`ravel daemon start`, or submit a job from the web page, which starts it."
        )
    return ""  # it's in line: see _in_line


def _in_line(job: Dict, viewer: str) -> str:
    spot = queue_order.queue().get(job["id"])
    if spot and spot.hold:
        return gpu_limits.reason(spot.hold, viewer)
    ahead = spot.ahead if spot else 0
    gpus = job.get("gpus") or 0
    full = _all_slots_busy() if ahead == 0 else ""
    if full:
        return f"It's next in line. {full}"
    need = f" It needs {gpus} free GPU{'s' if gpus != 1 else ''}." if gpus else ""
    if ahead == 0:
        return f"It's next in line.{need}"
    line = f"{ahead} job{'s are' if ahead != 1 else ' is'} ahead of it."
    if spot.passed:
        line += " People take turns, so a newer job can go first."
    if not gpus:
        return line
    return f"Waiting for {'a free GPU' if gpus == 1 else f'{gpus} free GPUs'}: {line}"


def _all_slots_busy() -> str:
    """Said when as many jobs run as the scheduler allows: free GPUs don't help then."""
    try:
        most = int(store.get_meta(store.MAX_WORKERS_META) or 0)
    except ValueError:
        return ""
    if not most or len(store.list_jobs(["running"])) < most:
        return ""
    if most == 1:
        return "ravel runs one job at a time here, so it waits for the running job to end."
    return f"ravel runs up to {most} jobs at a time here, so it waits for one of them to end."


def _blocked(job: Dict, events: List[Dict], now: datetime, daemon_running: Optional[bool]) -> str:
    if job.get("stderr") == "dependency was cleared before it completed":
        return "A job it depends on was cleared before it finished, so it can't run. Rerun it without that dependency."
    stuck = [d for d in _deps(job) if d["status"] in ("failed", "blocked", "stopped", "canceled")]
    if not stuck:
        return "A job it depends on didn't finish, so it can't run."
    names = _list(_dep_text(d) for d in stuck)
    return f"It depends on {names}, so it can't run. Rerun {'that job' if len(stuck) == 1 else 'those jobs'}, then rerun this one."


def _running(job: Dict, events: List[Dict], now: datetime, daemon_running: Optional[bool]) -> str:
    started = job.get("started_at")
    parts = []
    if started:
        parts.append(f"Running for {format_duration(_seconds_since(started, now))}, since {since(started, now)}")
    else:
        parts.append("Starting")
    gpus = job.get("gpus_assigned") or []
    if gpus:
        parts[-1] += f", on GPU{'s' if len(gpus) != 1 else ''} {', '.join(map(str, gpus))}"
    line = parts[0] + "."
    if job.get("timeout") and started:
        deadline = datetime.fromisoformat(started) + timedelta(seconds=job["timeout"])
        line += (
            f" ravel will stop it {at_time(deadline.isoformat(), now)} if it's still running "
            f"(time limit {format_duration(job['timeout'])})."
        )
    return line


def _done(job: Dict, events: List[Dict], now: datetime, daemon_running: Optional[bool]) -> str:
    took = _took(job)
    return f"It finished successfully {at_time(job.get('finished_at'), now)}{took}."


def _failed(job: Dict, events: List[Dict], now: datetime, daemon_running: Optional[bool]) -> str:
    stderr = job.get("stderr") or ""
    code = job.get("returncode")
    if stderr.startswith("timed out after"):
        limit = format_duration(job.get("timeout")) if job.get("timeout") else "its time limit"
        why = f"It ran past its time limit of {limit}, so ravel stopped it."
    elif stderr.startswith("lost:"):
        why = "It ended while ravel's scheduler wasn't running, and didn't record how it ended."
    elif code == COULD_NOT_START:
        why = (
            "Its command couldn't be started (exit code 127). Check the program's name and "
            "that it's installed; the log says more."
        )
    elif code == NOT_EXECUTABLE:
        why = "Its command isn't allowed to run (exit code 126). Check that the file is a program you can run."
    elif code is not None and code < 0:
        signal = SIGNAL_NAMES.get(-code, f"signal {-code}")
        why = f"It was ended by {signal}, from outside ravel. It may have run out of memory."
    elif code is not None:
        why = f"Its command exited with code {code}. The end of its log usually says why."
    elif stderr:
        why = stderr[len(COULD_NOT_RUN):] if stderr.startswith(COULD_NOT_RUN) else "ravel couldn't start it."
    else:
        why = "It didn't finish successfully."
    return why + _retry_note(events)


def _next_step(job: Dict, events: List[Dict]) -> str:
    retried = _last(events, history.RETRIED)
    if retried:
        return f"See how job {retried['detail'].get('new_job', '?')} goes before running this again."
    stderr = job.get("stderr") or ""
    code = job.get("returncode")
    if stderr.startswith("timed out after"):
        return "Run it again with a longer time limit, or give it less to do."
    if stderr.startswith("lost:"):
        return "Check whether its results are there. If not, run it again."
    if code in (COULD_NOT_START, NOT_EXECUTABLE):
        return "Fix the command, then run it again. If it came from a recipe, ask an admin to fix the recipe."
    if code is not None and code < 0:
        return "Run it again. If it's ended the same way, give it less to do at once so it needs less memory."
    if code is not None:
        return "Look for an error in the last lines of its log, fix the cause, then run it again."
    if stderr.startswith(COULD_NOT_RUN):
        return "Fix that, then run it again."
    return f"Run it again. If that fails too, ask an admin to look for job {job['id']} in ravel's scheduler log, daemon.log."


def _stopped(job: Dict, events: List[Dict], now: datetime, daemon_running: Optional[bool]) -> str:
    event = _last(events, history.STOPPED)
    if event:
        return f"Stopped{by(event['actor'])} {at_time(event['at'], now)}{_took(job)}."
    return f"Someone stopped it {at_time(job.get('finished_at'), now)}."


def _canceled(job: Dict, events: List[Dict], now: datetime, daemon_running: Optional[bool]) -> str:
    event = _last(events, history.CANCELED)
    who = f"{by(event['actor'])} {at_time(event['at'], now)}" if event else ""
    line = f"Canceled{who} before it started."
    from .actions import undo_until

    if undo_until(job):
        line += " The cancel can still be undone for a few seconds."
    return line


_REASONS = {
    "queued": _queued,
    "blocked": _blocked,
    "running": _running,
    "done": _done,
    "failed": _failed,
    "stopped": _stopped,
    "canceled": _canceled,
}


# --- Helpers -----------------------------------------------------------------

def _deps(job: Dict) -> List[Dict]:
    deps = []
    for dep_id in store.get_job_deps(job["id"]):
        dep = store.get_job(dep_id)
        deps.append({"id": dep_id, "status": dep["status"] if dep else "cleared", "job": dep})
    return deps


def _dep_text(dep: Dict) -> str:
    """"Feature pipeline (job 1a2b3c4d, running)"."""
    label = LABELS.get(dep["status"], (dep["status"], ""))[0].lower()
    where = f"job {dep['id']}, {label}"
    return f"{job_name(dep['job'])} ({where})" if dep["job"] else where


def _last(events: List[Dict], action: str) -> Optional[Dict]:
    matching = [e for e in events if e["action"] == action]
    return matching[-1] if matching else None


def _retry_note(events: List[Dict]) -> str:
    retried = _last(events, history.RETRIED)
    if retried:
        return f" ravel retried it as job {retried['detail'].get('new_job', '?')}."
    return ""


def _took(job: Dict) -> str:
    """", after 3m" when the job has both a start and a finish time."""
    started, finished = job.get("started_at"), job.get("finished_at")
    if not started or not finished:
        return ""
    seconds = (datetime.fromisoformat(finished) - datetime.fromisoformat(started)).total_seconds()
    return f", after {format_duration(max(0, int(seconds)))}"


def _seconds_since(at: str, now: datetime) -> int:
    return max(0, int((now - datetime.fromisoformat(at)).total_seconds()))


def _list(items) -> str:
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]
