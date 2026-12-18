# ravel
Fast, local GPU scheduler with a shared, cross-terminal job queue and daemon.

## Install
1. Create and activate a virtual environment (recommended):
   - `python3 -m venv .venv`
   - `source .venv/bin/activate`
2. Install in editable mode:
   - `pip install -e .`

## Build
1. macOS / Linux:
   - `./build.sh`
2. Windows (PowerShell):
   - `powershell -ExecutionPolicy Bypass -File build.ps1`
3. Cross-platform (Python):
   - `python build_helper.py`
4. To install dependencies during build:
   - `RAVEL_BUILD_DEPS=1 ./build.sh`

## Web UI Tutorial (Flask)
1. Start the daemon (if it is not running):
   - `ravel daemon start`
2. Launch the web UI:
   - `ravel web --host 127.0.0.1 --port 8000`
3. Open your browser:
   - `http://127.0.0.1:8000`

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

## Ravelfile Tutorial
1. Create a `Ravelfile` in your project root:
   ```text
   # Example Ravelfile
   # JOB <command>
   # SET PRIORITY <value>
   # SET GPUS <value>
   # SET MEMORY <value>

   SET GPUS 1
   SET PRIORITY 5

   JOB name=extract -- python3 examples/feature_pipeline.py --rows 5000 --dim 64 --sleep 0.1
   JOB name=features after=extract -- python3 examples/feature_pipeline.py --rows 12000 --dim 128 --sleep 0.05

   SET PRIORITY 10
   SET MEMORY large
   JOB name=train after=features -- python3 examples/feature_pipeline.py --rows 20000 --dim 256 --sleep 0.0
   ```
2. Validate it:
   - `ravel validate Ravelfile`
3. Submit it:
   - `ravel submit Ravelfile --no-wait`

## Usage
1. Run a job (auto-starts the daemon if needed):
   - `ravel run "python3 path/to/script.py"`
   - `ravel run --no-wait "python3 path/to/script.py"` (enqueue and exit immediately)
   - `ravel run --priority 10 "python3 path/to/script.py"` (higher runs first)
   - `ravel run --after <job_id> "python3 path/to/script.py"` (DAG dependency)
   - `ravel run --memory-tag large "python3 path/to/script.py"` (resource tag)
   - `ravel run --timeout 3600 "python3 path/to/script.py"` (kill after 1 hour)
   - `ravel run --retries 3 "python3 path/to/script.py"` (auto-retry up to 3 times on failure)
2. List queued/running jobs:
   - `ravel queue`
3. Watch jobs live from any terminal:
   - `ravel dash`
   - Stays open until you exit (Ctrl+D or Ctrl+C)
   - Uses a full-screen terminal view (like vim)
4. Start the web UI:
   - `ravel web --host 127.0.0.1 --port 8000`
5. Show recent job summaries:
   - `ravel logs --limit 10`
   - `ravel logs --failed`
   - `ravel logs --passed`
   - `ravel logs --status queued,running,blocked`
6. Stream live output from a running job (like `tail -f`):
   - `ravel tail <job_id>` (snapshot of current output)
   - `ravel tail --follow <job_id>` (stream until job finishes)
7. Clear jobs:
   - `ravel clear` (clears queued jobs and their log files; dependencies between the remaining jobs are kept)
   - `ravel clear --all` (clears all jobs and their log files)
8. Stop a running job:
   - `ravel stop <job_id>`
9. Retry a failed or stopped job (re-queues with same command and settings):
   - `ravel retry <job_id>`
   - `ravel retry --no-wait <job_id>` (enqueue and exit without waiting)
10. Manage the daemon:
   - `ravel daemon status`
   - `ravel daemon status --verbose`
   - `ravel daemon stop` (running jobs keep running; the next daemon to start picks them back up)
11. Submit a batch file:
   - `ravel submit Ravelfile --no-wait`
   - `ravel submit jobs.txt --no-wait`
   - Optional metadata: `JOB name=... priority=... gpus=... memory=... after=... -- <command>`
   - Relative paths resolve from the directory containing the batch file.
   - Heredocs are supported.
   - On Windows (PowerShell), commands run via `powershell -NoProfile -Command`.
12. Validate a Ravelfile/jobs file:
   - `ravel validate Ravelfile`

## Example
1. Start a long-running job from one terminal:
   - `ravel run "python3 examples/train.py"`
2. Watch it from another terminal:
   - `ravel dash`
3. Check the queue:
   - `ravel queue`
4. Submit a batch file:
   - `ravel submit examples/jobs.txt --no-wait`

## Notes
- State and logs live in `~/.ravel` by default.
- Override with `RAVEL_STATE_DIR` or `RAVEL_DB_PATH` if needed.
- Set `RAVEL_MAX_WORKERS` to control concurrency.
- Set `RAVEL_MEMORY_LIMITS` like `large=1,medium=2` to limit tags.
