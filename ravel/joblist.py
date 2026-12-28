"""The web UI's job lists: whose jobs, filtered by a plain-language status and
searched by name or command, in the order people look for them.

Everything here works from one query for the jobs and one for the queue, never
one per job, because every open dashboard asks again every few seconds.
"""
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from . import cmdline, explain, gpu_limits, queue_order, recipes, store
from .history import at_time, by, format_duration, since

MINE = "mine"
EVERYONE = "everyone"
REMOVED = "removed"  # a filter of its own, for admins

# Filter -> the statuses it covers. A job that can't run is with the failed
# ones: it won't start by itself, so someone has to do something about it.
FILTERS = {
    "waiting": ("queued",),
    "running": ("running",),
    "finished": ("done",),
    "failed": ("failed", "blocked"),
    "stopped": ("stopped", "canceled"),
}
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
MAX_SEARCH_CHARS = 200


def job_list(
    username: str,
    who: str = EVERYONE,
    show: Optional[str] = None,
    search: str = "",
    limit: int = DEFAULT_LIMIT,
    now: Optional[datetime] = None,
    include_removed: bool = False,
) -> Dict:
    """``{"jobs", "total", "counts"}``: up to ``limit`` jobs, how many match in
    all, and how many each filter would show (``all`` and one per FILTERS) for
    the same people and search.

    Each job has ``name``, ``label``, ``tone``, ``note`` (a few words on how
    it's doing) and ``added`` besides its stored columns. Running jobs come
    first, then waiting ones in the order they'll start, then the rest, most
    recently ended first.

    ``include_removed`` (for admins) also counts removed jobs, and allows
    ``show=REMOVED`` to list them, latest removed first. No other filter shows them.
    """
    now = now or datetime.now()
    book = recipes.load_recipes()
    words = search[:MAX_SEARCH_CHARS].lower().split()

    def pick(jobs: List[Dict]) -> List[Dict]:
        picked = []
        for job in jobs:
            if who == MINE and (job.get("owner") or "").lower() != username.lower():
                continue
            job["name"] = explain.job_name(job, book)
            if not words or _matches(job, words):
                picked.append(job)
        return picked

    found = pick(store.list_jobs())
    counts = {"all": len(found)}
    for name, statuses in FILTERS.items():
        counts[name] = sum(job["status"] in statuses for job in found)
    if include_removed:
        removed = pick(store.list_jobs(removed=True))
        counts[REMOVED] = len(removed)
        if show == REMOVED:
            removed.sort(key=lambda j: j["removed_at"], reverse=True)
            for job in removed[:limit]:
                until = datetime.fromisoformat(job["removed_at"]) + timedelta(days=store.RESTORE_DAYS)
                job["label"], job["tone"] = "Removed", "neutral"
                job["note"] = f"{by(job['removed_by'] or '').strip()} {at_time(job['removed_at'], now)}, kept until {until.day} {until:%b}".strip()
                job["added"] = since(job["created_at"], now)
            return {"jobs": removed[:limit], "total": len(removed), "counts": counts}
    if show in FILTERS:
        found = [job for job in found if job["status"] in FILTERS[show]]

    place = queue_order.queue()
    jobs = _in_order(found, place)[:limit]
    for job in jobs:
        job["label"], job["tone"] = explain.LABELS.get(job["status"], (job["status"].capitalize(), "neutral"))
        job["note"] = _note(job, place, now, username)
        job["added"] = since(job["created_at"], now)
    return {"jobs": jobs, "total": len(found), "counts": counts}


def never_had_jobs(username: str, who: str = EVERYONE) -> bool:
    """True if there has been no job at all, removed ones included, so it's a first visit."""
    jobs = store.list_jobs(removed=None)
    return not any(who != MINE or (job.get("owner") or "").lower() == username.lower() for job in jobs)


def _matches(job: Dict, words: List[str]) -> bool:
    """Every word is somewhere in the recipe's name or id, the command or the job's id."""
    text = " ".join([job["name"], job.get("recipe") or "", cmdline.join(job["command"]), job["id"]]).lower()
    return all(word in text for word in words)


def _in_order(jobs: List[Dict], place: Dict[str, queue_order.Spot]) -> List[Dict]:
    running = [j for j in jobs if j["status"] == "running"]
    waiting = [j for j in jobs if j["status"] == "queued"]
    ended = [j for j in jobs if j["status"] not in ("running", "queued")]
    running.sort(key=lambda j: j.get("started_at") or "", reverse=True)
    waiting.sort(key=lambda j: place[j["id"]].index if j["id"] in place else len(place))
    ended.sort(key=lambda j: j.get("finished_at") or j.get("canceled_at") or j["created_at"], reverse=True)
    return running + waiting + ended


def _note(job: Dict, place: Dict[str, queue_order.Spot], now: datetime, viewer: str) -> str:
    """A few words on how a job is doing; its own page has the whole story."""
    status = job["status"]
    if status == "running":
        return f"for {_between(job.get('started_at'), now)}" if job.get("started_at") else "starting"
    if status == "queued":
        if job["id"] not in place:
            return "for another job to finish"
        spot = place[job["id"]]
        if spot.hold:
            return gpu_limits.short_reason(spot.hold, viewer)
        ahead = spot.ahead
        return f"{ahead} job{'s' if ahead != 1 else ''} ahead of it" if ahead else "next in line"
    if status == "blocked":
        return "a job it depends on didn't finish"
    if status == "canceled":
        return "before it started"
    if status == "failed":
        why = explain.short_reason(job)
        if why:
            return why
    if job.get("started_at") and job.get("finished_at"):
        return f"after {_between(job['started_at'], datetime.fromisoformat(job['finished_at']))}"
    return ""


def running_for(job: Dict, now: Optional[datetime] = None) -> Optional[str]:
    """"2h 14m" for a running job, else None."""
    if job["status"] != "running" or not job.get("started_at"):
        return None
    return _between(job["started_at"], now or datetime.now())


def _between(start: str, end: datetime) -> str:
    return format_duration(max(0, int((end - datetime.fromisoformat(start)).total_seconds())))
