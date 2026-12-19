import os
from typing import Optional

from flask import Flask, jsonify, make_response, render_template, request
import psutil

from ravel import accounts, history, jobspec, permissions, recipes
from ravel.daemon import daemon_running, start_daemon
from ravel.store import add_job, count_jobs_by_status, get_job, list_jobs
from ravel_web.auth import acting_actor, init_auth, job_owner


def create_app(require_sign_in: bool = False) -> Flask:
    """Build the web app.

    ``require_sign_in`` forces sign-in even before any account exists; `ravel
    web` sets it when listening beyond this computer.
    """
    app = Flask(__name__)
    init_auth(app, require_sign_in=require_sign_in)

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/summary")
    def summary():
        statuses = ["queued", "running", "blocked", "failed", "done"]
        all_counts = count_jobs_by_status()
        counts = {status: all_counts.get(status, 0) for status in statuses}
        return jsonify(
            {
                "daemon": "running" if daemon_running() else "stopped",
                "counts": counts,
                "db": os.environ.get("RAVEL_DB_PATH", "") or "default",
            }
        )

    @app.get("/api/resources")
    def resources():
        mem = psutil.virtual_memory()
        cpu = psutil.cpu_percent(interval=None)
        return jsonify(
            {
                "cpu_percent": cpu,
                "memory_total": mem.total,
                "memory_used": mem.used,
                "memory_percent": mem.percent,
                "gpus": _gpu_stats(),
            }
        )

    @app.route("/account/<token>", methods=["GET", "POST"])
    def account_link(token: str):
        """Invite and password-reset links: choose a password, once.

        The unguessable token in the URL is what authorises this form (it is
        only ever sent to the person it was made for), so it needs no
        session or CSRF token.
        """
        try:
            link = accounts.lookup_link(token)
        except accounts.AccountError as exc:
            return _account_page("unusable", error=str(exc)), 410

        if request.method == "POST":
            password = request.form.get("password", "")
            confirm = request.form.get("confirm", "")
            try:
                accounts.accept_link(token, password, confirm)
            except accounts.AccountError as exc:
                return _account_page("form", link, error=str(exc)), 400
            return _account_page("done", link)
        return _account_page("form", link)

    @app.get("/api/jobs")
    def jobs():
        statuses = _parse_statuses(request.args.get("status"))
        limit = int(request.args.get("limit", "50"))
        jobs = list_jobs(statuses)[:limit]
        return jsonify({"jobs": [_serialize_job(j) for j in jobs]})

    @app.get("/api/jobs/<job_id>/history")
    def job_history(job_id: str):
        """Who did what to a job, oldest first, each with a plain line of ``text``.

        Anyone signed in can see any job's history.
        """
        # TODO(C2, #36): show these lines on the job page.
        if not get_job(job_id):
            return _error(f"There's no job {job_id}. It may have been cleared.", 404)
        return jsonify({"job_id": job_id, "history": history.job_history(job_id)})

    @app.get("/api/recipes")
    def recipe_list():
        """The recipes anyone can start; admins also get the files that were skipped.

        Read afresh on every request, so edited recipe files show up without a restart.
        """
        book = recipes.load_recipes()
        data = {"recipes": [r.to_dict() for r in book.recipes.values()]}
        actor = acting_actor()
        if actor and actor.get("role") == accounts.ADMIN:
            data["directory"] = book.directory
            data["problems"] = [{"file": p.file, "message": p.message} for p in book.problems]
        return jsonify(data)

    # --- Starting and changing jobs ---------------------------------------
    # Permissions (A4, #29) are checked here, on the server, before anything
    # else. The job actions are TO BE IMPLEMENTED in B2 (#32); until then
    # they answer 501.

    @app.post("/api/jobs")
    def start_job():
        """Start a job from a recipe, ``{"recipe": id, "fields": {...}}``, or
        (power users and admins) a typed command, ``{"command": "...", "gpus": 1,
        "time_limit": "30m", "working_dir": "~/project"}``.

        201 with the queued job; 400 with ``errors``, one per field, in plain words.
        """
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return _error("Send the job as JSON: a recipe with its fields, or a command.", 400)
        kind = permissions.COMMAND if "command" in body else permissions.RECIPE
        problem = permissions.start_problem(acting_actor(), kind)
        if problem:
            return _error(problem, 403)
        try:
            spec = jobspec.command_job(body) if kind == permissions.COMMAND else jobspec.recipe_job(body)
        except jobspec.JobSpecError as exc:
            count = len(exc.errors)
            summary = "Fix this and try again." if count == 1 else f"Fix these {count} things and try again."
            return jsonify({"error": summary, "errors": exc.errors}), 400

        job_id = add_job(**spec, owner=job_owner())
        _ensure_daemon()
        return jsonify({"job": _serialize_job(get_job(job_id)), "message": f"Job {job_id} is queued."}), 201

    @app.post("/api/jobs/<job_id>/<action>")
    def job_action(job_id: str, action: str):
        if action not in permissions.JOB_ACTIONS:
            return _error(f"Jobs have no \"{action}\" action.", 404)
        job = get_job(job_id)
        if not job:
            return _error(f"There's no job {job_id}. It may have been cleared.", 404)
        problem = permissions.job_action_problem(acting_actor(), job, action)
        if problem:
            return _error(problem, 403)
        # TODO(B2, #32): stop (reusing `ravel stop`), cancel, undo-cancel,
        # rerun (returns a pre-filled form), remove and restore.
        return _to_be_implemented(f"The {action} action", "B2, #32")

    return app


def _ensure_daemon() -> None:
    """Start the daemon if it isn't running, so a queued job actually runs."""
    if not daemon_running():
        start_daemon()


def _error(message: str, status: int):
    return jsonify({"error": message}), status


def _to_be_implemented(what: str, story: str):
    """Placeholder answer for endpoints whose permission checks exist but whose work doesn't yet."""
    return jsonify({"error": f"{what} is to be implemented ({story}).", "to_be_implemented": True}), 501


def _account_page(state: str, link: Optional[dict] = None, error: Optional[str] = None):
    link = link or {}
    purpose = link.get("purpose")
    response = make_response(
        render_template(
            "account.html",
            state=state,
            purpose=purpose,
            username=link.get("username", ""),
            role_label=link.get("role_label", ""),
            role_description=accounts.ROLE_DESCRIPTIONS.get(link.get("role"), ""),
            min_length=accounts.MIN_PASSWORD_LENGTH,
            error=error,
            page_title="Choose a new password" if purpose == "reset" else "Set up your account",
        )
    )
    # The URL holds a secret: keep it out of caches and other sites' logs.
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _serialize_job(job: dict) -> dict:
    return {
        "id": job["id"],
        "status": job["status"],
        "owner": job.get("owner"),
        "recipe": job.get("recipe"),
        "recipe_values": job.get("recipe_values"),
        "time_limit": job.get("timeout"),
        "working_dir": job.get("cwd"),
        "gpus": job.get("gpus"),
        "priority": job.get("priority", 0),
        "created_at": job.get("created_at"),
        "finished_at": job.get("finished_at"),
        "command": " ".join(job.get("command", [])),
    }


def _parse_statuses(value: Optional[str]) -> Optional[list[str]]:
    if not value:
        return None
    return [s for s in value.split(",") if s]


def _gpu_stats() -> list[dict]:
    if not _has_nvidia_smi():
        return []
    try:
        import subprocess

        result = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=index,utilization.gpu,utilization.memory,memory.total,memory.used",
                "--format=csv,noheader,nounits",
            ],
            stderr=subprocess.DEVNULL,
        )
        lines = result.decode().strip().splitlines()
        gpus = []
        for line in lines:
            if not line.strip():
                continue
            idx, util, mem_util, mem_total, mem_used = [v.strip() for v in line.split(",")]
            gpus.append(
                {
                    "index": int(idx),
                    "util_gpu": float(util),
                    "util_mem": float(mem_util),
                    "memory_total": float(mem_total),
                    "memory_used": float(mem_used),
                }
            )
        return gpus
    except Exception:
        return []


def _has_nvidia_smi() -> bool:
    import shutil

    return shutil.which("nvidia-smi") is not None
