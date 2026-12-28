# System Documentation

This document describes how Ravel works internally and how to contribute safely.

## Architecture Overview
Ravel is a lightweight local scheduler with three main components:

1. CLI (`ravel/cli.py`)
   - Entry point for commands like `ravel run`, `ravel queue`, `ravel dash`, and daemon controls.
2. Daemon (`ravel/daemon.py`)
   - Detached background process that pulls jobs from the queue and runs them.
   - Each job runs through a small wrapper (`ravel/runner.py`, started via `ravel/procs.py`) that records the job's exit code to a file.
3. Store (`ravel/store.py`)
   - SQLite-backed job store that enables cross-terminal visibility.
4. Web UI (`ravel_web/`)
   - A Flask app (`app.py`, `auth.py`, `logstream.py`) served by waitress (`server.py`) through `ravel web`. `make_server` binds before anything is printed, so a taken port fails at once with a plain message. It uses 16 threads by default (`--threads`, at least 4), sets the `Server` header to `ravel`, and keeps waitress's defaults of sending output as it's written (so log stream events aren't held back) and closing connections idle for 120 seconds (a quiet log stream's 15-second heartbeat stays well inside that). SIGTERM stops it like Ctrl+C.
   - Before it binds, `ravel web` refuses any address other than `127.0.0.1`, `localhost` or `::1` until an admin account exists. In a terminal it offers to create one; without one it exits with the `ravel user create-admin` command to run. On those local addresses with no accounts it needs no sign-in.

## Job Lifecycle
1. `ravel run` enqueues a job in SQLite.
2. The daemon periodically:
   - Selects the next queued job.
   - Checks GPU availability.
   - Atomically claims the job (marks it as running).
   - Executes the command through the job wrapper (`python -m ravel.runner`), in its own process group, writing stdout and stderr live to `~/.ravel/logs/<job_id>.log`. When the command ends, the wrapper writes its exit code to `~/.ravel/logs/<job_id>.exit`.
   - Stores the last 64 KiB of the output in the database when the process exits (the full output stays in the log file).
3. The job finishes with `done` or `failed` and includes stdout/stderr.
4. If `timeout` is set, `proc.wait(timeout=N)` raises `subprocess.TimeoutExpired`; the job's whole process group (including processes the command started) is killed and the job is marked `failed` with a timeout message in `stderr`.
5. If `retry_count < max_retries` after a failure (or timeout), the daemon automatically queues a new job with `retry_count + 1`.
6. Failed or stopped jobs can also be re-queued manually with `ravel retry <job_id>`; the new job records the original ID in `retried_from`.
7. `ravel stop <job_id>` marks the job `stopped` first, then sends SIGTERM to the wrapper, which passes it on to the command. If the job is still running after 10 seconds, its whole process group gets SIGKILL. Before signalling, `stop` checks the process's start time against the one recorded for the job, so it never signals an unrelated process that reused the PID. A job's final status is only written while it is still `running`, so whichever of `ravel stop` and the daemon writes first wins: a stopped job stays `stopped` and is never auto-retried. The daemon still records the process's exit code and output. If the job hasn't started its process yet, the daemon won't start it.

## Data Model (SQLite)
Table: `jobs`

Key fields:
1. `id` (string): Job ID.
2. `command` (json): Command array, stored as JSON.
3. `gpus` (int): Number of GPUs requested.
4. `priority` (int): Higher runs first.
5. `memory_tag` (string): Used with `RAVEL_MEMORY_LIMITS`.
6. `status` (string): `queued`, `running`, `done`, `failed`, `blocked`, `stopped`, `canceled`. A queued job becomes `blocked` when a dependency fails, is blocked or was stopped, when a dependency was canceled more than 10 seconds ago (so the cancel can no longer be undone), or when a dependency is cleared before it finished successfully.
7. `created_at`, `started_at`, `finished_at` (timestamps).
8. `gpus_assigned` (json): List of GPU indices assigned.
9. `returncode`, `stdout` (the last 64 KiB of output; see Live Log Files), `stderr` (ravel's own message, such as a timeout).
10. `retried_from` (string): ID of the preceding job if created by `ravel retry` or auto-retry.
11. `timeout` (int, nullable): Seconds before the daemon kills the process; `NULL` means no limit.
12. `max_retries` (int, default 0): How many times the daemon will auto-requeue on failure.
13. `retry_count` (int, default 0): How many auto-retries have been attempted so far.
14. `pid`, `pid_created` (nullable): The job wrapper's PID and its process start time, set while the job runs. The start time is used to tell whether the PID still belongs to the job.
15. `owner` (string): Who started the job. A job from the web UI belongs to the signed-in account. A job from the CLI belongs to the ravel account with the same name as the OS user (ignoring case), or to `cli` if there is none; `cli` can't be used as a username. `ravel retry` and the web rerun give the new job to whoever ran it; an automatic retry keeps the failed job's owner. Jobs created before schema 8 are labelled `earlier jobs`.
16. `recipe`, `recipe_values` (json) (nullable): The recipe a job was started from and its checked values, so it can be rerun from a pre-filled form. Retries, automatic or by `ravel retry`, keep them.
17. `canceled_at` (nullable): When the job was canceled; the cancel can be undone for 10 seconds after.
18. `removed_at`, `removed_by` (nullable): When and by whom a finished job was removed. Removed jobs are left out of `list_jobs`, `list_recent_jobs`, `count_jobs_by_status` and so every list (`ravel logs`, the dashboard, the web UI), but `get_job` still finds them. After 30 days they're deleted for good, with their logs and history, by `purge_removed_jobs` (the daemon runs it hourly; the web UI before listing removed jobs or restoring one).

Table: `job_events` (each job's activity history; `ravel/history.py`)
1. `job_id`, `action`, `actor`, `at` (timestamp), `detail` (json, nullable). Read in `id` order, oldest first.
2. Actions: `submitted`, `stopped`, `canceled`, `cancel_undone`, `rerun`, `removed` and `restored` by an actor (the account's username, or `cli`); `timed_out`, `retried`, `requeued`, `adopted` and `recovered` by `ravel`, which is reserved as a username like `cli`.
3. `add_job` writes the `submitted` event in the same transaction as the job: by the owner, or by `ravel` for an automatic retry (detail `retry_of`, `attempt`, `of`). `ravel retry` records `rerun` on the old job (detail `new_job`) and the new job's `submitted` says `rerun_of`. Stop, cancel, undo, remove and restore (`ravel/actions.py`) record their own action, and a web rerun records `rerun` once its form is sent. The daemon records `timed_out` (detail `limit`) and `recovered` (detail `lost` when there was no exit code) only if it set the job's outcome, so a job stopped first isn't also shown as timed out.
4. `history.describe(event)` turns an event into a line like "Stopped by maya at 14:02" (with the date when it isn't today); `cli` reads "from the command line", and `earlier jobs` leaves the actor out. `history.job_history(job_id)` gives every event with its `text`; `GET /api/jobs/<id>/history` returns them as `{"job_id", "history": [...]}` to anyone signed in, and `ravel history <id>` prints them.
5. Databases from before schema 10 get one `submitted` event per job, from its owner and `created_at`. `ravel clear` deletes the cleared jobs' events.

Table: `job_deps`
1. `job_id` (string): The dependent job.
2. `depends_on` (string): A prerequisite job ID.

Table: `users`
1. `username` (string, unique ignoring case): letters, digits, `.`, `_` and `-`, up to 32 characters.
2. `role`: `admin`, `power_user` or `member`.
3. `password_hash`: scrypt (`scrypt$N$r$p$salt$hash`, from Python's `hashlib`); `NULL` until the person chooses a password, and again right after `ravel user reset-password`.
4. `created_at`, `invited_by` (the OS user who ran the invite), `password_set_at`.

Table: `user_links` (one-time invite and password-reset links)
1. `token_hash`: SHA-256 of the link's secret; the secret itself is never stored.
2. `user_id`, `purpose` (`invite` or `reset`), `created_at`, `expires_at` (7 days later), `used_at`.
3. Issuing a new link for a person marks their older unused links used. Accepting a link runs in one `BEGIN IMMEDIATE` transaction, so it can't be used twice.

Table: `sessions` (web UI sign-ins)
1. `token_hash`: SHA-256 of the session cookie's secret; the secret itself is never stored.
2. `user_id`, `csrf_token`, `created_at`, `expires_at` (14 days later). Expired sessions are deleted when the next one is created; signing out, a password reset or an account losing its password ends them straight away.

Table: `login_failures`
1. `username` (unique ignoring case; also kept for usernames that don't exist, so the pause gives nothing away), `failures`, `paused_until`. Five failures in a row pause that username for a minute; a successful sign-in deletes the row.

The code is in `ravel/accounts.py`; the link page is `/account/<token>` in `ravel_web/app.py`; sign-in, sign-out and the checks every request goes through are in `ravel_web/auth.py`.

Permissions (`ravel/permissions.py`):
1. Anyone signed in can start a job from a recipe; power users and admins can also start a typed command.
2. A job's owner can stop, cancel, undo a cancel, rerun or remove it. Admins can do that to any job, and only admins can restore a removed job, except that an owner who removed it themselves can undo that for 10 seconds. Jobs owned by `cli` or `earlier jobs` have no account behind them, so only admins can act on them.
3. `start_problem` and `job_action_problem` return `None` or the refusal in plain words ("Only maya or an admin can stop this job."); `check_start` and `check_job_action` raise `PermissionDenied` with it. They fail closed on a missing actor or an unknown role.
4. The web endpoints check on the server before doing anything, and answer `403` with `{"error": <reason>}`: `POST /api/jobs` (a body with `command` counts as a typed command, anything else as a recipe) and `POST /api/jobs/<id>/<action>` for `stop`, `cancel`, `undo-cancel`, `rerun`, `remove` and `restore`. Then they do the work (see Submitting jobs and Job actions).
5. On a single-user install (localhost, no accounts) the web UI acts for the OS user with admin rights. The command line is never checked: a shell on the machine can already stop or kill anything.

Web UI sign-in:
1. Required when any account exists, or when `ravel web` listens on an address other than `127.0.0.1`, `localhost` or `::1` (it then fails closed even with no accounts). Pages redirect to `/login?next=<path>`; `/api/*` requests get `401` with `{"error": ..., "sign_in": "/login"}`. `next` only accepts paths on this site.
2. Cookie `ravel_session`: `HttpOnly`, `SameSite=Lax`, `Secure` when served over HTTPS, 14-day `Max-Age`. A fresh session is made on every sign-in.
3. Every request that changes something (anything but `GET`, `HEAD`, `OPTIONS`) needs the CSRF token, as the `csrf_token` form field or the `X-CSRF-Token` header (pages put it in `<meta name="csrf-token">`). Before sign-in the token is a double-submit cookie, `ravel_csrf`. Requests whose `Origin` doesn't match the host, or whose `Sec-Fetch-Site` is `cross-site`, are refused. The one-time account link page is exempt; its unguessable token does the same job.
4. Wrong password and unknown username get the same message, and an unknown username still runs a scrypt check so the response takes as long.

## Recipes
`ravel/recipes.py` reads `~/.ravel/recipes/*.yaml` (and `*.yml`) into `Recipe` objects; the format is in the usage guide.
1. `load_recipes()` lists the folder on every call, so new, changed and deleted files show up without a restart. Each file's parse result (recipe or error) is cached by path, mtime and size, so unchanged files aren't parsed again.
2. YAML is read with a `SafeLoader` subclass that also refuses a key given twice. Files over 64 KiB or not UTF-8 are refused.
3. The command is split into arguments once, when the file is read (`shlex.split`, or a YAML list taken as-is). Placeholders are plain `{field}` names inside one argument; attribute access, indexing, conversions and format specs are refused, as is a placeholder in the first argument. Every placeholder must name a field and every field must be used.
4. A file with a mistake becomes a `RecipeProblem` (file name and plain message) and is skipped; the others still load. Problems go to `ravel recipes check` and, in `GET /api/recipes`, to admins only, along with the folder path.
5. `fill_recipe(recipe, values)` is the only way form values reach a command. It returns a `FilledRecipe` (`command`, checked `values`, `cwd`, `gpus`, `timeout`) or raises `RecipeValuesError`, whose `errors` lists every problem at once as `{"field", "message"}`. Each argument is rebuilt from the template's own parse, pasting values in (never `str.format`), so a value can't add, split or remove arguments, and braces in a value stay literal. The daemon and `ravel.runner` start jobs from the argument list with no shell.
6. Value checks: blank or missing takes the default, otherwise the field is needed; numbers are parsed with a strict pattern (no `nan`, `inf`, hex, `_` or commas) then checked against `whole`, `min` and `max`; choices match by text, so `"64"` and `64` both work; text refuses control and line-separator characters and a leading `-`; folders are expanded (`~`), must be absolute, and are compared after `os.path.realpath` on both the value and each `within` folder, so `..` and symlinks can't lead outside. The resolved path is what the job receives. A folder default goes through the same check every time, since a symlink may have changed since the file was read.
7. `ravel recipes try <id> name=value ...` prints the filled command without queueing it.
8. `ravel recipes init` (`ravel/starter.py`) copies the starter recipes in `examples/recipes/` to the recipes folder and `examples/feature_pipeline.py` to `~/.ravel/examples/`. It replaces the `command: python3 ` start with ravel's own Python and the `working_dir` line with that folder, so they run anywhere. An existing file (or a `.yml` with the same id) is kept. The wheel carries the originals in `ravel/_starter/` (`force-include` in `pyproject.toml`); a clone uses `examples/`.

## Submitting jobs
`ravel/jobspec.py` holds the checks every way of starting a job shares: `ravel run`, `ravel submit`, `ravel validate` (SET lines and `name=value` metadata) and the web API. A bad value is refused everywhere with the same words; `ravel submit` checks the whole file first and queues nothing if any line is wrong.
1. `check_gpus`, `check_priority`, `check_timeout` (seconds, or text like `30m` and `1h 30m`), `check_retries`, `check_memory_tag` and `check_working_dir` each return the cleaned value or raise `ValueError` with the reason. `check_job_options(**values)` checks several and raises `JobSpecError`, whose `errors` are `{"field", "message"}` pairs.
2. `parse_command(text, cwd)` splits a typed command like `ravel run` does: no shell, and a `.py` path made absolute from `cwd`.
3. `POST /api/jobs` takes either `{"recipe": <id>, "fields": {...}}` (filled by `recipes.fill_recipe`) or, for power users and admins, `{"command": "...", "working_dir": "~/project"}`. Both also take the "More options": `gpus`, `time_limit`, `retries` and `priority`. Left out, GPUs and time limit come from the recipe (a command gets 1 GPU), the time limit is 24 hours if the recipe sets none (`jobspec.DEFAULT_TIME_LIMIT`; an empty `time_limit` means no limit), retries 0 and priority 0. Members can set priority up to 5 (`permissions.priority_problem`; refused as a `priority` field error). A command's working folder defaults to the home folder. Other keys are refused. It answers `201` with `{"job", "summary", "message"}`, or `400` with `{"error": <summary>, "errors": [{"field", "message"}, ...]}` listing every problem; nothing is queued then. The job belongs to the signed-in actor, and the daemon is started if it isn't running.
4. `POST /api/jobs/check` takes the same body and runs the same checks, in the same order, but queues nothing: `{"ok", "errors", "summary"}` (or the same `403` as starting it would get). `summary` is `jobspec.summarize`'s one sentence, like "Runs Feature pipeline on 1 GPU and stops it after 24 hours if it's still running.", with retries and priority added when they're set.
5. The new-job page, `/new` (`templates/new_job.html`), is built on these: a recipe picker with each recipe's description, its fields (labels, help, the range or folder they accept), and "More options", whose summary line shows the current GPUs, time limit and retries while closed. Power users and admins also get a Command tab (ARIA tabs; arrow keys switch). It checks as you type (300 ms after the last key) and shows each error under its field once that field has been touched, or all of them after Run, which also moves focus to the first. `/new?rerun=<id>` fills it in from the rerun action. Values from recipe files and jobs are only ever set as text, never as HTML.

## Job actions
`ravel/actions.py` holds what can be done to an existing job; `POST /api/jobs/<id>/<action>` and `ravel stop` both use it. Each change is one conditional `UPDATE`, so if the job moved on meanwhile (the daemon started it, someone else stopped it) the action is refused with the reason instead of overwriting what happened. The web answers `200` with `{"job", "message"}`, or `{"error"}` with `403` (not allowed), `404` (no such job) or `409` (the job isn't in a state for it; the message says what to do instead, like "Cancel it instead").
1. `stop` (running jobs): marks the job stopped first, then ends its process, as `ravel stop` always has (see #16). `ravel stop` waits for the process to end, forcing it after 10 seconds; the web asks it to end and leaves forcing it to a background thread, so the request doesn't wait. If the process can't be ended, the job stays stopped and the answer (`500` on the web, exit code 1 on the command line) gives the `kill -9` to run.
2. `cancel` (queued or blocked jobs): the job becomes `canceled` and the daemon never starts it. The answer includes `undo_until`; `undo-cancel` before then puts it back in the queue, and after it says to rerun instead. Every serialized job has `undo_until` too (`null` when there's nothing to undo). The undo itself is accepted for another 0.9 seconds (`UNDO_SLACK_SECONDS`), so a click just before the Undo button goes still works.
3. `remove` (finished jobs: `done`, `failed`, `stopped`, `canceled`): hides the job from every list. `restore` shows it again: admins within 30 days, and an owner who removed the job themselves for 10 seconds (`UNDO_REMOVE_SECONDS`), which is what Undo in the toast does. `GET /api/jobs?show=removed` (or `?removed=1`) lists removed jobs, for admins only, who also get `counts.removed`. A removed job can't be stopped, canceled or undone until it's restored.
4. `rerun` changes nothing. It answers `{"kind": "recipe" | "command", "form", "errors", "message"}`: the form for `POST /api/jobs`, filled in from the job (the recipe and its values, or the command, GPUs, time limit and folder) plus `"rerun_of": <id>`. The form is checked against today's recipe and folders, and `errors` lists anything that would be refused now, so the page can mark it. `start_problem` is added when the actor couldn't send that form (a member's typed command). The web form has no priority, memory tag, retries or dependencies, so a rerun from it starts without them; `ravel retry` keeps them all.
5. `POST /api/jobs` with `rerun_of` needs permission to rerun that job (`403` otherwise, `400` if there's no such job). The new job's `submitted` event says `rerun_of`, and the old job gets a `rerun` event naming the new one.

## Job page API
1. `GET /api/jobs/<id>` (anyone signed in) answers `{"job", "status", "history", "actions", "why_not", "log", "last_lines"}`. `why_not` gives the reason for each action this actor can't take now, `log.download` is the whole log as a file, and `last_lines` is the last 20 lines of a failed job (whose `status` also has a `next_step`). The job page, `/jobs/<id>`, shows all of it. The rest:
   - `job`: the list fields plus `started_at`, `returncode`, `gpus_assigned`, `memory_tag`, `retries`, `retry_count`, `retried_from` and `depends_on` (`[{"id", "status"}]`).
   - `status`: `ravel/explain.py`'s `{"state", "label", "reason", "tone"}`. The reason says why, in plain words, and what to do when there's something to do: where a waiting job is in line and how many GPUs it needs, which dependency it waits for or is blocked by, when a running job's time limit stops it, why a job failed (time limit, exit code 127 for a command that couldn't start, 126, a signal, any other exit code, or ravel's own error), and who stopped, canceled or removed it. `tone` is `waiting`, `active`, `good`, `bad` or `neutral`.
   - `history`: as `GET /api/jobs/<id>/history`.
   - `actions`: what this actor can do now: `actions.available(job)` (what the job's state allows) filtered by permissions. The page shows these as buttons.
   - `log`: `{"stream": "/api/jobs/<id>/log", "bytes": <log size>}`.
2. `GET /api/jobs` is the job list (`ravel/joblist.py`): `{"jobs", "total", "counts", "scheduler", "first_visit"}`. `first_visit` is true when there has never been a job (of the actor's, for `mine`), counting removed ones, and the page then says "Start your first job". With no recipes, `templates/_no_recipes.html` shows admins the folder and `recipes.SAMPLE_RECIPE`, and everyone else "Ask your admin to add a recipe". `who` is `mine` or `everyone` (the default), `show` is `waiting`, `running`, `finished`, `failed` (with jobs that can't run because a dependency didn't finish) or `stopped` (with canceled jobs), `q` searches the recipe name, command and job ID for every word, and `limit` is up to 500 (default 50). Running jobs come first, then waiting ones in the order they'll start, then the rest, latest first. It runs the same few queries however many jobs there are. Each job has `running_for` (like "2h 14m", or `null`) and `action`, the one button its row offers this actor (`stop`, `cancel`, `remove`, `restore` or `null`; it's `null` while a cancel can be undone, so a double click can't cancel and then remove).
   - Both pages act through `templates/_job_actions.html` (`JobActions.run(job, action)`): it asks before a stop, naming the job and how long it has run, and shows a toast afterwards, with Undo for a cancel or a removal.
3. `GET /api/jobs/<id>/log` streams the log as server-sent events (`ravel_web/logstream.py`):
   - A new stream starts at the first whole line of the log's last 64 KiB (with a `skipped` event giving the bytes left out), then sends `log` events, `{"text"}`, with whole lines while the job runs (a carriage return counts as a line end, for progress bars). Each `log` event's `id` is the byte offset after its text. The stream reads at most 64 KiB at a time and never the whole file.
   - When the job finishes, an `end` event, `{"status", "explain"}`, follows the last output; the page should close the stream then. A waiting job's stream waits for it to start.
   - Resuming: EventSource reconnects by itself with `Last-Event-ID` (`retry: 2000` sets the delay), and `?from=<offset>` does the same by hand. A finished job whose log was all sent answers `204`, which stops the reconnecting.
   - Through a reverse proxy: `X-Accel-Buffering: no` and `Cache-Control: no-cache`, and a `: still here` comment after 15 seconds without output.
   - Each stream closes after 5 minutes and the browser reconnects from where it was, so a long job doesn't hold one of the server's threads for good. Each open stream still holds a thread while it's open, so the production server (B4, #34) needs enough threads for the job pages actors keep open.

## Errors in the web UI
No exception text or traceback goes into a page or an API answer. `ravel_web/errors.py` handles whatever the endpoints don't:
1. Problems with a known cause (`known_cause`: a busy, full, unreadable or damaged database, a full disk, files ravel can't open) are `503` in plain words with a next step.
2. Anything else is `500` with a six-character code. `record(exc)` writes the time, request, actor and traceback under that code to `web.log` in ravel's folder (readable only by ravel's user where the system supports it; it moves to `web.log.1` at 2 MB), and a line to the terminal. The same problem keeps its code for 10 minutes and is logged once. Queries and account-link secrets are left out of the request line.
3. API answers are `{"error": <words>, "code": <code, if any>}`; pages use `templates/error.html`, which must not need the database. 404, 405 and other refusals go the same way.
4. A log stream that fails sends a `problem` event, `{"error"}`, and ends; the page shows it and tries again.
5. Once a job is queued, `POST /api/jobs` answers `201` even if the scheduler can't be started, with the reason in `warning`, so nobody starts it twice.

Outside the web server: a job the daemon can't run gets a plain reason (`daemon._why_not_run`) and its traceback goes to `daemon.log` under the job's ID. `runner.why_not_started` words what the job's log says when its program can't start. Recipe problems never quote the YAML library. A program's own output, tracebacks included, is shown as it is: that's the job's log.

## Help pages
The help at `/docs` is part of the web app, so it works offline and matches the installed version.

1. `ravel_web/docs.py` lists the pages in order (`PAGES`); the sidebar and the Previous and Next links follow that order. Each page's text is `templates/docs/<slug>.html`; `templates/docs/_layout.html` puts the sidebar, "On this page" (from the page's `<h2 id>`s) and the links around it. To add a page, add both.
2. Numbers in the text (password length, undo time, limits) come from the code through `_facts()`.
3. Anyone who can reach ravel can read it without signing in, so nothing about the machine, its people or its jobs may go in it.
4. The pictures are in `static/docs/`. When a page they show changes, take them again, with made-up names and no real paths. `tests/test_docs_pages.py` checks links, pictures and page order, not whether a picture is up to date.
5. Every page includes `templates/_header.html`, the bar with the menu and Sign out.

`tests/test_every_endpoint.py` lists every address the web app answers and who may use it. A new endpoint fails it until it's added there.

## Live Log Files
While a job is running, its stdout and stderr are written in real time to `~/.ravel/logs/<job_id>.log` (both streams are merged into one file). This powers `ravel tail --follow`.

The log file is the full record of a job's output. When the job finishes, the daemon reads only the last 64 KiB of it (`OUTPUT_TAIL_BYTES` in `ravel/store.py`) into the `stdout` column, so a chatty multi-GB training run doesn't use that much daemon memory or database space. If output was cut, the stored text starts with a note like `[... 52428800 earlier bytes not stored; full log: <path>]`. `ravel tail` and `ravel run` stream the log file and only fall back to the stored tail if the file was deleted.

Queries that list many jobs (`list_jobs`, `list_recent_jobs`, `list_ready_jobs`, used by the dashboard, `ravel logs` and the web UI) leave out the `stdout` column; `get_job` returns it.

`ravel clear` deletes the log and exit files of the jobs it removes. Databases from versions before schema 5 are trimmed to the same 64 KiB per job when first opened; the freed space is reused by SQLite, and running `sqlite3 ~/.ravel/ravel.db VACUUM` (with the daemon stopped) shrinks the file itself.

## GPU Scheduling
`ravel/utils.py` contains `get_free_gpus()`, which asks `nvidia-smi` for each GPU's utilization and memory use. A GPU counts as free when it isn't held by a running ravel job, its utilization is below `RAVEL_GPU_MAX_UTIL` percent (default 20) and its memory use is below `RAVEL_GPU_MAX_MEMORY` percent of total (default 20). A job only starts when all the GPUs it asked for are free; otherwise it stays queued. Jobs with `gpus=0` never take a GPU.

If `nvidia-smi` isn't installed (for example on macOS or a CPU-only server), or `RAVEL_NO_GPU=1` is set, ravel hands out mock GPU indices so jobs still run. If `nvidia-smi` is installed but fails or times out, no GPUs are handed out until it works again, and a warning is printed in the daemon log.

When a job starts, the daemon restricts it to its assigned GPUs by setting `CUDA_VISIBLE_DEVICES` (read by CUDA, PyTorch, TensorFlow and JAX) and `NVIDIA_VISIBLE_DEVICES` (read by the NVIDIA container runtime) to the assigned indices. It also sets `CUDA_DEVICE_ORDER=PCI_BUS_ID` so CUDA numbers GPUs the same way `nvidia-smi` does. Inside the job, the assigned GPUs appear renumbered from 0 (for example, a job assigned GPU 2 sees it as `cuda:0`). A job with `gpus=0` gets an empty `CUDA_VISIBLE_DEVICES` and sees no GPUs.

Per-person limits (`ravel/gpu_limits.py`): `users.gpu_limit` (schema 12, `NULL` for none) is the most GPUs an account's running jobs may hold. `run_once` skips a job when its owner's running GPUs plus its own would go over, and carries on down the line; skipped jobs don't use up the few it tries each round, so one person's long queue can't block the rest. Owners without an account (`cli`, `earlier jobs`) have no limit, and jobs with `gpus=0` are never held. `queue_order.queue()` gives each waiting job its place in line, not counting jobs held ahead of it, and the reason it's held, for `explain.py` and `joblist.py`. A job that needs more than its owner's whole limit is refused when it's submitted, on the web and the command line. Admins read and set limits with `GET /api/people` and `POST /api/people/<username>/gpu-limit` (`{"limit": 2}` or `null`), the `/people` page, or `ravel user gpu-limit`.

Order (`ravel/queue_order.py`): `Line` hands out the ready jobs by priority, then the owner with the fewest running jobs (counting ones just started in the same round), then the owner whose last job started longest ago, then oldest first. The third rule makes people take turns when ravel runs one job at a time (the default), where nobody has a job running when the next is picked. `try_claim_job` records each start in the `turns` table (schema 13: `owner`, and `turn`, a number that only goes up), in the same transaction; `ravel clear` doesn't touch it. `run_once` goes through it, and `queue()` runs the same thing as a forecast for the web UI and `ravel queue`, assuming the jobs ahead start and none finish. Owners are compared ignoring case; all `cli` jobs count as one person's. The daemon reads the whole ready queue each round, since the next person's job may be behind a long run of someone else's.

## Daemon Behavior
The daemon is started with `start_new_session=True` so it is detached from the terminal. It persists until stopped with `ravel daemon stop`.

Jobs run in their own sessions, so they keep running when the daemon stops or crashes. `ravel daemon stop` stops only the daemon, not its jobs.

### Recovery on startup
When the daemon starts, it checks every job still marked `running` (left over from a daemon that stopped or crashed) before scheduling anything:

1. No PID recorded (the daemon died between claiming the job and starting it): the job goes back to `queued`.
2. Its process is still alive (PID and start time match): the daemon adopts it. It watches the process until it ends, enforces the job's `timeout` measured from `started_at`, and then records the outcome from the exit file. The job keeps its GPUs reserved the whole time.
3. Its process has ended: the daemon finishes the job from the exit file (`done` or `failed`, with the usual retry policy). If there is no exit file (for example, the wrapper itself was killed), the job is marked `failed` with a "lost" message and its retry policy applies.

Jobs started by a ravel version before the wrapper existed have no exit file, so if they end while no daemon is watching they're recorded as lost.

## Testing
1. Tests use a temporary SQLite database via `RAVEL_DB_PATH`.
2. `RAVEL_TEST_MODE=1` enables safe cleanup methods like `clear_jobs_for_tests()`.

## Contributing
1. Prefer small, focused changes.
2. Keep CLI output stable and human-friendly.
3. Update `README.md` and `docs/` whenever you add new features or flags.
4. Add tests for new behavior when feasible.

## Design Principles
1. Simple CLI-first UX.
2. Cross-terminal visibility with minimal dependencies.
3. Safe defaults and clear logging.
