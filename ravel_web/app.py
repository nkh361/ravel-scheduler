import os
from typing import Optional

from flask import Flask, jsonify, make_response, render_template, request
import psutil

from ravel import accounts
from ravel.daemon import daemon_running
from ravel.store import count_jobs_by_status, list_jobs
from ravel_web.auth import init_auth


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

    return app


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
