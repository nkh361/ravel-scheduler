"""Per-person GPU limits: how many GPUs one person's running jobs may hold at once.

Admins set them (``accounts.set_gpu_limit``). Nobody has one until then, so
someone alone on a machine can always use every GPU. Jobs without an account
behind them (owner ``cli`` or ``earlier jobs``) have no limit either.

The daemon asks ``Usage.hold(job)`` before it starts a job. The web UI and the
command line use the same class to say why a job waits, so they can't disagree.
"""
from typing import Dict, List, NamedTuple, Optional

from . import accounts, store


class Hold(NamedTuple):
    """Why a job can't start now: its owner would be over their limit."""

    owner: str
    used: int
    limit: int
    needs: int

    @property
    def for_good(self) -> bool:
        """It needs more than the whole limit, so waiting won't help."""
        return self.needs > self.limit


class Spot(NamedTuple):
    """A waiting job's place in line."""

    index: int  # in the order the daemon looks at them
    ahead: int  # jobs that can start before it; ones held by a limit don't count
    hold: Optional[Hold]


class Usage:
    """GPUs each person holds, from the running jobs."""

    def __init__(self, running: List[Dict], limits: Optional[Dict[str, int]] = None):
        self.limits = accounts.gpu_limits() if limits is None else limits
        self._used: Dict[str, int] = {}
        for job in running:
            self.add(job)

    def used(self, owner: Optional[str]) -> int:
        return self._used.get(_key(owner), 0)

    def add(self, job: Dict) -> None:
        """Count a job that's running, or about to."""
        owner = _key(job.get("owner"))
        self._used[owner] = self._used.get(owner, 0) + (job.get("gpus") or 0)

    def hold(self, job: Dict) -> Optional[Hold]:
        needs = job.get("gpus") or 0
        limit = self.limits.get(_key(job.get("owner")))
        if not needs or limit is None:
            return None
        used = self.used(job["owner"])
        return Hold(job["owner"], used, limit, needs) if used + needs > limit else None


def queue() -> Dict[str, Spot]:
    """Every job that's ready to run, by ID, with its place in line."""
    running = store.list_jobs(["running"])
    now = Usage(running)
    later = Usage(running, now.limits)  # as it will be once the jobs ahead have started
    spots, ahead = {}, 0
    for index, job in enumerate(store.list_ready_jobs()):
        spots[job["id"]] = Spot(index, ahead, now.hold(job))
        if not later.hold(job):
            later.add(job)
            ahead += 1
    return spots


def request_problem(owner: str, gpus: int) -> Optional[str]:
    """Why a new job for ``owner`` with this many GPUs could never start, or None."""
    limit = accounts.gpu_limits().get(_key(owner))
    if limit is None or gpus <= limit:
        return None
    if limit == 0:
        return "You can only run jobs that need no GPU, so set GPUs to 0. An admin can change your limit."
    return f"You can use up to {count(limit)} at a time, and this job needs {gpus}. Use fewer, or ask an admin to raise your limit."


def reason(hold: Hold, viewer: str = "") -> str:
    """A held job's page: why it waits and what happens next."""
    mine = _key(hold.owner) == _key(viewer)
    their = "your" if mine else "their"
    if hold.for_good:
        who = "you" if mine else hold.owner
        return (
            f"It needs {count(hold.needs)}, but {who} can use only {hold.limit} at a time, so it can't start. "
            f"Cancel it and run it again with fewer GPUs, or ask an admin to raise {'your' if mine else 'the'} limit."
        )
    who = "You're" if mine else f"{hold.owner} is"
    line = f"{who} using {hold.used} of {their} {count(hold.limit)}"
    if hold.needs > 1:
        line += f", and this job needs {hold.needs}"
    return f"{line}. It can start when enough of {their} running jobs finish."


def short_reason(hold: Hold, viewer: str = "") -> str:
    """The same in a few words, for a list."""
    their = "your" if _key(hold.owner) == _key(viewer) else "their"
    if hold.for_good:
        return f"needs more GPUs than {their} limit of {hold.limit}"
    return f"for {their} GPU limit: using {hold.used} of {hold.limit}"


def count(gpus: int) -> str:
    return f"{gpus} GPU{'' if gpus == 1 else 's'}"


def _key(owner: Optional[str]) -> str:
    return (owner or "").lower()
