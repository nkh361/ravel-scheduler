import os
import sys
import time
from typing import Optional

import click
from rich.markup import escape

from . import accounts, actions, cmdline, gpu_limits, history
from .daemon import daemon_running, daemon_status, start_daemon, stop_daemon
from .scheduler import add_job, list_jobs
from .store import get_job, get_job_deps
from .utils import console

@click.group()
def main():
    if os.name == "nt":
        # Output that's piped or redirected uses an old Windows code page. Show
        # "?" for a character it doesn't have, rather than crash.
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(errors="replace")


def _read_job_file(path: str) -> list[str]:
    """A Ravelfile or jobs file's lines. It's UTF-8 on every system."""
    try:
        with open(path, encoding="utf-8-sig") as handle:  # -sig: Windows editors may add a BOM
            return handle.read().splitlines()
    except UnicodeDecodeError:
        console.print(f"[red]{escape(path)} isn't UTF-8 text.[/] Save it as UTF-8 and try again.")
        raise SystemExit(1)

@main.command()
@click.argument("command", nargs=-1, required=True)
@click.option("--gpus", "-g", default=1, help="Number of GPUs")
@click.option("--priority", "-p", default=0, help="Higher runs first")
@click.option(
    "--after",
    multiple=True,
    help="Job ID(s) that must finish before this runs (repeatable)",
)
@click.option("--memory-tag", "--mem", default=None, help="Memory tag for limits")
@click.option("--timeout", "-t", default=None, help="Stop the job after this long: seconds, or like 30m or 2h")
@click.option("--retries", default=0, type=int, help="Auto-retry on failure up to N times")
@click.option("--dash", is_flag=True, help="Display the dashboard")
@click.option(
    "--no-wait",
    is_flag=True,
    help="Enqueue the job and exit without waiting",
)
def run(
    command: tuple[str],
    gpus: int,
    priority: int,
    after: tuple[str],
    memory_tag: Optional[str],
    timeout: Optional[str],
    retries: int,
    dash: bool,
    no_wait: bool,
):
    """Run a command or .py file"""
    from . import jobspec

    # One quoted string ("python3 x.py --n 5") is split like the web UI does;
    # several words were already split by your shell and are kept as given.
    text = command[0] if len(command) == 1 else cmdline.join(command)
    errors = []
    try:
        cmd_list = jobspec.parse_command(text, os.getcwd())
    except ValueError as exc:
        errors.append(str(exc))
    try:
        options = jobspec.check_job_options(gpus=gpus, priority=priority, time_limit=timeout, retries=retries)
    except jobspec.JobSpecError as exc:
        errors.extend(e["message"] for e in exc.errors)
    if errors:
        for message in errors:
            console.print(f"[red]{escape(message)}[/]")
        sys.exit(1)
    gpus, priority, timeout, retries = (options[k] for k in ("gpus", "priority", "time_limit", "retries"))

    _refuse_over_gpu_limit(gpus)

    if dash:
        import ravel.scheduler as sched
        sched.DASHBOARD_MODE = True

    depends_on = list(after) if after else None
    job_id = add_job(
        cmd_list,
        gpus=gpus,
        priority=priority,
        depends_on=depends_on,
        memory_tag=memory_tag,
        cwd=os.getcwd(),
        timeout=timeout,
        max_retries=retries,
    )

    if not daemon_running():
        start_daemon()

    if dash:
        from .dashboard import dashboard
        dashboard()

    if no_wait:
        console.print(f"[dim]Enqueued {job_id}. Exiting (no-wait).[/]")
        return

    _wait_for_job(job_id)

    console.print("[bold cyan]All done! Exiting.[/]")


@main.command()
def queue():
    """List the queued jobs"""
    list_jobs()

@main.command()
@click.option("--queued", "only_queued", is_flag=True, help="Clear only queued jobs")
@click.option("--all", "all_jobs", is_flag=True, help="Clear all jobs (dangerous)")
@click.option("-y", "--yes", is_flag=True, help="Skip confirmation")
def clear(only_queued: bool, all_jobs: bool, yes: bool):
    """Clear queued jobs or all jobs"""
    from .store import clear_jobs

    if all_jobs and only_queued:
        console.print("[red]Choose only one of --all or --queued[/]")
        return

    if all_jobs:
        if not yes and not click.confirm("Clear ALL jobs? This cannot be undone."):
            return
        deleted = clear_jobs()
        console.print(f"[yellow]Cleared {deleted} jobs.[/]")
        return

    deleted = clear_jobs(["queued"])
    console.print(f"[green]Cleared {deleted} queued jobs.[/]")

@main.command()
@click.argument("job_id")
def stop(job_id: str):
    """Stop a running job by ID"""
    try:
        outcome = actions.stop(job_id, accounts.cli_owner())
    except actions.ActionRefused as exc:
        console.print(f"[yellow]{escape(exc.message)}[/]")
        return
    if not outcome.ok:
        console.print(f"[red]{escape(outcome.message)}[/]")
        raise SystemExit(1)
    console.print(f"[yellow]{escape(outcome.message)}[/]")


def _print_job_output(job: dict) -> bool:
    """Print a job's output, streaming its log file in chunks.

    Falls back to the tail stored in the database if the log file is gone.
    Returns False if there was nothing to print.
    """
    from .store import job_log_path

    try:
        with open(job_log_path(job["id"]), encoding="utf-8", errors="replace") as f:
            printed = False
            while True:
                chunk = f.read(64 * 1024)
                if not chunk:
                    break
                sys.stdout.write(chunk)
                printed = True
            sys.stdout.flush()
            return printed
    except FileNotFoundError:
        pass
    if job.get("stdout"):
        sys.stdout.write(job["stdout"])
        sys.stdout.flush()
        return True
    return False


@main.command()
@click.argument("job_id")
@click.option("--follow", "-f", is_flag=True, help="Stream live output (like tail -f)")
def tail(job_id: str, follow: bool):
    """Show the output of a job; --follow streams live like tail -f"""
    from .daemon import job_log_path

    job = get_job(job_id)
    if not job:
        console.print("[red]Job not found.[/]")
        return

    status = job["status"]
    log_path = job_log_path(job_id)

    if status == "canceled":
        console.print(f"[yellow]Job {job_id} was canceled before it started, so it has no output.[/]")
        return

    if status in {"done", "failed", "stopped"}:
        _print_job_output(job)
        return

    if status in {"queued", "blocked"} and not follow:
        console.print(f"[yellow]Job {job_id} has not started yet (status={status}).[/]")
        return

    if follow and status in {"queued", "blocked"}:
        console.print(f"[dim]Waiting for {job_id} to start (Ctrl+C to cancel)...[/]")
        try:
            while True:
                time.sleep(0.5)
                job = get_job(job_id)
                if not job:
                    return
                status = job["status"]
                if status == "running":
                    break
                if status in {"done", "failed", "stopped", "canceled"}:
                    console.print(f"[yellow]Job {job_id} ended with status={status}.[/]")
                    return
        except KeyboardInterrupt:
            return

    if not follow:
        if not _print_job_output(job):
            console.print(f"[dim]No output yet for {job_id}.[/]")
        return

    console.print(f"[dim]Streaming {job_id} (Ctrl+C to stop)...[/]")
    deadline = time.time() + 10
    while not os.path.exists(log_path) and time.time() < deadline:
        time.sleep(0.1)

    if not os.path.exists(log_path):
        console.print(f"[yellow]Log file not ready for {job_id}.[/]")
        return

    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            while True:
                line = f.readline()
                if line:
                    print(line, end="", flush=True)
                else:
                    current_job = get_job(job_id)
                    if not current_job or current_job["status"] != "running":
                        remaining = f.read()
                        if remaining:
                            print(remaining, end="", flush=True)
                        break
                    time.sleep(0.1)
    except KeyboardInterrupt:
        pass


def _refuse_over_gpu_limit(gpus: int) -> None:
    """Exit if this job could never start, rather than wait for it forever."""
    owner = accounts.cli_owner()
    problem = gpu_limits.request_problem(owner, gpus)
    if problem:
        console.print(f"[red]{escape(problem)}[/]")
        console.print(f"[dim]See or change it with: ravel user gpu-limit {escape(owner)}[/]")
        sys.exit(1)


@main.command()
@click.argument("job_id")
@click.option("--no-wait", is_flag=True, help="Enqueue and exit without waiting")
def retry(job_id: str, no_wait: bool):
    """Retry a failed, stopped or canceled job (re-queues with same command, settings, and dependencies)"""
    job = get_job(job_id)
    if not job:
        console.print("[red]Job not found.[/]")
        return

    retryable = {"failed", "stopped", "canceled"}
    if job["status"] not in retryable:
        console.print(
            f"[yellow]Job {job_id} is not retryable (status={job['status']}). "
            f"Only failed, stopped or canceled jobs can be retried.[/]"
        )
        return

    _refuse_over_gpu_limit(job.get("gpus") or 0)
    deps = get_job_deps(job_id)
    new_job_id = add_job(
        job["command"],
        gpus=job.get("gpus", 1),
        priority=job.get("priority", 0),
        depends_on=deps or None,
        memory_tag=job.get("memory_tag"),
        cwd=job.get("cwd"),
        retried_from=job_id,
        timeout=job.get("timeout"),
        recipe=job.get("recipe"),
        recipe_values=job.get("recipe_values"),
        submit_detail={"rerun_of": job_id},
    )
    history.record(job_id, history.RERUN, accounts.cli_owner(), new_job=new_job_id)

    if not daemon_running():
        start_daemon()

    console.print(f"[green]Retried {job_id} → {new_job_id}[/]")
    if no_wait:
        return

    _wait_for_job(new_job_id)
@main.command("history")
@click.argument("job_id")
def job_history(job_id: str):
    """Show who did what to a job, and when"""
    job = get_job(job_id)
    if not job:
        console.print(f"[red]There's no job {escape(job_id)}. It may have been cleared.[/]")
        raise SystemExit(1)
    events = history.job_history(job_id)
    if not events:
        console.print(f"[dim]Nothing has been recorded for {escape(job_id)} yet.[/]")
        return
    for event in events:
        console.print(escape(event["text"]), highlight=False)


@main.command()
@click.argument("file", type=click.Path(exists=True, dir_okay=False))
@click.option("--gpus", "-g", default=1, help="Number of GPUs")
@click.option("--priority", "-p", default=0, help="Higher runs first")
@click.option("--memory-tag", "--mem", default=None, help="Memory tag for limits")
@click.option("--timeout", "-t", default=None, help="Stop each job after this long: seconds, or like 30m or 2h")
@click.option("--retries", default=0, type=int, help="Auto-retry each job on failure up to N times")
@click.option("--no-wait", is_flag=True, help="Enqueue jobs and exit immediately")
def submit(file: str, gpus: int, priority: int, memory_tag: Optional[str], timeout: Optional[str], retries: int, no_wait: bool):
    """Submit a batch of jobs from a text file"""
    from . import jobspec
    from .store import add_dependencies

    lines = _read_job_file(file)

    try:
        options = jobspec.check_job_options(gpus=gpus, priority=priority, time_limit=timeout, retries=retries)
    except jobspec.JobSpecError as exc:
        for error in exc.errors:
            console.print(f"[red]{escape(error['message'])}[/]")
        sys.exit(1)
    defaults = {
        "gpus": options["gpus"],
        "priority": options["priority"],
        "memory_tag": memory_tag,
        "timeout": options["time_limit"],
        "max_retries": options["retries"],
    }

    # Check the whole file first: queue nothing if any line has a mistake.
    errors: list[str] = []
    jobs = _collect_submit_jobs(lines, defaults, errors=errors)
    parsed_jobs = []
    for idx, raw in enumerate(jobs, start=1):
        try:
            parsed_jobs.append(_parse_submit_line(
                raw, defaults["gpus"], defaults["priority"], defaults["memory_tag"], defaults["timeout"], defaults["max_retries"]
            ))
        except ValueError as exc:
            errors.append(f"job {idx}: {exc}")
            continue
        problem = gpu_limits.request_problem(accounts.cli_owner(), parsed_jobs[-1]["gpus"])
        if problem:
            errors.append(f"job {idx}: {problem}")
    if errors:
        console.print("[red]Nothing was queued, because of these mistakes:[/]")
        for err in errors:
            console.print(f"- {escape(err)}")
        sys.exit(1)

    if not jobs:
        console.print("[yellow]No jobs found in file.[/]")
        return

    if not daemon_running():
        start_daemon()

    job_ids = []
    name_to_id: dict[str, str] = {}
    submit_cwd = os.path.abspath(os.path.dirname(file))
    for entry in parsed_jobs:
        cmd_list = _shell_command(entry["command"])
        job_id = add_job(
            cmd_list,
            gpus=entry["gpus"],
            priority=entry["priority"],
            memory_tag=entry["memory_tag"],
            cwd=submit_cwd,
            timeout=entry["timeout"],
            max_retries=entry["max_retries"],
        )
        job_ids.append(job_id)
        if entry["name"]:
            name_to_id[entry["name"]] = job_id

    for entry, job_id in zip(parsed_jobs, job_ids):
        depends_on = []
        for dep in entry["after"]:
            depends_on.append(name_to_id.get(dep, dep))
        add_dependencies(job_id, depends_on)

    console.print(f"[green]Queued {len(job_ids)} jobs.[/]")
    if no_wait:
        return

    for job_id in job_ids:
        _wait_for_job(job_id)

@main.command()
@click.argument("file", type=click.Path(exists=True, dir_okay=False))
def validate(file: str):
    """Validate a Ravelfile or jobs file"""
    lines = _read_job_file(file)

    defaults = {"gpus": 1, "priority": 0, "memory_tag": None}
    errors = []
    jobs = _collect_submit_jobs(lines, defaults, errors=errors)

    parsed = []
    for idx, raw in enumerate(jobs, start=1):
        try:
            entry = _parse_submit_line(raw, defaults["gpus"], defaults["priority"], defaults["memory_tag"])
        except ValueError as exc:
            errors.append(f"job {idx}: {exc}")
            continue
        parsed.append(entry)

    names = {p["name"] for p in parsed if p["name"]}
    for idx, entry in enumerate(parsed, start=1):
        for dep in entry["after"]:
            if dep in names:
                continue
            if len(dep) == 8 and dep.isalnum():
                continue
            errors.append(f"job {idx}: unknown dependency '{dep}'")

    if errors:
        console.print("[red]Invalid Ravelfile/jobs file:[/]")
        for err in errors:
            console.print(f"- {escape(err)}")
        raise SystemExit(1)

    console.print("[green]Ravelfile/jobs file is valid.[/]")


def _parse_submit_line(
    raw: str,
    default_gpus: int,
    default_priority: int,
    default_memory_tag: Optional[str],
    default_timeout: Optional[int] = None,
    default_max_retries: int = 0,
) -> dict:
    if " -- " in raw:
        meta, command = raw.split(" -- ", 1)
        meta = meta.strip()
    else:
        meta = ""
        command = raw

    gpus = default_gpus
    priority = default_priority
    memory_tag = default_memory_tag
    timeout = default_timeout
    max_retries = default_max_retries
    name = None
    after: list[str] = []

    if meta:
        from . import jobspec

        parts = [p for p in meta.split() if p]
        for part in parts:
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            key = key.strip().lower()
            value = value.strip()
            setting = _RAVELFILE_SETTINGS.get(key)
            if setting:
                try:
                    checked = jobspec.check_setting(setting, value)
                except ValueError as exc:
                    raise ValueError(f"{key}={value}: {exc}") from None
                if setting == jobspec.GPUS:
                    gpus = checked
                elif setting == jobspec.PRIORITY:
                    priority = checked
                elif setting == jobspec.MEMORY_TAG:
                    memory_tag = checked
                elif setting == jobspec.TIMEOUT:
                    timeout = checked
                else:
                    max_retries = checked
            elif key == "name":
                name = value or None
            elif key in {"after", "depends"}:
                after = [v.strip() for v in value.split(",") if v.strip()]

    return {
        "command": command,
        "gpus": gpus,
        "priority": priority,
        "memory_tag": memory_tag,
        "timeout": timeout,
        "max_retries": max_retries,
        "name": name,
        "after": after,
    }


def _shell_command(command: str) -> list[str]:
    if os.name == "nt":
        return ["powershell", "-NoProfile", "-Command", command]
    return ["/bin/bash", "-lc", command]

# Ravelfile setting names, for SET lines and name=value metadata.
_RAVELFILE_SETTINGS = {
    "gpus": "gpus",
    "priority": "priority",
    "memory": "memory_tag",
    "mem": "memory_tag",
    "memory_tag": "memory_tag",
    "timeout": "time_limit",
    "retries": "retries",
    "max_retries": "retries",
}
# Where each checked setting goes in the defaults dict.
_DEFAULTS_KEYS = {"gpus": "gpus", "priority": "priority", "memory_tag": "memory_tag", "time_limit": "timeout", "retries": "max_retries"}


def _apply_ravelfile_set(line: str, defaults: dict) -> Optional[str]:
    """Apply a SET line to the defaults. Returns what's wrong with it, or None."""
    from . import jobspec

    parts = line.split(None, 2)
    if len(parts) < 3:
        return "SET needs a setting and a value, like SET GPUS 1"
    key = parts[1].strip().lower()
    value = parts[2].strip()
    setting = _RAVELFILE_SETTINGS.get(key)
    if not setting:
        known = ", ".join(sorted(k.upper() for k in ("gpus", "priority", "memory", "timeout", "retries")))
        return f"SET {parts[1]} isn't a setting; use one of {known}"
    try:
        defaults[_DEFAULTS_KEYS[setting]] = jobspec.check_setting(setting, value)
    except ValueError as exc:
        return f"SET {parts[1]} {value}: {exc}"
    return None


def _collect_submit_jobs(
    lines: list[str],
    defaults: dict,
    errors: Optional[list[str]] = None,
) -> list[str]:
    jobs: list[str] = []
    idx = 0
    while idx < len(lines):
        raw = lines[idx]
        line = raw.strip()
        if not line:
            idx += 1
            continue
        if line.startswith("#"):
            idx += 1
            continue

        if line.upper().startswith("SET "):
            problem = _apply_ravelfile_set(line, defaults)
            if problem and errors is not None:
                errors.append(f"line {idx + 1}: {problem}")
            idx += 1
            continue

        if line.upper().startswith("JOB "):
            line = raw[raw.upper().find("JOB") + 3 :].lstrip()

        command_lines = [line]
        heredoc_tag = _detect_heredoc_tag(line)
        if heredoc_tag:
            idx += 1
            while idx < len(lines):
                command_lines.append(lines[idx])
                if lines[idx].strip() == heredoc_tag:
                    break
                idx += 1
            if idx >= len(lines) or (lines[idx].strip() != heredoc_tag):
                if errors is not None:
                    errors.append(f"line {idx + 1}: unterminated heredoc '{heredoc_tag}'")
        jobs.append("\n".join(command_lines))
        idx += 1
    return jobs

def _detect_heredoc_tag(line: str) -> Optional[str]:
    if "<<'" in line:
        start = line.split("<<'", 1)[1]
        if "'" in start:
            return start.split("'", 1)[0]
    if "<<\"" in line:
        start = line.split("<<\"", 1)[1]
        if "\"" in start:
            return start.split("\"", 1)[0]
    if "<<" in line:
        start = line.split("<<", 1)[1].strip()
        if start:
            return start.split()[0]
    return None

@main.command()
def version():
    from . import __version__
    click.echo(f"ravel-scheduler {__version__}")

@main.command()
def dash():
    """Display the dashboard"""
    from .dashboard import dashboard
    dashboard()


@main.command()
@click.option("--host", default="127.0.0.1", help="Address to listen on (127.0.0.1 is this computer only)")
@click.option("--port", default=8000, type=int, help="Port to serve")
@click.option(
    "--threads",
    default=None,
    type=click.IntRange(min=4),
    help="How many requests to handle at once (default 16; each open job page following a log uses one)",
)
def web(host: str, port: int, threads: Optional[int]):
    """Start the web UI"""
    import errno

    from . import accounts
    from .store import set_meta, state_dir
    from ravel_web.app import create_app
    from ravel_web.server import DEFAULT_THREADS, make_server

    local = host in accounts.LOCAL_HOSTS
    if not local and not accounts.has_admin():
        if not _stdin_is_terminal():
            console.print(
                f"[red]ravel web won't listen on {escape(host)} until an admin account exists, "
                "so nobody else can use it unprotected.[/]\n"
                "Create one with: ravel user create-admin <username>"
            )
            raise SystemExit(1)
        console.print(
            f"[bold]First-time setup[/]\nOthers on your network will be able to reach ravel at {escape(host)}. "
            "Before that, create the admin account: the one who invites everyone else."
        )
        _prompt_create_admin()

    app = create_app(require_sign_in=not local)
    try:
        server = make_server(app, host, port, threads or DEFAULT_THREADS)
    except OSError as exc:
        if os.name == "nt" and exc.errno == errno.EACCES:
            # Windows says this both for a port another program holds and for
            # one it has set aside for itself.
            console.print(
                f"[red]Port {port} on {escape(host)} is already in use, or reserved by Windows.[/] "
                "Is ravel web already running? Stop it, or pick another port with --port."
            )
        elif exc.errno == errno.EADDRINUSE:
            console.print(
                f"[red]Port {port} on {escape(host)} is already in use.[/] Is ravel web already running? "
                "Stop it, or pick another port with --port."
            )
        else:
            console.print(f"[red]ravel web can't listen on {escape(host)}:{port}: {escape(str(exc))}[/]")
        raise SystemExit(1)

    # Remember the address, so `ravel user invite` can print links that work.
    url = accounts.web_url_for(host, port)
    set_meta("web_url", url)
    console.print(f"[green]ravel web is running at[/] {url}  [dim](Ctrl+C to stop)[/]")
    console.print(f"[dim]Jobs, accounts and recipes: {escape(state_dir())}[/]", soft_wrap=True)
    if local and not accounts.accounts_exist():
        console.print("[dim]Only this computer can reach it, and there are no accounts yet, so there's no sign-in.[/]")
    else:
        console.print("[dim]Everyone signs in. Invite others with: ravel user invite <username>[/]")
    previous = _stop_on_sigterm()
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
        _restore_sigterm(previous)
    console.print("Stopped ravel web.")


def _stop_on_sigterm():
    """Stop cleanly on SIGTERM (what `kill` and service managers like systemd
    send) as well as Ctrl+C. Returns the handler it replaced, or None."""
    import signal

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    try:
        return signal.signal(signal.SIGTERM, stop)
    except ValueError:  # not the main thread (some test runners)
        return None


def _restore_sigterm(previous) -> None:
    import signal

    if previous is not None:
        signal.signal(signal.SIGTERM, previous)


def _stdin_is_terminal() -> bool:
    """Whether we can ask questions (passwords need a real terminal)."""
    return sys.stdin.isatty()


def _prompt_create_admin(username: Optional[str] = None) -> None:
    """Ask for an admin's username and password until they're valid, then create it."""
    import getpass

    from . import accounts

    while True:
        name = username or click.prompt("Admin username", default=getpass.getuser())
        try:
            name = accounts.check_username(name)
            if accounts.get_user(name):
                raise accounts.AccountError(
                    f"There's already an account called {name}. Choose another username."
                )
            break
        except accounts.AccountError as exc:
            console.print(f"[yellow]{exc}[/]")
            if username:
                raise SystemExit(1)

    console.print(f"Choose a password (at least {accounts.MIN_PASSWORD_LENGTH} characters; it won't show as you type).")
    while True:
        password = click.prompt("Password", hide_input=True)
        confirm = click.prompt("Type it again", hide_input=True)
        try:
            accounts.create_admin(name, password, confirm)
            break
        except accounts.AccountError as exc:
            console.print(f"[yellow]{exc}[/]")
    console.print(f"[green]Admin account {name} created.[/] Invite people with: ravel user invite <username>")


@main.group()
def recipes():
    """Manage recipes: forms for starting jobs from the web UI"""
    pass


@recipes.command("init")
def recipes_init():
    """Add two working starter recipes to try, copy and change"""
    from . import recipes as recipe_files, starter
    from .store import state_dir

    try:
        done = starter.init()
    except PermissionError:
        console.print(f"[red]ravel isn't allowed to write in {escape(state_dir())}.[/] Check who owns that folder.")
        sys.exit(1)
    except OSError as exc:
        console.print(f"[red]The starter recipes couldn't be added:[/] {escape(str(exc))}")
        sys.exit(1)
    for path in done.added:
        console.print(f"[green]✓ Added[/] {escape(path)}", soft_wrap=True)
    for path in done.kept:
        console.print(f"[dim]- Kept yours: {escape(path)}[/]", soft_wrap=True)
    if not done.added:
        console.print("Nothing to add: you have them all. To get an original back, rename or delete your copy and run this again.", soft_wrap=True)
        return
    console.print(
        "\nThey're on the New job page now: start the web UI with `ravel web`, or see what one would run with "
        "`ravel recipes try feature-pipeline`.\n"
        f"To make your own, copy a file in {escape(recipe_files.recipes_dir())} to a new name and change it. "
        "docs/recipes.md goes through one line by line.",
        soft_wrap=True,
    )


@recipes.command("check")
@click.argument("file", required=False, type=click.Path(exists=True, dir_okay=False))
def recipes_check(file: Optional[str]):
    """Check every recipe file, or just FILE, and say what's wrong"""
    from rich.markup import escape

    from . import recipes as recipe_files

    if file:
        try:
            recipe = recipe_files.load_recipe(file)
        except recipe_files.RecipeError as exc:
            console.print(f"[red]✗ {escape(os.path.basename(file))}:[/] {escape(str(exc))}")
            sys.exit(1)
        console.print(f"[green]✓ {escape(recipe.id)}[/] {escape(recipe.name)} {_recipe_summary(recipe)}")
        return

    book = recipe_files.load_recipes()
    if not book.recipes and not book.problems:
        console.print(f"No recipes yet. Add two examples with `ravel recipes init`, or your own files (.yaml) to {escape(book.directory)}")
        return
    for recipe in book.recipes.values():
        console.print(f"[green]✓ {escape(recipe.id)}[/] {escape(recipe.name)} {_recipe_summary(recipe)}")
    for problem in book.problems:
        console.print(f"[red]✗ {escape(problem.file)}:[/] {escape(problem.message)}")
    if book.problems:
        count = len(book.problems)
        console.print(
            f"[yellow]{count} recipe file{'s' if count != 1 else ''} skipped. "
            "Fix and save; the web UI picks up the change without a restart.[/]"
        )
        sys.exit(1)
    console.print(f"[dim]All recipes in {escape(book.directory)} are fine.[/]")


@recipes.command("try")
@click.argument("recipe_id")
@click.argument("values", nargs=-1)
def recipes_try(recipe_id: str, values: tuple[str]):
    """Show the command a recipe would run with VALUES (name=value ...), without running it"""
    from rich.markup import escape

    from . import recipes as recipe_files

    book = recipe_files.load_recipes()
    recipe = book.get(recipe_id)
    if recipe is None:
        skipped = next((p for p in book.problems if os.path.splitext(p.file)[0] == recipe_id), None)
        if skipped:
            console.print(f"[red]{escape(skipped.file)} is skipped:[/] {escape(skipped.message)}")
        else:
            known = ", ".join(book.recipes) or "none yet"
            console.print(f"[red]There's no recipe called {escape(recipe_id)}.[/] Recipes: {escape(known)}")
        sys.exit(1)

    entered = {}
    for item in values:
        name, sep, value = item.partition("=")
        if not sep:
            console.print(f"[red]Write each value as name=value, like rows=5000 (got {escape(item)}).[/]")
            sys.exit(1)
        entered[name.strip()] = value
    try:
        filled = recipe_files.fill_recipe(recipe, entered)
    except recipe_files.RecipeValuesError as exc:
        for error in exc.errors:
            console.print(f"[red]✗ {escape(error['field'])}:[/] {escape(error['message'])}")
        sys.exit(1)

    console.print(f"[green]✓ {escape(recipe.name)}[/] would run, in {escape(filled.cwd)}:")
    console.print(escape(cmdline.join(filled.command)), soft_wrap=True)
    console.print("[dim]One argument per line, exactly as the program receives them:[/]")
    for index, arg in enumerate(filled.command):
        console.print(f"  [dim]{index}[/] {escape(repr(arg))}", soft_wrap=True)


def _recipe_summary(recipe) -> str:
    count = len(recipe.fields)
    return f"[dim]({count} field{'s' if count != 1 else ''})[/]"


@main.group()
def user():
    """Manage who can use the web UI"""
    pass


@user.command("invite")
@click.argument("username")
@click.option(
    "--role",
    type=click.Choice(["member", "power-user", "admin"], case_sensitive=False),
    default="member",
    show_default=True,
    help="member: recipes only · power-user: may also type commands · admin: manages people and jobs",
)
@click.option("--url", "base_url", default=None, help="Web address teammates use, e.g. http://gpu-box:8000")
def user_invite(username: str, role: str, base_url: Optional[str]):
    """Create an account and print a one-time link to set its password"""
    import getpass

    from . import accounts

    try:
        token = accounts.invite_user(username, role, invited_by=getpass.getuser())
    except accounts.AccountError as exc:
        console.print(f"[red]{exc}[/]")
        raise SystemExit(1)
    created = accounts.get_user(username)
    _print_link(
        f"Invite for {created['username']} ({created['role_label']})",
        accounts.link_url(token, accounts.resolve_web_url(base_url)),
        base_url,
    )


@user.command("reset-password")
@click.argument("username")
@click.option("--url", "base_url", default=None, help="Web address teammates use, e.g. http://gpu-box:8000")
def user_reset_password(username: str, base_url: Optional[str]):
    """Turn off a password now and print a one-time link to choose a new one"""
    from . import accounts

    try:
        token = accounts.reset_password(username)
    except accounts.AccountError as exc:
        console.print(f"[red]{exc}[/]")
        raise SystemExit(1)
    target = accounts.get_user(username)
    console.print(f"{target['username']}'s old password no longer works.")
    _print_link(
        f"Password reset for {target['username']}",
        accounts.link_url(token, accounts.resolve_web_url(base_url)),
        base_url,
    )


@user.command("list")
def user_list():
    """Show everyone's account, role and status"""
    from . import accounts

    users = accounts.list_users()
    if not users:
        console.print("[yellow]No accounts yet.[/] Invite someone with: ravel user invite <username>")
        return
    width = max(len(u["username"]) for u in users)
    for u in users:
        console.print(
            f"{u['username']:<{width}}  {u['role_label']:<10}  {accounts.describe_status(u)}"
            + ("" if u["gpu_limit"] is None else f"  (GPU limit {u['gpu_limit']})"),
            markup=False,
        )


@user.command("gpu-limit")
@click.argument("username")
@click.argument("limit", required=False)
def user_gpu_limit(username: str, limit: Optional[str]):
    """Show or set how many GPUs someone's jobs can use at once (none: no limit)"""
    try:
        if limit is None:
            person = accounts.get_user(username)
            if not person:
                raise accounts.AccountError(f"There's no account called {username}. See everyone with: ravel user list")
        else:
            person = accounts.set_gpu_limit(username, limit)
    except accounts.AccountError as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise SystemExit(1)
    console.print(escape(accounts.describe_gpu_limit(person)))
    from .store import list_jobs as stored_jobs

    using = gpu_limits.Usage(stored_jobs(["running"])).used(person["username"])
    if using:
        console.print(f"[dim]Their running jobs use {gpu_limits.count(using)} now.[/]")


@user.command("create-admin")
@click.argument("username", required=False)
def user_create_admin(username: Optional[str]):
    """Create an admin account, asking for its password"""
    if not _stdin_is_terminal():
        console.print("[red]create-admin asks for a password, so run it in a terminal.[/]")
        raise SystemExit(1)
    _prompt_create_admin(username)


def _print_link(what: str, url: str, base_url: Optional[str]) -> None:
    from . import accounts

    console.print(f"[green]{what}[/], valid for 7 days and usable once:")
    print(f"  {url}")
    if not base_url and accounts.is_local_url(url):
        console.print(
            "[dim]This link only opens on this computer. For teammates, start the web UI "
            "with `ravel web --host 0.0.0.0` first, or pass --url with the address they use.[/]"
        )
    else:
        console.print("[dim]Send it to them privately: anyone with the link can use it.[/]")

@main.command()
@click.option("--limit", "-l", default=10, help="Number of recent jobs to show")
@click.option("--failed", "only_failed", is_flag=True, help="Show only failed jobs")
@click.option("--passed", "only_passed", is_flag=True, help="Show only passed jobs")
@click.option("--blocked", "only_blocked", is_flag=True, help="Show only blocked jobs")
@click.option(
    "--status",
    "status_filter",
    default=None,
    help="Filter by status: queued,running,done,failed,blocked",
)
def logs(limit: int, only_failed: bool, only_passed: bool, only_blocked:bool, status_filter: Optional[str]):
    """Show recent jobs with summaries"""
    from .store import list_recent_jobs

    if only_failed and only_passed:
        console.print("[red]Choose only one of --failed, --passed, or --blocked[/]")
        return

    if status_filter and (only_failed or only_passed):
        console.print("[red]Choose either --status or --failed/--passed/--blocked[/]")
        return

    statuses = None
    if only_failed:
        statuses = ["failed"]
    elif only_passed:
        statuses = ["done"]
    elif only_blocked:
        statuses = ["blocked"]
    elif status_filter:
        statuses = [s.strip() for s in status_filter.split(",") if s.strip()]

    limit = max(1, limit)
    jobs = list_recent_jobs(limit, statuses=statuses)
    if not jobs:
        console.print("[yellow]No jobs found.[/]")
        return

    console.print(f"[bold]Last {len(jobs)} jobs:[/]")
    for job in jobs:
        raw_status = job["status"]
        if raw_status == "done":
            status = "[bold green]done[/]"
        elif raw_status == "failed":
            status = "[bold red]failed[/]"
        elif raw_status == "blocked":
            status = "[bold yellow]blocked[/]"
        elif raw_status in ("stopped", "canceled"):
            status = f"[yellow]{raw_status}[/]"
        else:
            status = raw_status
        cmd = " ".join(job["command"])
        created = job.get("created_at") or "-"
        finished = job.get("finished_at") or "-"
        rc = job.get("returncode")
        rc_text = "-" if rc is None else str(rc)
        cwd = job.get("cwd") or "-"
        extra = f" cwd={cwd}" if raw_status == "failed" else ""
        owner = job.get("owner") or "-"
        console.print(
            f"{job['id']} {status} rc={rc_text} owner={owner} "
            f"created={created} finished={finished}{extra} :: {cmd}"
        )


@main.group()
def daemon():
    """Manage the ravel daemon"""
    pass


@daemon.command("start")
def daemon_start():
    """Start the daemon"""
    start_daemon()


@daemon.command("stop")
def daemon_stop():
    """Stop the daemon"""
    stop_daemon()


@daemon.command("status")
@click.option("--verbose", "-v", is_flag=True, help="Show detailed status")
def daemon_show_status(verbose: bool):
    """Show daemon status"""
    status = daemon_status()
    console.print(f"[bold]Daemon:[/] {status}")
    if not verbose:
        return
    from .store import list_recent_jobs
    from .daemon import _read_pid
    pid = _read_pid()
    console.print(f"pid={pid if pid else '-'}")
    console.print(f"db={os.environ.get('RAVEL_DB_PATH', '') or 'default'}")
    recent = list_recent_jobs(1)
    if recent:
        job = recent[0]
        console.print(
            f"last_job={job['id']} status={job['status']} created={job.get('created_at','-')}"
        )


def _wait_for_job(job_id: str) -> None:
    while True:
        job = get_job(job_id)
        if not job:
            time.sleep(0.3)
            continue
        if job["status"] in {"done", "failed", "stopped"}:
            _print_job_output(job)
            if job["stderr"]:
                console.print(job["stderr"].strip(), style="red", markup=False)
            status = job["status"]
            console.print(f"[bold green]Finished[/] {job_id} — {status}")
            return
        time.sleep(0.3)

if __name__ == "__main__":
    main()
