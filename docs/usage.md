# Ravel Usage Guide

This guide explains how to install and use Ravel from the CLI, including common flags and daemon controls.

The web UI has its own help pages, including a getting-started guide with pictures and an admin setup guide: run `ravel web` and open **Help** (`/docs`). You don't need to sign in to read them.

## Install
1. Create and activate a virtual environment (recommended):
   - `python3 -m venv .venv`
   - `source .venv/bin/activate`
   - On Windows (PowerShell): `python -m venv .venv`, then `.venv\Scripts\Activate.ps1`. See "Windows" in the README for how paths work.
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
   - `ravel run --timeout 1h "python3 path/to/script.py"` (seconds, or like `90s`, `30m`, `2h`)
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
   - Served by waitress with 16 threads; `--threads N` (at least 4) changes that. Each open job page following a log holds one thread while its stream is open.
   - Listening anywhere but `127.0.0.1`, `localhost` or `::1` needs an admin account first (see below). Ctrl+C or `kill` stops it.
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
13. Retry a failed, stopped or canceled job:
    - `ravel retry <job_id>` — re-queues with the same command, GPUs, priority, memory tag, and dependencies
    - `ravel retry --no-wait <job_id>` — enqueue and exit without waiting
    - The new job records which job it was retried from (`retried_from` field).
    - `ravel history <job_id>` shows who did what to a job and when, one line each: "Submitted by maya at 14:02", "Rerun from the command line at 14:10 as job 3f2a9c1e", "Timed out by ravel at 15:00, after its time limit of 1h". `ravel` means ravel did it by itself: a time limit, an automatic retry, or recovery after a restart. Times from earlier days include the date.
14. Submit a batch file (Ravelfile or jobs.txt):
   - `ravel submit Ravelfile --no-wait`
   - `ravel submit jobs.txt --no-wait`
   - `ravel submit Ravelfile --timeout 1800 --retries 2` (global defaults for all jobs)
   - Each line is executed as-is via `/bin/bash -lc` (no re-quoting).
   - Ravelfile format:
     - `JOB <command>`
     - `SET PRIORITY <value>`, `SET GPUS <value>`, `SET MEMORY <value>`, `SET TIMEOUT <seconds or 30m>`, `SET RETRIES <n>`
     - If any line has a mistake (like `gpus=abc`), `ravel submit` lists every one and queues nothing.
     - Inline metadata: `JOB name=... priority=... gpus=... memory=... timeout=... retries=... after=... -- <command>`
   - `after=` can reference `name=` entries or existing job IDs.
   - Relative paths resolve from the directory containing the batch file.
   - Heredocs are supported (lines are grouped until the heredoc terminator).
   - On Windows (PowerShell), commands run via `powershell -NoProfile -Command`.
15. Validate a Ravelfile/jobs file:
   - `ravel validate Ravelfile`

Which job starts next: higher priority always goes first. Among jobs of equal priority, the person with the fewest running jobs goes next, and if that's a tie, the person whose last job started longest ago. So when one person queues a big sweep, others' jobs take turns with it instead of waiting for all of it. If you're the only one with jobs waiting, they run in the order you added them. The web UI and `ravel queue` list waiting jobs in this order.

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
5. Keep one person from taking every GPU: `ravel user gpu-limit maya 2`, or set it on the **People** page, which admins see in the web UI.
   - Nobody has a limit until you set one, admins included, so if you're the only one using ravel you can use every GPU.
   - A limit counts the GPUs a person's running jobs hold. Their next job waits, even if other GPUs are free, and its page says why ("You're using 2 of your 2 GPUs"). Other people's jobs go past it.
   - Lowering a limit doesn't stop running jobs. `0` allows only jobs that need no GPU.
   - `ravel user gpu-limit maya` shows it, and `ravel user gpu-limit maya none` takes it away.
   - Jobs from the command line count too, if your login name on the machine has an account.

Anyone with a shell on this machine can run these commands, so they're meant for a trusted team.

Starting a job from the web UI: **New job** shows the recipes, each with its description. Pick one, fill in its fields and press **Run**. Each field is checked as you type, with a message under it saying how to fix it, and a sentence above Run says what will happen ("Runs Feature pipeline on 1 GPU and stops it after 24 hours if it's still running."). **More options** has GPUs, the time limit (24 hours unless the recipe sets one; empty for no limit), retries and priority; members can choose a priority up to 5. Power users and admins also get a **Command** tab.

Members and power users can only stop, cancel or rerun their own jobs; admins can manage anyone's. The web UI checks this on the server and says who can do it when it refuses. The command line isn't limited this way, since anyone with a shell on the machine can already stop anything it runs.

Every job shows who started it: `ravel logs`, `ravel queue`, the dashboard and the web UI all list its owner. Jobs you start from the command line belong to the ravel account with the same name as your login on this machine (`cli` if there isn't one), so it helps to invite teammates under their usual login names. Jobs from before owners were recorded show as `earlier jobs`.

Signing in:
- Once any account exists, or whenever the web UI listens beyond `127.0.0.1`, every page asks you to sign in first and then brings you back to where you were going. You stay signed in for 14 days, or until you click **Sign out**.
- After 5 wrong passwords in a row for a username, sign-in for that username pauses for a minute.
- A password reset signs that account out everywhere.
- If accounts exist but no one has chosen a password yet, the sign-in page says so; run `ravel user create-admin <username>` on the machine to get in.

## Recipes
A recipe turns a command into a simple form, so teammates can start a job by filling in a few fields instead of typing a command. Admins write them as YAML files in `~/.ravel/recipes/`; the file name (lowercase, like `features.yaml`) becomes the recipe's id.

To start from working examples, run `ravel recipes init`: it adds two recipes and the script they run, and never changes files you already have. The [admin guide to recipes](recipes.md) goes through one of them line by line and shows how to make your own.

A recipe looks like this:

```yaml
name: Feature pipeline
description: Builds features from synthetic records.
command: python examples/feature_pipeline.py --rows {rows} --dim {dim} --seed {seed}
working_dir: ~/ravel-scheduler   # where the job runs (default: your home folder)
gpus: 0                          # default 1
time_limit: 30m                  # like 90s, 30m, 2h or 1h 30m; leave out for no limit
fields:
  rows:
    type: number
    whole: true                  # no decimals
    min: 100
    max: 1000000
    default: 5000
    help: How many records to generate.
  dim:
    type: choice
    label: Embedding size
    choices: [32, 64, 128]
    default: 64
  seed:
    type: number
    whole: true
    default: 7
    help: Same seed, same results.
```

A `folder` field works the same way, with `within` listing the folders its value must be inside:

```yaml
  out:
    type: folder
    within: [~/results, /data/shared]
    default: ~/results
```

- Each `{name}` in the command is filled from the field of that name, and every field must be used. The command's first word can't be a placeholder. Write `{{` or `}}` for a literal brace.
- Field types: `text` (`min_length`, `max_length`, default 200), `number` (`min`, `max`, `whole`), `choice` (`choices`) and `folder` (`within`, required). Every field can have a `label` (shown on the form; defaults to the name), `help` and `default`. A field without a default must be filled in.
- YAML reads `yes`, `no`, `on` and `off` as true/false: put them in quotes to use them as words.
- `ravel recipes check` checks every recipe and says what's wrong with any that are skipped; `ravel recipes check draft.yaml` checks one file before you copy it in. Admins also see skipped files on the web dashboard.
- Edits are picked up as soon as you save; there's no need to restart `ravel web`.
- `ravel recipes try feature-pipeline rows=200 dim=32` shows the exact command a recipe would run with those values, one argument per line, without running it. Values you leave out take their defaults.

What a form can't do: each value fills in its own argument and jobs never go through a shell, so typing `; rm -rf ~` or `$(...)` into a field is just text. Values are checked before anything is queued: numbers must be in range, choices one of the listed ones, text can't contain line breaks or start with a dash (so it can't pose as an option like `--delete`), and folders must be inside `within` after following `..` and symlinks.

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
