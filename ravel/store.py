import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional

from .utils import console


def _state_dir() -> str:
    return os.environ.get(
        "RAVEL_STATE_DIR",
        os.path.join(os.path.expanduser("~"), ".ravel"),
    )


def state_dir() -> str:
    """Where ravel keeps its database, logs and recipes (~/.ravel by default)."""
    return _state_dir()


def db_path() -> str:
    return os.environ.get("RAVEL_DB_PATH", os.path.join(_state_dir(), "ravel.db"))


def _ensure_state_dir() -> None:
    os.makedirs(_state_dir(), exist_ok=True)


def job_log_path(job_id: str) -> str:
    """The job's live log: its stdout and stderr, merged."""
    return os.path.join(_state_dir(), "logs", f"{job_id}.log")


def job_exit_path(job_id: str) -> str:
    """Where the job wrapper records the command's exit code (see runner.py)."""
    return os.path.join(_state_dir(), "logs", f"{job_id}.exit")


# Only the end of a job's output is kept in the database (jobs.stdout); the
# full output stays in the job's log file. This keeps the database small and
# avoids reading a whole multi-GB training log into memory.
OUTPUT_TAIL_BYTES = 64 * 1024


# Who started a job: a ravel username, or one of these when there is none.
CLI_OWNER = "cli"  # started from the CLI by an OS user with no ravel account
EARLIER_JOBS_OWNER = "earlier jobs"  # created before ravel recorded owners
# How long a cancel can be undone, and how long a removed job can be restored.
UNDO_CANCEL_SECONDS = 10
UNDO_REMOVE_SECONDS = 10  # for whoever removed their own job; admins have RESTORE_DAYS
# The page shows Undo for all of that; a click at the last moment still has to get here.
UNDO_SLACK_SECONDS = 0.9
RESTORE_DAYS = 30
MAX_WORKERS_META = "max_workers"  # how many jobs at once the scheduler last started with

# Final statuses: the job won't run (again). Only these can be removed.
FINISHED_STATUSES = ("done", "failed", "stopped", "canceled")

# Who did something to a job that no actor asked for: timeouts, automatic
# retries and recovery after a restart (see ravel/history.py).
RAVEL_ACTOR = "ravel"


def truncation_note(omitted_bytes: int, log_path: str) -> str:
    return f"[... {omitted_bytes} earlier bytes not stored; full log: {log_path}]\n"


def decode_output(data: bytes) -> str:
    """Job output as text, with Windows line endings (\\r\\n) made plain."""
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n")


def read_log_tail(log_path: str, max_bytes: int = OUTPUT_TAIL_BYTES) -> str:
    """Return at most the last ``max_bytes`` of a log, reading only that much.

    If earlier output was cut off, the result starts with a note saying how
    much, and where the full log is. Windows line endings become plain ones;
    the log file keeps the program's own.
    """
    try:
        with open(log_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - max_bytes)
            f.seek(start)
            data = f.read()
    except OSError:
        return ""
    if start == 0:
        return decode_output(data)
    # Drop the partial first line (and any split multi-byte character).
    newline = data.find(b"\n")
    if 0 <= newline < len(data) - 1:
        start += newline + 1
        data = data[newline + 1:]
    return truncation_note(start, log_path) + decode_output(data)


def connect() -> sqlite3.Connection:
    """An initialised connection, for other ravel modules (e.g. accounts)."""
    return _connect()


def _connect() -> sqlite3.Connection:
    _ensure_state_dir()
    conn = sqlite3.connect(db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    _init_db(conn)
    conn.commit()
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    except sqlite3.OperationalError:
        pass


def _init_db(conn: sqlite3.Connection) -> None:
    _ensure_meta_table(conn)
    version = _get_schema_version(conn)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            command TEXT NOT NULL,
            gpus INTEGER NOT NULL,
            priority INTEGER NOT NULL DEFAULT 0,
            memory_tag TEXT,
            cwd TEXT,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            gpus_assigned TEXT,
            pid INTEGER,
            returncode INTEGER,
            stdout TEXT,
            stderr TEXT,
            retried_from TEXT,
            timeout INTEGER,
            max_retries INTEGER NOT NULL DEFAULT 0,
            retry_count INTEGER NOT NULL DEFAULT 0,
            owner TEXT,
            recipe TEXT,
            recipe_values TEXT,
            canceled_at TEXT,
            removed_at TEXT,
            removed_by TEXT
        );
        CREATE TABLE IF NOT EXISTS job_deps (
            job_id TEXT NOT NULL,
            depends_on TEXT NOT NULL
        );
        """
    )
    _ensure_column(conn, "jobs", "priority", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "jobs", "memory_tag", "TEXT")
    _ensure_column(conn, "jobs", "cwd", "TEXT")
    _ensure_column(conn, "jobs", "pid", "INTEGER")
    _ensure_column(conn, "jobs", "retried_from", "TEXT")
    _ensure_column(conn, "jobs", "timeout", "INTEGER")
    _ensure_column(conn, "jobs", "max_retries", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "jobs", "retry_count", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "jobs", "pid_created", "REAL")
    _ensure_column(conn, "jobs", "owner", "TEXT")
    _ensure_column(conn, "jobs", "recipe", "TEXT")
    _ensure_column(conn, "jobs", "recipe_values", "TEXT")
    _ensure_column(conn, "jobs", "canceled_at", "TEXT")
    _ensure_column(conn, "jobs", "removed_at", "TEXT")
    _ensure_column(conn, "jobs", "removed_by", "TEXT")
    if version < 8:
        conn.execute(
            "UPDATE jobs SET owner = ? WHERE owner IS NULL", (EARLIER_JOBS_OWNER,)
        )
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_jobs_status_created
            ON jobs(status, created_at);
        CREATE INDEX IF NOT EXISTS idx_jobs_priority_created
            ON jobs(priority, created_at);
        CREATE INDEX IF NOT EXISTS idx_jobs_owner
            ON jobs(owner);
        CREATE INDEX IF NOT EXISTS idx_jobs_removed
            ON jobs(removed_at);
        CREATE TABLE IF NOT EXISTS job_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            action TEXT NOT NULL,
            actor TEXT NOT NULL,
            at TEXT NOT NULL,
            detail TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_job_events_job
            ON job_events(job_id, id);
        CREATE INDEX IF NOT EXISTS idx_job_deps_job
            ON job_deps(job_id);
        CREATE INDEX IF NOT EXISTS idx_job_deps_depends
            ON job_deps(depends_on);
        """
    )
    if version < 10:
        # Jobs from before the history existed: their submission is the one
        # thing we know (who and when), so start their history with it.
        conn.execute(
            """
            INSERT INTO job_events (job_id, action, actor, at)
            SELECT id, 'submitted', COALESCE(owner, ?), created_at FROM jobs
            WHERE id NOT IN (SELECT job_id FROM job_events)
            """,
            (EARLIER_JOBS_OWNER,),
        )
    if version < 5:
        _trim_stored_output(conn)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            role TEXT NOT NULL,
            password_hash TEXT,
            created_at TEXT NOT NULL,
            invited_by TEXT,
            password_set_at TEXT,
            gpu_limit INTEGER
        );
        CREATE TABLE IF NOT EXISTS user_links (
            token_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            purpose TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            used_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_user_links_user ON user_links(user_id);
        CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            csrf_token TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
        CREATE TABLE IF NOT EXISTS turns (
            owner TEXT PRIMARY KEY COLLATE NOCASE,
            turn INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS login_failures (
            username TEXT PRIMARY KEY COLLATE NOCASE,
            failures INTEGER NOT NULL DEFAULT 0,
            paused_until TEXT
        );
        """
    )
    _ensure_column(conn, "users", "gpu_limit", "INTEGER")  # NULL: no limit
    _set_schema_version(conn, 13)


def _trim_stored_output(conn: sqlite3.Connection) -> None:
    """Older versions stored each job's whole output; keep only its tail."""
    conn.execute(
        """
        UPDATE jobs
        SET stdout = '[... earlier output not stored; full log: '
                     || ? || '/logs/' || id || '.log]' || char(10)
                     || substr(stdout, -?)
        WHERE length(CAST(stdout AS BLOB)) > ?
        """,
        (_state_dir(), OUTPUT_TAIL_BYTES, OUTPUT_TAIL_BYTES),
    )


def _ensure_meta_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )


def _get_schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()
    if not row:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0


def get_meta(key: str) -> Optional[str]:
    with _connect() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(key: str, value: str) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )


def _set_schema_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute(
        """
        INSERT INTO meta (key, value)
        VALUES ('schema_version', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (str(version),),
    )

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
    retry_count: int = 0,
    owner: str = CLI_OWNER,
    recipe: Optional[str] = None,
    recipe_values: Optional[Dict] = None,
    submitted_by: Optional[str] = None,
    submit_detail: Optional[Dict] = None,
) -> str:
    """Queue a job. ``recipe`` and ``recipe_values`` record the recipe and the
    checked values it was started from, so it can be rerun from a form.

    The job's history starts with a "submitted" event by ``submitted_by``
    (the owner unless given; ravel for automatic retries) with
    ``submit_detail``, written in the same transaction as the job.
    """
    job_id = str(uuid.uuid4())[:8]
    created_at = datetime.now().isoformat(timespec="seconds")
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                id, command, gpus, priority, memory_tag, cwd, status, created_at,
                retried_from, timeout, max_retries, retry_count, owner,
                recipe, recipe_values
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                json.dumps(command),
                gpus,
                priority,
                memory_tag,
                cwd,
                "queued",
                created_at,
                retried_from,
                timeout,
                max_retries,
                retry_count,
                owner,
                recipe,
                json.dumps(recipe_values) if recipe_values is not None else None,
            ),
        )
        if depends_on:
            conn.executemany(
                "INSERT INTO job_deps (job_id, depends_on) VALUES (?, ?)",
                [(job_id, dep) for dep in depends_on],
            )
        _insert_event(conn, job_id, "submitted", submitted_by or owner, submit_detail, at=created_at)
    return job_id


# --- Job history (see ravel/history.py for the actions and their wording) ---

def add_job_event(job_id: str, action: str, actor: str, detail: Optional[Dict] = None) -> None:
    """Record that ``actor`` did ``action`` to a job, now."""
    with _connect() as conn:
        _insert_event(conn, job_id, action, actor, detail)


def _insert_event(
    conn: sqlite3.Connection,
    job_id: str,
    action: str,
    actor: str,
    detail: Optional[Dict] = None,
    at: Optional[str] = None,
) -> None:
    conn.execute(
        "INSERT INTO job_events (job_id, action, actor, at, detail) VALUES (?, ?, ?, ?, ?)",
        (
            job_id,
            action,
            actor,
            at or datetime.now().isoformat(timespec="seconds"),
            json.dumps(detail) if detail else None,
        ),
    )


def list_job_events(job_id: str) -> List[Dict]:
    """A job's history, oldest first."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT action, actor, at, detail FROM job_events WHERE job_id = ? ORDER BY id",
            (job_id,),
        ).fetchall()
    events = []
    for row in rows:
        event = dict(row)
        event["detail"] = json.loads(event["detail"]) if event["detail"] else {}
        events.append(event)
    return events


def add_dependencies(job_id: str, depends_on: List[str]) -> None:
    if not depends_on:
        return
    with _connect() as conn:
        conn.executemany(
            "INSERT INTO job_deps (job_id, depends_on) VALUES (?, ?)",
            [(job_id, dep) for dep in depends_on],
        )


def get_job(job_id: str) -> Optional[Dict]:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _row_to_job(row) if row else None


def get_job_deps(job_id: str) -> List[str]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT depends_on FROM job_deps WHERE job_id = ?", (job_id,)
        ).fetchall()
    return [row[0] for row in rows]


def _summary_columns(conn: sqlite3.Connection, alias: str = "") -> str:
    """All job columns except stdout, for queries that list many jobs.

    List views never show a job's output, so there's no need to load it for
    every row. Use get_job() for a job's full record.
    """
    prefix = f"{alias}." if alias else ""
    columns = [row[1] for row in conn.execute("PRAGMA table_info(jobs)")]
    return ", ".join(f"{prefix}{c}" for c in columns if c != "stdout")


def count_jobs_by_status() -> Dict[str, int]:
    """How many jobs have each status, not counting removed jobs."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) FROM jobs WHERE removed_at IS NULL GROUP BY status"
        ).fetchall()
    return {row[0]: row[1] for row in rows}


def _removed_filter(removed: Optional[bool], prefix: str = "AND") -> str:
    """SQL for list_jobs' ``removed``: False hides removed jobs, True lists only
    them, None lists both."""
    if removed is None:
        return ""
    return f" {prefix} removed_at IS {'NOT ' if removed else ''}NULL"


def list_jobs(statuses: Optional[Iterable[str]] = None, removed: Optional[bool] = False) -> List[Dict]:
    """List jobs without their stored output (see _summary_columns).

    Removed jobs are left out unless ``removed`` is True (only them) or None (all).
    """
    with _connect() as conn:
        columns = _summary_columns(conn)
        if statuses:
            statuses = list(statuses)
            placeholders = ",".join("?" for _ in statuses)
            rows = conn.execute(
                f"""
                SELECT {columns} FROM jobs
                WHERE status IN ({placeholders}){_removed_filter(removed)}
                ORDER BY created_at
                """,
                list(statuses),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {columns} FROM jobs{_removed_filter(removed, 'WHERE')} ORDER BY created_at"
            ).fetchall()
    return [_row_to_job(row) for row in rows]

def list_recent_jobs(limit: int = 10, statuses: Optional[Iterable[str]] = None) -> List[Dict]:
    """List the most recent jobs, not counting removed ones, without their stored output."""
    with _connect() as conn:
        columns = _summary_columns(conn)
        if statuses:
            statuses = list(statuses)
            placeholders = ",".join("?" for _ in statuses)
            rows = conn.execute(
                f"""
                SELECT {columns} FROM jobs
                WHERE status IN ({placeholders}) AND removed_at IS NULL
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                [*list(statuses), limit],
            ).fetchall()
        else:
            rows = conn.execute(
                f"""
                SELECT {columns} FROM jobs
                WHERE removed_at IS NULL
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
    return [_row_to_job(row) for row in rows]

def list_ready_jobs(limit: Optional[int] = None) -> List[Dict]:
    with _connect() as conn:
        limit_sql = f"LIMIT {int(limit)}" if limit else ""
        rows = conn.execute(
            f"""
            SELECT {_summary_columns(conn, "j")}
            FROM jobs j
            WHERE j.status = 'queued'
              AND NOT EXISTS (
                SELECT 1
                FROM job_deps d
                JOIN jobs dep ON dep.id = d.depends_on
                WHERE d.job_id = j.id
                  AND dep.status != 'done'
              )
            ORDER BY j.priority DESC, j.created_at ASC, j.rowid ASC
            """
            + limit_sql
        ).fetchall()
    return [_row_to_job(row) for row in rows]


def mark_blocked_jobs_due_to_failed_deps() -> int:
    """Block queued jobs that can never become ready: a dependency failed, is
    blocked, was stopped, or was canceled and can no longer be undone."""
    with _connect() as conn:
        result = conn.execute(
            """
            UPDATE jobs
            SET status = 'blocked'
            WHERE status = 'queued'
              AND EXISTS (
                SELECT 1
                FROM job_deps d
                JOIN jobs dep ON dep.id = d.depends_on
                WHERE d.job_id = jobs.id
                  AND (dep.status IN ('failed', 'blocked', 'stopped')
                       OR (dep.status = 'canceled' AND dep.canceled_at <= ?))
              )
            """,
            (_undo_cancel_limit(),),
        )
    return result.rowcount


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _seconds_ago(seconds: float) -> str:
    return (datetime.now() - timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _undo_cancel_limit() -> str:
    """Cancels up to this moment can't be undone any more. Precise, because
    rounding to seconds could take one off the time an actor was promised."""
    limit = datetime.now() - timedelta(seconds=UNDO_CANCEL_SECONDS + UNDO_SLACK_SECONDS)
    return limit.isoformat(timespec="milliseconds")


# --- Cancel, remove and restore (see ravel/actions.py) -----------------------
# Each changes the job only if it's still in the state the action needs, in
# one UPDATE, so two actors (or an actor and the daemon) can't both win.

def cancel_waiting_job(job_id: str) -> bool:
    """queued or blocked → canceled. False if it isn't waiting any more."""
    with _connect() as conn:
        result = conn.execute(
            """
            UPDATE jobs SET status = 'canceled', canceled_at = ?, finished_at = ?
            WHERE id = ? AND status IN ('queued', 'blocked') AND removed_at IS NULL
            """,
            (datetime.now().isoformat(timespec="milliseconds"), _now(), job_id),
        )
    return result.rowcount == 1


def undo_cancel(job_id: str) -> bool:
    """canceled → queued, within UNDO_CANCEL_SECONDS of the cancel."""
    with _connect() as conn:
        result = conn.execute(
            """
            UPDATE jobs SET status = 'queued', canceled_at = NULL, finished_at = NULL
            WHERE id = ? AND status = 'canceled' AND canceled_at > ? AND removed_at IS NULL
            """,
            (job_id, _undo_cancel_limit()),
        )
    return result.rowcount == 1


def remove_job(job_id: str, removed_by: str) -> bool:
    """Hide a finished job from the lists. False if it isn't finished or is already removed."""
    placeholders = ",".join("?" for _ in FINISHED_STATUSES)
    with _connect() as conn:
        result = conn.execute(
            f"""
            UPDATE jobs SET removed_at = ?, removed_by = ?
            WHERE id = ? AND removed_at IS NULL AND status IN ({placeholders})
            """,
            (datetime.now().isoformat(timespec="milliseconds"), removed_by, job_id, *FINISHED_STATUSES),
        )
    return result.rowcount == 1


def restore_job(job_id: str) -> bool:
    """Show a removed job again, within RESTORE_DAYS of its removal."""
    with _connect() as conn:
        result = conn.execute(
            """
            UPDATE jobs SET removed_at = NULL, removed_by = NULL
            WHERE id = ? AND removed_at IS NOT NULL AND removed_at > ?
            """,
            (job_id, _seconds_ago(RESTORE_DAYS * 86400)),
        )
    return result.rowcount == 1


def purge_removed_jobs() -> int:
    """Delete jobs removed more than RESTORE_DAYS ago, with their logs and history."""
    with _connect() as conn:
        cleared_ids, result = _delete_jobs(
            conn, "removed_at IS NOT NULL AND removed_at <= ?", [_seconds_ago(RESTORE_DAYS * 86400)]
        )
    _remove_job_files(cleared_ids)
    return result.rowcount if result.rowcount is not None else 0


def try_claim_job(job_id: str, gpus_assigned: List[int]) -> bool:
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        result = conn.execute(
            """
            UPDATE jobs
            SET status = 'running',
                started_at = ?,
                gpus_assigned = ?
            WHERE id = ? AND status = 'queued'
            """,
            (
                datetime.now().isoformat(timespec="seconds"),
                json.dumps(gpus_assigned),
                job_id,
            ),
        )
        if result.rowcount == 1:
            # A number rather than started_at, which can't tell apart jobs
            # that start within the same second.
            conn.execute(
                """
                INSERT OR REPLACE INTO turns (owner, turn)
                SELECT COALESCE(owner, ''), (SELECT COALESCE(MAX(turn), 0) + 1 FROM turns)
                FROM jobs WHERE id = ?
                """,
                (job_id,),
            )
        conn.execute("COMMIT")
    return result.rowcount == 1


def last_turns() -> Dict[str, int]:
    """Lowercase owner -> when a job of theirs last started, as a number that
    only goes up. Owners who never had one aren't in it."""
    with _connect() as conn:
        rows = conn.execute("SELECT owner, turn FROM turns").fetchall()
    return {row["owner"].lower(): row["turn"] for row in rows}


def set_job_assigned_gpus(job_id: str, gpus_assigned: List[int]) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE jobs SET gpus_assigned = ? WHERE id = ?",
            (json.dumps(gpus_assigned), job_id),
        )

def set_job_pid(job_id: str, pid: int, pid_created: Optional[float] = None) -> bool:
    """Record a running job's PID and its process start time.

    The start time lets a later reader tell whether ``pid`` still refers to
    this job or has been reused by another process.

    Returns False if the job is no longer running (e.g. ``ravel stop`` marked
    it stopped before its process started); the caller should kill the process.
    """
    with _connect() as conn:
        result = conn.execute(
            """
            UPDATE jobs SET pid = ?, pid_created = ?
            WHERE id = ? AND status = 'running'
            """,
            (pid, pid_created, job_id),
        )
    return result.rowcount == 1


def requeue_unstarted_job(job_id: str) -> bool:
    """Put a claimed job whose process never started back in the queue."""
    with _connect() as conn:
        result = conn.execute(
            """
            UPDATE jobs
            SET status = 'queued',
                started_at = NULL,
                gpus_assigned = NULL
            WHERE id = ? AND status = 'running' AND pid IS NULL
            """,
            (job_id,),
        )
    return result.rowcount == 1


def set_job_finished(
    job_id: str,
    status: str,
    returncode: Optional[int],
    stdout: str,
    stderr: str,
) -> bool:
    """Move a running job to a final status.

    Only applies while the job is still ``running``, so ``ravel stop`` and the
    daemon can't overwrite each other: whoever writes first wins. Returns True
    if this call set the status, False if the job had already finished.
    """
    finished_at = datetime.now().isoformat(timespec="seconds")
    with _connect() as conn:
        result = conn.execute(
            """
            UPDATE jobs
            SET status = ?,
                finished_at = ?,
                returncode = ?,
                stdout = ?,
                stderr = ?,
                pid = NULL,
                pid_created = NULL
            WHERE id = ? AND status = 'running'
            """,
            (status, finished_at, returncode, stdout, stderr, job_id),
        )
    return result.rowcount == 1


def set_stopped_job_exit(job_id: str, returncode: Optional[int], stdout: str) -> None:
    """Record the exit code and output of a job that ``ravel stop`` already marked stopped."""
    with _connect() as conn:
        conn.execute(
            """
            UPDATE jobs
            SET returncode = ?,
                stdout = ?
            WHERE id = ? AND status = 'stopped'
            """,
            (returncode, stdout, job_id),
        )


def clear_jobs_for_tests() -> None:
    if os.getenv("RAVEL_TEST_MODE") != "1":
        console.print("[red]Refusing to clear jobs outside test mode[/]")
        return
    with _connect() as conn:
        conn.execute("DELETE FROM job_deps")
        conn.execute("DELETE FROM job_events")
        conn.execute("DELETE FROM jobs")


def clear_jobs(statuses: Optional[Iterable[str]] = None) -> int:
    """Delete jobs, all of them if ``statuses`` is None, else those in ``statuses``.

    Only dependency edges that touch a deleted job are removed. A surviving
    queued job that depended on a deleted job which had not finished
    successfully can never become ready, so it is marked ``blocked``. Without
    that, the dropped edge would make it look ready (see list_ready_jobs).

    The deleted jobs' log and exit files are removed too.
    """
    if statuses is not None:
        statuses = list(statuses)
        if not statuses:
            return 0
    with _connect() as conn:
        if statuses is None:
            cleared_ids = [row[0] for row in conn.execute("SELECT id FROM jobs")]
            conn.execute("DELETE FROM job_deps")
            conn.execute("DELETE FROM job_events")
            result = conn.execute("DELETE FROM jobs")
        else:
            cleared_ids, result = _clear_jobs_with_statuses(conn, statuses)
    _remove_job_files(cleared_ids)
    return result.rowcount if result.rowcount is not None else 0


def _remove_job_files(job_ids: Iterable[str]) -> None:
    for job_id in job_ids:
        for path in (job_log_path(job_id), job_exit_path(job_id)):
            try:
                os.remove(path)
            except OSError:
                pass


def _clear_jobs_with_statuses(conn: sqlite3.Connection, statuses: List[str]):
    """Delete jobs in ``statuses`` and their dependency edges; see clear_jobs.

    Returns the deleted job IDs and the DELETE's cursor.
    """
    placeholders = ",".join("?" for _ in statuses)
    return _delete_jobs(conn, f"status IN ({placeholders})", statuses)


def _delete_jobs(conn: sqlite3.Connection, where: str, params: List):
    """Delete the jobs matching ``where``, their history and dependency edges.

    Queued jobs left behind that depended on a deleted job which hadn't
    finished successfully are blocked. Returns the deleted job IDs and the
    DELETE's cursor.
    """
    conn.execute("DROP TABLE IF EXISTS temp._cleared_jobs")
    conn.execute(
        f"""
        CREATE TEMP TABLE _cleared_jobs AS
        SELECT id, status FROM jobs WHERE {where}
        """,
        params,
    )
    cleared_ids = [row[0] for row in conn.execute("SELECT id FROM _cleared_jobs")]
    conn.execute(
        """
        UPDATE jobs
        SET status = 'blocked',
            stderr = 'dependency was cleared before it completed'
        WHERE status = 'queued'
          AND id NOT IN (SELECT id FROM _cleared_jobs)
          AND EXISTS (
            SELECT 1
            FROM job_deps d
            JOIN _cleared_jobs c ON c.id = d.depends_on
            WHERE d.job_id = jobs.id
              AND c.status != 'done'
          )
        """
    )
    conn.execute(
        """
        DELETE FROM job_deps
        WHERE job_id IN (SELECT id FROM _cleared_jobs)
           OR depends_on IN (SELECT id FROM _cleared_jobs)
        """
    )
    conn.execute(
        "DELETE FROM job_events WHERE job_id IN (SELECT id FROM _cleared_jobs)"
    )
    result = conn.execute(
        "DELETE FROM jobs WHERE id IN (SELECT id FROM _cleared_jobs)"
    )
    conn.execute("DROP TABLE temp._cleared_jobs")
    return cleared_ids, result


def _row_to_job(row: sqlite3.Row) -> Dict:
    job = dict(row)
    job["command"] = json.loads(job["command"])
    job["gpus_assigned"] = (
        json.loads(job["gpus_assigned"]) if job["gpus_assigned"] else []
    )
    if job.get("recipe_values"):
        job["recipe_values"] = json.loads(job["recipe_values"])
    return job
