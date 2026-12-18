# Ravel Usage Guide

This guide explains how to install and use Ravel from the CLI, including common flags and daemon controls.

## Install
1. Create and activate a virtual environment (recommended):
   - `python3 -m venv .venv`
   - `source .venv/bin/activate`
2. Install in editable mode:
   - `pip install -e .`

## Core Commands
1. Run a job:
   - `ravel run "python3 path/to/script.py"`
2. Enqueue without waiting for completion:
   - `ravel run --no-wait "python3 path/to/script.py"`
3. Priority scheduling (higher runs first):
   - `ravel run --priority 10 "python3 path/to/script.py"`
4. DAG dependencies:
   - `ravel run --after <job_id> "python3 path/to/script.py"`
5. Memory tags for resource limits:
   - `ravel run --memory-tag large "python3 path/to/script.py"`
6. Job timeout (kill if it runs longer than N seconds):
   - `ravel run --timeout 3600 "python3 path/to/script.py"`
   - Timed-out jobs are marked `failed` with `stderr` containing `"timed out after Ns"`.
   - Timeout is inherited when using `ravel retry`.
7. Auto-retry on failure (re-queues automatically up to N times):
   - `ravel run --retries 3 "python3 path/to/script.py"`
   - Each auto-retry increments `retry_count`; retries stop when `retry_count == max_retries`.
   - Works for both execution failures (non-zero exit) and timeouts.
   - Each retry job records the previous job ID in `retried_from`.
6. List queued and running jobs:
   - `ravel queue`
7. Live dashboard (watch running jobs):
   - `ravel dash`
   - Stays open until you exit (Ctrl+D or Ctrl+C)
   - Uses a full-screen terminal view (like vim)
8. Start the web UI:
   - `ravel web --host 127.0.0.1 --port 8000`
9. View recent jobs:
   - `ravel logs --limit 10`
   - `ravel logs --failed`
   - `ravel logs --passed`
   - `ravel logs --status queued,running,blocked`
10. Stream live output from a job (like `tail -f`):
    - `ravel tail <job_id>` — snapshot of current output
    - `ravel tail --follow <job_id>` — stream live until job finishes; Ctrl+C to detach
    - Works on running, done, and failed jobs. Queued jobs show a "not started" message.
    - Output is written to `~/.ravel/logs/<job_id>.log` and streamed directly from that file.
11. Clear jobs:
    - `ravel clear` (clears queued jobs and their log files; dependencies between the remaining jobs are kept)
    - `ravel clear --all` (clears all jobs and their log files)
12. Stop a running job:
    - `ravel stop <job_id>`
13. Retry a failed or stopped job:
    - `ravel retry <job_id>` — re-queues with the same command, GPUs, priority, memory tag, and dependencies
    - `ravel retry --no-wait <job_id>` — enqueue and exit without waiting
    - The new job records which job it was retried from (`retried_from` field).
14. Submit a batch file (Ravelfile or jobs.txt):
   - `ravel submit Ravelfile --no-wait`
   - `ravel submit jobs.txt --no-wait`
   - `ravel submit Ravelfile --timeout 1800 --retries 2` (global defaults for all jobs)
   - Each line is executed as-is via `/bin/bash -lc` (no re-quoting).
   - Ravelfile format:
     - `JOB <command>`
     - `SET PRIORITY <value>`, `SET GPUS <value>`, `SET MEMORY <value>`, `SET TIMEOUT <seconds>`, `SET RETRIES <n>`
     - Inline metadata: `JOB name=... priority=... gpus=... memory=... timeout=... retries=... after=... -- <command>`
   - `after=` can reference `name=` entries or existing job IDs.
   - Relative paths resolve from the directory containing the batch file.
   - Heredocs are supported (lines are grouped until the heredoc terminator).
   - On Windows (PowerShell), commands run via `powershell -NoProfile -Command`.
15. Validate a Ravelfile/jobs file:
   - `ravel validate Ravelfile`

## Sharing the web UI with your team
The web UI is open to anyone on this computer while it listens only on `127.0.0.1` (the default). To let teammates in, it needs accounts:

1. Start it on your network address, for example `ravel web --host 0.0.0.0`. The first time, it asks you to create the admin account: you choose a username and password.
   - On a server without an interactive terminal, run `ravel user create-admin <username>` first.
2. Invite each person: `ravel user invite maya` prints a link. Send it to them privately; it works once and expires after 7 days. They open it, choose a password (at least 10 characters), and they're set.
   - `--role member` (the default) can start jobs from recipes and manage their own jobs.
   - `--role power-user` can also type their own commands.
   - `--role admin` can invite people and manage everyone's jobs.
   - The link uses the address the web UI last started on. Use `--url http://gpu-box:8000` (or set `RAVEL_WEB_URL`) to give a different one.
3. See everyone and their status: `ravel user list`.
4. Someone forgot their password: `ravel user reset-password maya` turns their old password off straight away and prints a new link for them.

Anyone with a shell on this machine can run these commands, so they're meant for a trusted team.

Members and power users can only stop, cancel or rerun their own jobs; admins can manage anyone's. The web UI checks this on the server and says who can do it when it refuses. The command line isn't limited this way, since anyone with a shell on the machine can already stop anything it runs.

Every job shows who started it: `ravel logs`, `ravel queue`, the dashboard and the web UI all list its owner. Jobs you start from the command line belong to the ravel account with the same name as your login on this machine (`cli` if there isn't one), so it helps to invite teammates under their usual login names. Jobs from before owners were recorded show as `earlier jobs`.

Signing in:
- Once any account exists, or whenever the web UI listens beyond `127.0.0.1`, every page asks you to sign in first and then brings you back to where you were going. You stay signed in for 14 days, or until you click **Sign out**.
- After 5 wrong passwords in a row for a username, sign-in for that username pauses for a minute.
- A password reset signs that account out everywhere.
- If accounts exist but no one has chosen a password yet, the sign-in page says so; run `ravel user create-admin <username>` on the machine to get in.

## Daemon Controls
1. Start the daemon:
   - `ravel daemon start`
2. Check daemon status:
   - `ravel daemon status`
   - `ravel daemon status --verbose`
3. Stop the daemon:
   - `ravel daemon stop`

## Job Execution Model
1. Jobs are queued in a shared SQLite database so any terminal can observe them.
2. A daemon process picks jobs from the queue, assigns GPUs, and runs them. Each job only sees its assigned GPUs (via `CUDA_VISIBLE_DEVICES`), renumbered from 0.
3. Output is written to `~/.ravel/logs/<job_id>.log` (the database keeps its last 64 KiB) and printed when you run without `--no-wait`.

## Configuration
Ravel is configured by environment variables.

1. `RAVEL_STATE_DIR`
   - Directory for state files (defaults to `~/.ravel`).
2. `RAVEL_DB_PATH`
   - SQLite database path (defaults to `~/.ravel/ravel.db`).
3. `RAVEL_NO_GPU`
   - If `1`, bypass GPU checks (useful on CPU-only machines). Machines without `nvidia-smi` behave this way automatically, with a one-time warning.
4. `RAVEL_MAX_WORKERS`
   - Max concurrent jobs.
5. `RAVEL_MEMORY_LIMITS`
   - Comma-delimited limits for `--memory-tag` (example: `large=1,medium=2`).
6. `RAVEL_GPU_MAX_UTIL`
   - A GPU counts as free only below this utilization percent (default `20`).
7. `RAVEL_GPU_MAX_MEMORY`
   - A GPU counts as free only below this percent of its memory in use (default `20`).

## Troubleshooting
1. Daemon says running but jobs do not start:
   - Run `nvidia-smi`: a GPU must be below `RAVEL_GPU_MAX_UTIL` utilization and `RAVEL_GPU_MAX_MEMORY` memory use to count as free. Processes outside ravel count too.
   - Check the daemon log (`~/.ravel/daemon.log`) for `nvidia-smi failed` warnings.
   - Set `RAVEL_NO_GPU=1` to test scheduling without GPU checks.
2. Nothing appears in `ravel dash`:
   - Verify the daemon is running and that the same `RAVEL_DB_PATH` is used.
3. Stuck jobs:
   - Restart the daemon (`ravel daemon stop`, then start it again). On startup it recovers jobs left `running`: still-running ones are adopted, finished ones get their real outcome, and lost ones are marked `failed`. Restarting the daemon doesn't stop running jobs.
   - Use `ravel stop <job_id>` to end a job for good.
