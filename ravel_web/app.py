import os
from typing import Optional

from flask import Flask, Response, jsonify, make_response, render_template, request
import psutil

from ravel import accounts, actions, explain, gpu_limits, history, joblist, jobspec, permissions, recipes
from ravel.daemon import daemon_running, start_daemon
from ravel.store import (
    RESTORE_DAYS,
    UNDO_CANCEL_SECONDS,
    add_job,
    count_jobs_by_status,
    get_job,
    get_job_deps,
    list_jobs,
    purge_removed_jobs,
)
from ravel_web import docs, errors, logstream
from ravel_web.auth import acting_actor, init_auth, job_owner


def create_app(require_sign_in: bool = False) -> Flask:
    """Build the web app.

    ``require_sign_in`` forces sign-in even before any account exists; `ravel
    web` sets it when listening beyond this computer.
    """
    app = Flask(__name__)
    init_auth(app, require_sign_in=require_sign_in)
    errors.init_errors(app)
    docs.init_docs(app)

    @app.get("/")
    def index():
        actor = acting_actor()
        # Without accounts every job is this computer's user's, so there's no "mine" to pick.
        return render_template(
            "index.html",
            settings={"tabs": not (actor or {}).get("local"), "can_type_commands": _can_type(actor)},
            recipe_help=_recipe_help(actor),
            **_action_settings(actor),
        )

    @app.get("/new")
    def new_job():
        """The new-job form. ``?rerun=<job id>`` fills it in from that job."""
        actor = acting_actor()
        role = (actor or {}).get("role")
        return render_template(
            "new_job.html",
            settings={
                "can_type_commands": _can_type(actor),
                "max_priority": permissions.MEMBER_MAX_PRIORITY if role == accounts.MEMBER else None,
                "default_gpus": 1,
                "default_time_limit": jobspec.DEFAULT_TIME_LIMIT,
                "gpu_limit": accounts.gpu_limits().get(job_owner().lower()),
                "rerun": request.args.get("rerun") or None,
            },
            recipe_help=_recipe_help(actor),
        )

    @app.get("/people")
    def people_page():
        """Everyone's account and GPU limit, for admins."""
        if (acting_actor() or {}).get("role") != accounts.ADMIN:
            return errors.error_response("Only admins can open this page", ADMINS_ONLY_MESSAGE, 403)
        return render_template("people.html", gpu_count=len(_gpu_stats()))

    @app.get("/api/people")
    def people():
        """Every account with its GPU limit (``null`` for none) and how many GPUs
        its running jobs hold now. Admins only."""
        if (acting_actor() or {}).get("role") != accounts.ADMIN:
            return _error(ADMINS_ONLY_MESSAGE, 403)
        usage = gpu_limits.Usage(list_jobs(["running"]))
        return jsonify({"people": [
            {
                "username": user["username"],
                "role": user["role_label"],
                "status": accounts.describe_status(user),
                "limit": user["gpu_limit"],
                "using": usage.used(user["username"]),
            }
            for user in accounts.list_users()
        ]})

    @app.post("/api/people/<username>/gpu-limit")
    def set_gpu_limit(username: str):
        """``{"limit": 2}``, or ``null`` or "" for no limit. Admins only. Takes
        effect for the next job to start; running jobs carry on."""
        if (acting_actor() or {}).get("role") != accounts.ADMIN:
            return _error(ADMINS_ONLY_MESSAGE, 403)
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or "limit" not in body:
            return _error("Send the limit as JSON, like {\"limit\": 2}, or null for no limit.", 400)
        if not accounts.get_user(username):
            return _error(f"There's no account called {username}. It may have been removed.", 404)
        try:
            user = accounts.set_gpu_limit(username, body["limit"])
        except accounts.AccountError as exc:
            return _error(str(exc), 400)
        message = accounts.describe_gpu_limit(user)
        using = gpu_limits.Usage(list_jobs(["running"])).used(username)
        if user["gpu_limit"] is not None and using > user["gpu_limit"]:
            message += f" Jobs using {gpu_limits.count(using)} are already running, and they'll finish as usual."
        return jsonify({"username": user["username"], "limit": user["gpu_limit"], "message": message})

    @app.get("/jobs/<job_id>")
    def job_page(job_id: str):
        """A job's own page. It loads everything from GET /api/jobs/<id>."""
        job = get_job(job_id)
        return (
            render_template(
                "job.html",
                job_id=job_id,
                title=explain.job_name(job) if job else None,
                **_action_settings(acting_actor()),
            ),
            200 if job else 404,
        )

    @app.get("/api/summary")
    def summary():
        statuses = ["queued", "running", "blocked", "failed", "done", "stopped", "canceled"]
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
        """A job list (see ravel/joblist.py): running jobs, then waiting ones in
        the order they'll start, then the rest, latest first.

        ``?who=mine`` for the actor's own jobs or ``everyone`` (the default),
        ``show`` one of joblist.FILTERS, ``q`` to search, ``limit`` up to 500.
        Answers with ``jobs``, the ``total`` that match, ``counts`` for every
        filter and whether the ``scheduler`` is running.

        ``first_visit`` is true if there has never been a job (of theirs, for ``mine``).
        Each job has the one ``action`` its row offers this actor, if any.

        Removed jobs are left out; admins can list only those with
        ``show=removed`` (or ``?removed=1``), to restore one."""
        actor = acting_actor()
        is_admin = bool(actor) and actor.get("role") == accounts.ADMIN
        limit = min(max(request.args.get("limit", joblist.DEFAULT_LIMIT, type=int), 1), joblist.MAX_LIMIT)
        who = request.args.get("who", joblist.EVERYONE)
        show = request.args.get("show") or None
        if request.args.get("removed") in ("1", "true", "yes"):
            show = joblist.REMOVED
        if show == joblist.REMOVED:
            if not is_admin:
                return _error("Only admins can see removed jobs.", 403)
            purge_removed_jobs()
        if who not in (joblist.MINE, joblist.EVERYONE):
            return _error("Jobs can be listed for \"mine\" or \"everyone\".", 400)
        if show and show != joblist.REMOVED and show not in joblist.FILTERS:
            return _error(f"Jobs can be filtered by {', '.join(joblist.FILTERS)}.", 400)
        found = joblist.job_list(job_owner(), who, show, request.args.get("q", ""), limit, include_removed=is_admin)
        extra = ("name", "label", "tone", "note", "added")
        return jsonify({
            "jobs": [{**_serialize_job(j), **{key: j[key] for key in extra}, "action": _row_action(actor, j)} for j in found["jobs"]],
            "total": found["total"],
            "counts": found["counts"],
            "first_visit": not found["counts"]["all"] and joblist.never_had_jobs(job_owner(), who),
            "scheduler": "running" if daemon_running() else "stopped",
        })

    @app.get("/api/jobs/<job_id>")
    def job_detail(job_id: str):
        """One job: its details, its status in plain words with the reason
        (``status``), its history, the actions this actor can take on it now,
        why they can't take the others (``why_not``), and where to follow and
        download its log. A failed job also has its ``last_lines``. Anyone
        signed in can see any job."""
        job = get_job(job_id)
        if not job:
            return _error(f"There's no job {job_id}. It may have been cleared.", 404)
        actor = acting_actor()
        can = [
            action
            for action in actions.available(job)
            if not permissions.job_action_problem(actor, job, action)
        ]
        return jsonify(
            {
                "job": _serialize_job_detail(job),
                "status": explain.explain(job, viewer=job_owner()),
                "history": history.job_history(job_id),
                "actions": can,
                "why_not": _why_not(actor, job),
                "log": {
                    "stream": f"/api/jobs/{job_id}/log",
                    "download": f"/api/jobs/{job_id}/log/download",
                    "bytes": logstream.log_size(job_id) or len(job.get("stdout") or ""),
                },
                "last_lines": logstream.last_lines(job) if job["status"] == "failed" else [],
            }
        )

    @app.get("/api/jobs/<job_id>/log/download")
    def job_log_download(job_id: str):
        """The whole log so far, as a text file."""
        job = get_job(job_id)
        if not job:
            return _error(f"There's no job {job_id}. It may have been cleared.", 404)
        log = logstream.whole_log(job)
        if not log:
            return _error(f"Job {job_id} has no output to download.", 404)
        size, chunks = log
        return Response(
            chunks,
            mimetype="text/plain",
            headers={
                "Content-Length": str(size),
                "Content-Disposition": f'attachment; filename="ravel-{job["id"]}.log"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/api/jobs/<job_id>/log")
    def job_log_stream(job_id: str):
        """The job's log as server-sent events; see ravel_web/logstream.py.

        Resumes from ``Last-Event-ID`` (or ``?from=<byte offset>``). Answers
        204, which tells EventSource to stop reconnecting, when the job has
        finished and everything up to that offset was already sent.
        """
        job = get_job(job_id)
        if not job:
            return _error(f"There's no job {job_id}. It may have been cleared.", 404)
        resume = logstream.parse_offset(request.headers.get("Last-Event-ID") or request.args.get("from"))
        if resume is not None and logstream.is_finished(job) and resume >= logstream.log_size(job_id):
            return "", 204
        offset, skipped = logstream.start_offset(job_id, resume)
        return Response(
            errors.guard_stream(logstream.events(job_id, offset, skipped)),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",  # nginx: send each event straight away
            },
        )

    @app.get("/api/jobs/<job_id>/history")
    def job_history(job_id: str):
        """Who did what to a job, oldest first, each with a plain line of ``text``.

        Anyone signed in can see any job's history.
        """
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
    # else; the work is in ravel/actions.py, shared with the command line.

    @app.post("/api/jobs")
    def start_job():
        """Start a job from a recipe, ``{"recipe": id, "fields": {...}}``, or
        (power users and admins) a typed command, ``{"command": "...",
        "working_dir": "~/project"}``. Both take ``gpus``, ``time_limit``,
        ``retries`` and ``priority`` (members up to 5). A form from the rerun
        action carries ``"rerun_of": <job id>``, which links the two jobs in
        their history and needs permission to rerun that job.

        201 with the queued job and its summary (and a ``warning`` if the
        scheduler couldn't be started); 400 with ``errors``, one per
        field, in plain words.
        """
        prepared = _prepare_start(request.get_json(silent=True))
        if prepared.refusal:
            return prepared.refusal
        if prepared.errors:
            count = len(prepared.errors)
            summary = "Fix this and try again." if count == 1 else f"Fix these {count} things and try again."
            return jsonify({"error": summary, "errors": prepared.errors}), 400

        actor = job_owner()
        rerun_of = prepared.rerun_of
        job_id = add_job(**prepared.spec, owner=actor, submit_detail={"rerun_of": rerun_of} if rerun_of else None)
        # It's queued now. Whatever else goes wrong mustn't look like a failure
        # to start it, or people would run it twice.
        if rerun_of:
            try:
                history.record(rerun_of, history.RERUN, actor, new_job=job_id)
            except Exception as exc:
                errors.record(exc)
        answer = {
            "job": _serialize_job(get_job(job_id)),
            "summary": prepared.summary,
            "message": f"Job {job_id} is in line to run.",
        }
        warning = _scheduler_problem()
        if warning:
            answer["warning"] = warning
        return jsonify(answer), 201

    @app.post("/api/jobs/check")
    def check_job():
        """What ``POST /api/jobs`` would say about this body, without queueing
        anything: ``{"ok", "errors", "summary"}``. The new-job form calls it as
        you type, so it shows the same messages Run would."""
        prepared = _prepare_start(request.get_json(silent=True))
        if prepared.refusal:
            return prepared.refusal
        return jsonify({"ok": not prepared.errors, "errors": prepared.errors, "summary": prepared.summary})

    @app.post("/api/jobs/<job_id>/<action>")
    def job_action(job_id: str, action: str):
        """Stop, cancel, undo-cancel, remove or restore a job: 200 with the job
        and a ``message``, or the reason it can't be done (403 not allowed,
        404 no such job, 409 the job isn't in a state for it).

        rerun changes nothing: it answers with the job's form, pre-filled, for
        ``POST /api/jobs`` (see actions.rerun_form).
        """
        if action not in permissions.JOB_ACTIONS:
            return _error(f"Jobs have no \"{action}\" action.", 404)
        job = get_job(job_id)
        if not job:
            return _error(f"There's no job {job_id}. It may have been cleared.", 404)
        actor = acting_actor()
        problem = permissions.job_action_problem(actor, job, action)
        if problem:
            return _error(problem, 403)

        if action == permissions.RERUN:
            data = actions.rerun_form(job)
            start = permissions.start_problem(actor, permissions.COMMAND if data["kind"] == "command" else permissions.RECIPE)
            if start:
                data["start_problem"] = start
            return jsonify(data)

        if action == permissions.RESTORE:
            purge_removed_jobs()
        do = {
            permissions.STOP: lambda: actions.stop(job_id, job_owner(), wait=False),
            permissions.CANCEL: lambda: actions.cancel(job_id, job_owner()),
            permissions.UNDO_CANCEL: lambda: actions.undo_cancel(job_id, job_owner()),
            permissions.REMOVE: lambda: actions.remove(job_id, job_owner()),
            permissions.RESTORE: lambda: actions.restore(job_id, job_owner()),
        }[action]
        try:
            outcome = do()
        except actions.ActionRefused as exc:
            return _error(exc.message, exc.status)
        if action == permissions.UNDO_CANCEL:
            _scheduler_problem()  # if it can't start, the job list says it isn't running
        data = {"job": _serialize_job(get_job(job_id)), "message": outcome.message, **outcome.extra}
        if not outcome.ok:
            data["code"] = errors.record(outcome.problem) if outcome.problem else None
            data["error"] = outcome.message
            return jsonify(data), 500
        return jsonify(data)

    return app


ADMINS_ONLY_MESSAGE = "Only admins can see and change GPU limits. Ask your admin if you need more GPUs."


class _Prepared:
    """A start request, checked: a ``refusal`` response, or ``errors`` (per
    field), or the ``spec`` for add_job with its ``summary``."""

    def __init__(self, refusal=None, errors=None, spec=None, summary=None, rerun_of=None):
        self.refusal = refusal
        self.errors = errors or []
        self.spec = spec
        self.summary = summary
        self.rerun_of = rerun_of


def _prepare_start(body) -> _Prepared:
    """Everything POST /api/jobs checks before queueing, in order: the body's
    shape, permission to start this kind of job, the rerun link, then every
    field (including the priority this actor may set)."""
    if not isinstance(body, dict):
        return _Prepared(refusal=_error("Send the job as JSON: a recipe with its fields, or a command.", 400))
    body = dict(body)
    rerun_of = body.pop("rerun_of", None)
    actor = acting_actor()
    kind = permissions.COMMAND if "command" in body else permissions.RECIPE
    problem = permissions.start_problem(actor, kind)
    if problem:
        return _Prepared(refusal=_error(problem, 403))
    if rerun_of is not None:
        earlier = get_job(rerun_of) if isinstance(rerun_of, str) else None
        if not earlier:
            message = f"There's no job {rerun_of} to rerun. It may have been cleared."
            return _Prepared(errors=[{"field": "rerun_of", "message": message}])
        problem = permissions.job_action_problem(actor, earlier, permissions.RERUN)
        if problem:
            return _Prepared(refusal=_error(problem, 403))

    errors, spec, recipe_name = [], None, None
    try:
        if kind == permissions.COMMAND:
            spec = jobspec.command_job(body)
        else:
            book = recipes.load_recipes()
            spec = jobspec.recipe_job(body, book)
            recipe_name = book.get(spec["recipe"]).name
    except jobspec.JobSpecError as exc:
        errors = list(exc.errors)
    try:
        priority = jobspec.check_priority(body.get(jobspec.PRIORITY, 0))
    except ValueError:
        priority = None  # already among the errors
    problem = permissions.priority_problem(actor, priority) if priority is not None else None
    if problem:
        errors.append({"field": jobspec.PRIORITY, "message": problem})
    problem = gpu_limits.request_problem(job_owner(), spec["gpus"]) if spec else None
    if problem:
        errors.append({"field": jobspec.GPUS, "message": problem})
    if errors:
        return _Prepared(errors=errors, rerun_of=rerun_of)
    return _Prepared(spec=spec, summary=jobspec.summarize(spec, recipe_name), rerun_of=rerun_of)


def _can_type(actor) -> bool:
    return not permissions.start_problem(actor, permissions.COMMAND)


def _recipe_help(actor) -> dict:
    """What templates/_no_recipes.html needs: only admins can add recipes, so
    only they get the folder and a sample to put in it."""
    if (actor or {}).get("role") != accounts.ADMIN:
        return {"is_admin": False}
    return {"is_admin": True, "directory": recipes.recipes_dir(), "sample": recipes.SAMPLE_RECIPE}


def _action_settings(actor) -> dict:
    """What templates/_job_actions.html needs."""
    return {
        "can_restore": (actor or {}).get("role") == accounts.ADMIN,
        "undo_seconds": UNDO_CANCEL_SECONDS,
        "restore_days": RESTORE_DAYS,
    }


def _row_action(actor, job: dict) -> Optional[str]:
    """The one button a job's row in the list has for this actor: how to end
    it, or once it has ended, remove it. None if they can't, and while a
    cancel can be undone, so a second click can't remove what the first canceled."""
    can = actions.available(job)
    if permissions.UNDO_CANCEL in can:
        return None
    for action in (permissions.STOP, permissions.CANCEL, permissions.REMOVE, permissions.RESTORE):
        if action in can and not permissions.job_action_problem(actor, job, action):
            return action
    return None


def _why_not(actor, job: dict) -> dict:
    """The reason for each action this actor can't take on this job now, for
    the disabled button. ``rerun`` includes not being allowed to start that
    kind of job, which the new-job form would refuse."""
    reasons = {}
    for action in permissions.JOB_ACTIONS:
        reason = actions.unavailable_reason(job, action) or permissions.job_action_problem(actor, job, action)
        if not reason and action == permissions.RERUN:
            reason = permissions.start_problem(actor, permissions.RECIPE if job.get("recipe") else permissions.COMMAND)
        if reason:
            reasons[action] = reason
    return reasons


def _ensure_daemon() -> None:
    """Start the daemon if it isn't running, so a queued job actually runs."""
    if not daemon_running():
        start_daemon()


def _scheduler_problem() -> Optional[str]:
    """Make sure the daemon runs; if it can't be started, what to tell people."""
    try:
        _ensure_daemon()
    except Exception as exc:
        code = errors.record(exc)
        return (
            "ravel's scheduler couldn't be started, so the job will wait until it is. "
            f"Your admin can start it with: ravel daemon start (Code {code}.)"
        )
    return None


def _error(message: str, status: int):
    return jsonify({"error": message}), status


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
        "running_for": joblist.running_for(job),
        "owner": job.get("owner"),
        "recipe": job.get("recipe"),
        "recipe_values": job.get("recipe_values"),
        "time_limit": job.get("timeout"),
        "working_dir": job.get("cwd"),
        "gpus": job.get("gpus"),
        "priority": job.get("priority", 0),
        "created_at": job.get("created_at"),
        "finished_at": job.get("finished_at"),
        "canceled_at": job.get("canceled_at"),
        "undo_until": actions.undo_until(job),
        "removed_at": job.get("removed_at"),
        "removed_by": job.get("removed_by"),
        "command": " ".join(job.get("command", [])),
    }


def _serialize_job_detail(job: dict) -> dict:
    """Everything the job page shows; the list views use _serialize_job."""
    deps = []
    for dep_id in get_job_deps(job["id"]):
        dep = get_job(dep_id)
        deps.append({"id": dep_id, "status": dep["status"] if dep else "cleared"})
    return {
        **_serialize_job(job),
        "name": explain.job_name(job),
        "started_at": job.get("started_at"),
        "returncode": job.get("returncode"),
        "gpus_assigned": job.get("gpus_assigned") or [],
        "memory_tag": job.get("memory_tag"),
        "retries": job.get("max_retries", 0),
        "retry_count": job.get("retry_count", 0),
        "retried_from": job.get("retried_from"),
        "depends_on": deps,
    }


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
