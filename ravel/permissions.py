"""Who may do what to jobs.

Every web endpoint that starts or changes a job asks here first, on the
server; hiding a button in the page is only a convenience. The rules:

- Anyone signed in can start a job from a recipe.
- Power users and admins can also start a job from a command they type.
- Members can give a job a priority up to 5; power users and admins, any.
- The owner of a job can stop, cancel, undo a cancel, rerun or remove it.
- Someone who removed their own job can undo that for 10 seconds.
- Admins can do all of that to any job, and they alone can restore a
  removed job after those 10 seconds, or one someone else removed.

The command line is not checked: anyone with a shell on the machine can
already run, stop or kill anything ravel runs.

Each check returns None when the action is allowed, or the reason it isn't
in plain words, ready to show to the actor.
"""

from datetime import datetime, timedelta
from typing import Dict, Optional

from . import accounts, store

# What starting a job is made from.
RECIPE = "recipe"
COMMAND = "command"
START_KINDS = (RECIPE, COMMAND)

# Actions on a job that already exists, and how a refusal names each one.
STOP = "stop"
CANCEL = "cancel"
UNDO_CANCEL = "undo-cancel"
RERUN = "rerun"
REMOVE = "remove"
RESTORE = "restore"
JOB_ACTIONS = {
    STOP: "stop",
    CANCEL: "cancel",
    UNDO_CANCEL: "undo the cancel of",
    RERUN: "rerun",
    REMOVE: "remove",
    RESTORE: "restore",
}
ADMIN_ONLY_ACTIONS = {RESTORE}

NOT_SIGNED_IN_MESSAGE = "Please sign in again."
UNKNOWN_ROLE_MESSAGE = (
    "Your account has a role ravel doesn't recognise, so it can't do this. "
    "Ask your admin to check your account."
)
COMMAND_REFUSED_MESSAGE = (
    "Only power users and admins can type their own commands. Pick a recipe "
    "instead, or ask your admin to make you a power user."
)
_NO_ACCOUNT_REASONS = {
    store.CLI_OWNER: "it was started from the command line without a ravel account",
    store.EARLIER_JOBS_OWNER: "it was started before ravel recorded who starts jobs",
}


# Members may move their own jobs up the queue a little, not past everyone.
MEMBER_MAX_PRIORITY = 5


class PermissionDenied(Exception):
    """An actor may not do something. The message says why, in plain words."""


def start_problem(actor: Optional[Dict], kind: str) -> Optional[str]:
    """Why ``actor`` may not start a job of this kind, or None if they may."""
    if kind not in START_KINDS:
        raise ValueError(f"unknown kind of job: {kind!r}")
    problem = _actor_problem(actor)
    if problem:
        return problem
    if kind == COMMAND and actor["role"] == accounts.MEMBER:
        return COMMAND_REFUSED_MESSAGE
    return None


def priority_problem(actor: Optional[Dict], priority: int) -> Optional[str]:
    """Why ``actor`` may not give a job this priority, or None if they may."""
    problem = _actor_problem(actor)
    if problem:
        return problem
    if actor["role"] == accounts.MEMBER and priority > MEMBER_MAX_PRIORITY:
        return (
            f"Members can set priority up to {MEMBER_MAX_PRIORITY}. "
            "Ask a power user or admin if this job needs to go sooner."
        )
    return None


def job_action_problem(actor: Optional[Dict], job: Dict, action: str) -> Optional[str]:
    """Why ``actor`` may not do ``action`` to ``job``, or None if they may."""
    if action not in JOB_ACTIONS:
        raise ValueError(f"unknown job action: {action!r}")
    problem = _actor_problem(actor)
    if problem:
        return problem
    if actor["role"] == accounts.ADMIN:
        return None

    verb = JOB_ACTIONS[action]
    if action == RESTORE and _can_undo_remove(actor, job):
        return None
    if action in ADMIN_ONLY_ACTIONS:
        return f"Only an admin can {verb} jobs."
    owner = job.get("owner") or ""
    if owner and owner.lower() == actor["username"].lower():
        return None
    if owner in _NO_ACCOUNT_REASONS or not owner:
        reason = _NO_ACCOUNT_REASONS.get(owner, "nobody owns it")
        return f"Only an admin can {verb} this job, because {reason}."
    return f"Only {owner} or an admin can {verb} this job."


def _can_undo_remove(actor: Dict, job: Dict) -> bool:
    """True if the actor removed this job of their own just now."""
    me = actor["username"].lower()
    if not job.get("removed_at") or me != (job.get("owner") or "").lower() or me != (job.get("removed_by") or "").lower():
        return False
    window = timedelta(seconds=store.UNDO_REMOVE_SECONDS + store.UNDO_SLACK_SECONDS)
    return datetime.now() - datetime.fromisoformat(job["removed_at"]) < window


def check_start(actor: Optional[Dict], kind: str) -> None:
    problem = start_problem(actor, kind)
    if problem:
        raise PermissionDenied(problem)


def check_job_action(actor: Optional[Dict], job: Dict, action: str) -> None:
    problem = job_action_problem(actor, job, action)
    if problem:
        raise PermissionDenied(problem)


def _actor_problem(actor: Optional[Dict]) -> Optional[str]:
    """Fail closed on anything but a signed-in actor with a known role."""
    if not actor or not actor.get("username"):
        return NOT_SIGNED_IN_MESSAGE
    if actor.get("role") not in accounts.ROLES:
        return UNKNOWN_ROLE_MESSAGE
    return None
