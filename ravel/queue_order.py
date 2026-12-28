"""Whose job starts next.

1. Higher priority first.
2. Among equal priorities, the person with the fewest running jobs, so a long
   queue from one person doesn't make everyone else wait for all of it.
3. If that's a tie, the person whose last job started longest ago, so people
   take turns even when ravel runs one job at a time and nobody has one running.
4. If that's a tie too (none of theirs ever ran), the job that has waited longest.

With one person's jobs in the queue, that's simply priority, then oldest first.
The daemon starts jobs in this order, and the web UI shows it (``queue``).
"""
from collections import Counter, deque
from typing import Deque, Dict, Iterator, List, NamedTuple, Optional, Tuple

from . import gpu_limits, store


class Line:
    """The jobs that are ready, handed out in turn.

    Iterate to get the next job to try. Call ``started(job)`` when one starts:
    its owner then has one more running and has had a turn, which changes whose turn is next.
    ``ready`` must be in store.list_ready_jobs' order (priority, then oldest).
    """

    def __init__(self, ready: List[Dict], running: List[Dict], turns: Optional[Dict[str, int]] = None):
        self._running = Counter(_owner(job) for job in running)
        self._turns = store.last_turns() if turns is None else dict(turns)
        self._turn = max(self._turns.values(), default=0)
        # priority -> owner -> (place in ``ready``, job), oldest first
        self._waiting: Dict[int, Dict[str, Deque[Tuple[int, Dict]]]] = {}
        for place, job in enumerate(ready):
            owners = self._waiting.setdefault(job.get("priority") or 0, {})
            owners.setdefault(_owner(job), deque()).append((place, job))

    def started(self, job: Dict) -> None:
        owner = _owner(job)
        self._running[owner] += 1
        self._turn += 1
        self._turns[owner] = self._turn

    def __iter__(self) -> Iterator[Dict]:
        for priority in sorted(self._waiting, reverse=True):
            owners = self._waiting[priority]
            while owners:
                owner = min(owners, key=lambda o: (self._running[o], self._turns.get(o, 0), owners[o][0][0]))
                _, job = owners[owner].popleft()
                if not owners[owner]:
                    del owners[owner]
                yield job


class Spot(NamedTuple):
    """A waiting job's place in line."""

    index: int  # in the order the daemon tries them
    ahead: int  # jobs that can start before it; ones held by a GPU limit don't count
    hold: Optional[gpu_limits.Hold]
    passed: bool  # a job that came later, with the same priority, goes before it


def queue() -> Dict[str, Spot]:
    """Every job that's ready to run, by ID, with its place in line.

    A forecast: it counts each job ahead as started and none as finished, so
    the order can shift a little as jobs end.
    """
    running = store.list_jobs(["running"])
    ready = store.list_ready_jobs()
    place = {job["id"]: index for index, job in enumerate(ready)}
    now = gpu_limits.Usage(running)
    later = gpu_limits.Usage(running, now.limits)  # as it will be once the jobs ahead have started
    line = Line(ready, running)
    spots: Dict[str, Spot] = {}
    ahead = 0
    latest: Dict[int, int] = {}  # priority -> the furthest back in ``ready`` of those that can start so far
    for index, job in enumerate(line):
        priority, mine = job.get("priority") or 0, place[job["id"]]
        spots[job["id"]] = Spot(index, ahead, now.hold(job), latest.get(priority, -1) > mine)
        if not later.hold(job):
            later.add(job)
            line.started(job)
            ahead += 1
            latest[priority] = max(latest.get(priority, -1), mine)
    return spots


def _owner(job: Dict) -> str:
    return (job.get("owner") or "").lower()
