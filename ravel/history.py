"""Who did what to a job, and when: its activity history.

Each event is stored in the ``job_events`` table (see store.py) as an action,
the actor who did it, a time and a few details. This module names the actions
and turns events into plain lines like "Stopped by maya at 14:02".

Actions nobody asked for (a timeout, an automatic retry, recovery after a
restart) are recorded with the actor "ravel" (store.RAVEL_ACTOR).
"""
from datetime import datetime
from typing import Dict, List, Optional

from . import store
from .store import CLI_OWNER, EARLIER_JOBS_OWNER, RAVEL_ACTOR

# --- Actions ---------------------------------------------------------------
# By an actor:
SUBMITTED = "submitted"
STOPPED = "stopped"
CANCELED = "canceled"
CANCEL_UNDONE = "cancel_undone"
RERUN = "rerun"  # on the old job; the new job's "submitted" says what it reruns
REMOVED = "removed"
RESTORED = "restored"
# By ravel:
TIMED_OUT = "timed_out"
RETRIED = "retried"  # automatic retry after a failure
REQUEUED = "requeued"  # recovery: claimed but never started before a restart
ADOPTED = "adopted"  # recovery: still running after a restart, watched again
RECOVERED = "recovered"  # recovery: ended while no daemon was watching

ACTIONS = {
    SUBMITTED, STOPPED, CANCELED, CANCEL_UNDONE, RERUN, REMOVED, RESTORED,
    TIMED_OUT, RETRIED, REQUEUED, ADOPTED, RECOVERED,
}

def record(job_id: str, action: str, actor: str, **detail) -> None:
    """Record that ``actor`` did ``action`` to a job, now."""
    if action not in ACTIONS:
        raise ValueError(f"unknown job action {action!r}")
    store.add_job_event(job_id, action, actor, detail or None)


def job_history(job_id: str, now: Optional[datetime] = None) -> List[Dict]:
    """A job's events, oldest first, each with its line of ``text``."""
    now = now or datetime.now()
    return [
        {**event, "text": describe(event, now)}
        for event in store.list_job_events(job_id)
    ]


# --- Wording ---------------------------------------------------------------

def describe(event: Dict, now: Optional[datetime] = None) -> str:
    """One plain line for an event, like "Stopped by maya at 14:02"."""
    action = event["action"]
    detail = event.get("detail") or {}
    who = by(event["actor"])
    when = at_time(event["at"], now or datetime.now())

    if action == SUBMITTED:
        line = f"Submitted{who} {when}"
        if detail.get("rerun_of"):
            line += f", rerunning job {detail['rerun_of']}"
        elif detail.get("retry_of"):
            line += f", retrying job {detail['retry_of']}{_attempt(detail)}"
        return line
    if action == STOPPED:
        return f"Stopped{who} {when}"
    if action == CANCELED:
        return f"Canceled{who} {when}"
    if action == CANCEL_UNDONE:
        return f"Cancel undone{who} {when}"
    if action == RERUN:
        return f"Rerun{who} {when} as job {detail.get('new_job', '?')}"
    if action == REMOVED:
        return f"Removed{who} {when}"
    if action == RESTORED:
        return f"Restored{who} {when}"
    if action == TIMED_OUT:
        limit = detail.get("limit")
        after = f", after its time limit of {format_duration(limit)}" if limit else ""
        return f"Timed out{who} {when}{after}"
    if action == RETRIED:
        return f"Retried{who} {when} as job {detail.get('new_job', '?')}{_attempt(detail)}"
    if action == REQUEUED:
        return f"Put back in the queue{who} {when}: it hadn't started when ravel restarted"
    if action == ADOPTED:
        return f"Picked up again{who} {when}: it kept running while ravel restarted"
    if action == RECOVERED:
        if detail.get("lost"):
            return (
                f"Marked failed{who} {when}: it ended while ravel wasn't running, "
                "without recording how"
            )
        return f"Finish recorded{who} {when}: it ended while ravel wasn't running"
    return f"{action.replace('_', ' ').capitalize()}{who} {when}"


def by(actor: str) -> str:
    """" by maya", " from the command line", or "" for earlier jobs."""
    if actor == CLI_OWNER:
        return " from the command line"
    if actor == EARLIER_JOBS_OWNER or not actor:
        return ""  # from before ravel recorded who started jobs
    return f" by {actor}"


def at_time(at: str, now: Optional[datetime] = None) -> str:
    """"at 14:02" today, "on 3 Dec at 14:02" this year, else with the year too."""
    now = now or datetime.now()
    try:
        moment = datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return "at an unknown time"
    clock = f"{moment:%H:%M}"
    if moment.date() == now.date():
        return f"at {clock}"
    if moment.year == now.year:
        return f"on {moment.day} {moment:%b} at {clock}"
    return f"on {moment.day} {moment:%b} {moment.year} at {clock}"


def since(at: str, now: Optional[datetime] = None) -> str:
    """at_time() to follow "since": "14:02" today, else "3 Dec at 14:02"."""
    text = at_time(at, now)
    return text[3:] if text.startswith(("at ", "on ")) else text


def _attempt(detail: Dict) -> str:
    attempt, of = detail.get("attempt"), detail.get("of")
    return f" (retry {attempt} of {of})" if attempt and of else ""


def format_duration(seconds) -> str:
    """90 → "1m 30s", 1800 → "30m", 5400 → "1h 30m"."""
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        return str(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [f"{n}{unit}" for n, unit in ((hours, "h"), (minutes, "m"), (secs, "s")) if n]
    return " ".join(parts) or "0s"
