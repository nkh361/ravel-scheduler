import json
import os
import sqlite3
import uuid
from datetime import datetime
from typing import Dict, Iterable, List, Optional

from .utils import console


def _state_dir() -> str:
    return os.environ.get(
        "RAVEL_STATE_DIR",
        os.path.join(os.path.expanduser("~"), ".ravel"),
    )


def db_path() -> str:
    return os.environ.get("RAVEL_DB_PATH", os.path.join(_state_dir(), "ravel.db"))


def _ensure_state_dir() -> None:
    os.makedirs(_state_dir(), exist_ok=True)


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
    _get_schema_version(conn)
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
            retry_count INTEGER NOT NULL DEFAULT 0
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
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_jobs_status_created
            ON jobs(status, created_at);
        CREATE INDEX IF NOT EXISTS idx_jobs_priority_created
            ON jobs(priority, created_at);
        CREATE INDEX IF NOT EXISTS idx_job_deps_job
            ON job_deps(job_id);
        CREATE INDEX IF NOT EXISTS idx_job_deps_depends
            ON job_deps(depends_on);
        """
    )
    _set_schema_version(conn, 4)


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
) -> str:
    job_id = str(uuid.uuid4())[:8]
    created_at = datetime.now().isoformat(timespec="seconds")
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                id, command, gpus, priority, memory_tag, cwd, status, created_at,
                retried_from, timeout, max_retries, retry_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            ),
        )
        if depends_on:
            conn.executemany(
                "INSERT INTO job_deps (job_id, depends_on) VALUES (?, ?)",
                [(job_id, dep) for dep in depends_on],
            )
    return job_id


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


def list_jobs(statuses: Optional[Iterable[str]] = None) -> List[Dict]:
    with _connect() as conn:
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            rows = conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE status IN ({placeholders})
                ORDER BY created_at
                """,
                list(statuses),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY created_at"
            ).fetchall()
    return [_row_to_job(row) for row in rows]

def list_recent_jobs(limit: int = 10, statuses: Optional[Iterable[str]] = None) -> List[Dict]:
    with _connect() as conn:
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            rows = conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE status IN ({placeholders})
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                [*list(statuses), limit],
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM jobs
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
            """
            SELECT j.*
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
                  AND dep.status IN ('failed', 'blocked')
              )
            """
        )
    return result.rowcount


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
        conn.execute("COMMIT")
    return result.rowcount == 1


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
        conn.execute("DELETE FROM jobs")


def clear_jobs(statuses: Optional[Iterable[str]] = None) -> int:
    """Delete jobs, all of them if ``statuses`` is None, else those in ``statuses``.

    Only dependency edges that touch a deleted job are removed. A surviving
    queued job that depended on a deleted job which had not finished
    successfully can never become ready, so it is marked ``blocked``. Without
    that, the dropped edge would make it look ready (see list_ready_jobs).
    """
    with _connect() as conn:
        if statuses is None:
            conn.execute("DELETE FROM job_deps")
            result = conn.execute("DELETE FROM jobs")
            return result.rowcount if result.rowcount is not None else 0

        statuses = list(statuses)
        if not statuses:
            return 0

        placeholders = ",".join("?" for _ in statuses)
        conn.execute("DROP TABLE IF EXISTS temp._cleared_jobs")
        conn.execute(
            f"""
            CREATE TEMP TABLE _cleared_jobs AS
            SELECT id, status FROM jobs WHERE status IN ({placeholders})
            """,
            statuses,
        )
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
        result = conn.execute(
            "DELETE FROM jobs WHERE id IN (SELECT id FROM _cleared_jobs)"
        )
        conn.execute("DROP TABLE temp._cleared_jobs")
    return result.rowcount if result.rowcount is not None else 0


def _row_to_job(row: sqlite3.Row) -> Dict:
    job = dict(row)
    job["command"] = json.loads(job["command"])
    job["gpus_assigned"] = (
        json.loads(job["gpus_assigned"]) if job["gpus_assigned"] else []
    )
    return job
