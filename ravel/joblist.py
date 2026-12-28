"""The web UI's job lists: whose jobs, filtered by a plain-language status and
searched by name or command, in the order people look for them.

Everything here works from one query for the jobs and one for the queue, never
one per job, because every open dashboard asks again every few seconds.
"""
from datetime import datetime
from typing import Dict, List, Optional

from . import cmdline, explain, recipes, store
from .history import format_duration, since

MINE = "mine"
EVERYONE = "everyone"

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
) -> Dict:
    """``{"jobs", "total", "counts"}``: up to ``limit`` jobs, how many match in
    all, and how many each filter would show (``all`` and one per FILTERS) for
    the same people and search.

    Each job has ``name``, ``label``, ``tone``, ``note`` (a few words on how
    it's doing) and ``added`` besides its stored columns. Running jobs come
    first, then waiting ones in the order they'll start, then the rest, most
    recently ended first.
    """
    now = now or datetime.now()
    book = recipes.load_recipes()
    words = search[:MAX_SEARCH_CHARS].lower().split()
    found = []
    for job in store.list_jobs():
        if who == MINE and (job.get("owner") or "").lower() != username.lower():
            continue
        job["name"] = explain.job_name(job, book)
        if words and not _matches(job, words):
            continue
        found.append(job)

    counts = {"all": len(found)}
    for name, statuses in FILTERS.items():
        counts[name] = sum(job["status"] in statuses for job in found)
    if show in FILTERS:
        found = [job for job in found if job["status"] in FILTERS[show]]

    place = {job["id"]: index for index, job in enumerate(store.list_ready_jobs())}
    jobs = _in_order(found, place)[:limit]
    for job in jobs:
        job["label"], job["tone"] = explain.LABELS.get(job["status"], (job["status"].capitalize(), "neutral"))
        job["note"] = _note(job, place, now)
        job["added"] = since(job["created_at"], now)
    return {"jobs": jobs, "total": len(found), "counts": counts}


def _matches(job: Dict, words: List[str]) -> bool:
    """Every word is somewhere in the recipe's name or id, the command or the job's id."""
    text = " ".join([job["name"], job.get("recipe") or "", cmdline.join(job["command"]), job["id"]]).lower()
    return all(word in text for word in words)


def _in_order(jobs: List[Dict], place: Dict[str, int]) -> List[Dict]:
    running = [j for j in jobs if j["status"] == "running"]
    waiting = [j for j in jobs if j["status"] == "queued"]
    ended = [j for j in jobs if j["status"] not in ("running", "queued")]
    running.sort(key=lambda j: j.get("started_at") or "", reverse=True)
    waiting.sort(key=lambda j: place.get(j["id"], len(place)))
    ended.sort(key=lambda j: j.get("finished_at") or j.get("canceled_at") or j["created_at"], reverse=True)
    return running + waiting + ended


def _note(job: Dict, place: Dict[str, int], now: datetime) -> str:
    """A few words on how a job is doing; its own page has the whole story."""
    status = job["status"]
    if status == "running":
        return f"for {_between(job.get('started_at'), now)}" if job.get("started_at") else "starting"
    if status == "queued":
        if job["id"] not in place:
            return "for another job to finish"
        ahead = place[job["id"]]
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


def _between(start: str, end: datetime) -> str:
    return format_duration(max(0, int((end - datetime.fromisoformat(start)).total_seconds())))
