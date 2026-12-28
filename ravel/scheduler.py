from typing import List, Optional

from . import accounts, queue_order
from .store import add_job as _add_job, list_jobs as _list_jobs
from .utils import console

DASHBOARD_MODE = False

def _format_command(command: List[str]) -> str:
    return " ".join(command)


def add_job(
    command: List[str],
    gpus: int = 1,
    priority: int = 0,
    depends_on: Optional[List[str]] = None,
    memory_tag: Optional[str] = None,
    cwd: Optional[str] = None,
    retried_from: Optional[str] = None,
    timeout: Optional[int] = None,
    max_retries: int = 0,
    owner: Optional[str] = None,
    recipe: Optional[str] = None,
    recipe_values: Optional[dict] = None,
    submit_detail: Optional[dict] = None,
) -> str:
    """Queue a job. The owner defaults to whoever is at the command line."""
    job_id = _add_job(
        command,
        gpus=gpus,
        priority=priority,
        depends_on=depends_on,
        memory_tag=memory_tag,
        cwd=cwd,
        retried_from=retried_from,
        timeout=timeout,
        max_retries=max_retries,
        owner=owner or accounts.cli_owner(),
        recipe=recipe,
        recipe_values=recipe_values,
        submit_detail=submit_detail,
    )
    if not DASHBOARD_MODE:
        console.print(
            f"[green]Job {job_id} queued:[/] {_format_command(command)} (GPUs: {gpus})"
        )
    return job_id

def list_jobs():
    queued = _list_jobs(["queued"])
    running = _list_jobs(["running"])
    if not queued and not running:
        console.print("[yellow]No jobs queued![/]")
        return
    # In the order they'll start; ones waiting for another job come last.
    spots = queue_order.queue()
    queued.sort(key=lambda job: spots[job["id"]].index if job["id"] in spots else len(spots))
    for job in queued:
        console.print(
            f"[blue]QUEUED[/] {job['id']} ({job.get('owner') or '-'}) :: {_format_command(job['command'])}"
        )
    for job in running:
        console.print(
            f"[bold green]RUNNING[/] {job['id']} ({job.get('owner') or '-'}) :: {_format_command(job['command'])}"
        )
