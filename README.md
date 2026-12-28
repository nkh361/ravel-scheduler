# ravel
Fast, local GPU scheduler with a shared, cross-terminal job queue and daemon.

## Install
1. Create and activate a virtual environment (recommended):
   - `python3 -m venv .venv`
   - `source .venv/bin/activate`
   - On Windows (PowerShell): `python -m venv .venv`, then `.venv\Scripts\Activate.ps1`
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

## Web UI Tutorial
The web UI has its own help pages: open **Help** at the top of any page, or `/docs`. They cover starting a first job (with pictures), why a job waits, setting ravel up for a team, recipes, GPU limits and fixing problems.

1. Start the daemon (if it is not running):
   - `ravel daemon start`
2. Launch the web UI:
   - `ravel web --host 127.0.0.1 --port 8000`
   - With no jobs yet, the front page says how to start your first one. With no recipes yet, it shows admins how to add some (`ravel recipes init` adds two working ones).
   - It prints its address and the folder its jobs, accounts and recipes are in. Ctrl+C stops it.
3. Open your browser:
   - `http://127.0.0.1:8000`
4. Start a job: click **New job**, pick a recipe, fill in its fields and press **Run**. Mistakes are pointed out as you type, and a sentence above Run sums up what will happen. **More options** holds GPUs, the time limit (24 hours unless the recipe says otherwise), retries and priority. Power users and admins also get a **Command** tab for typing a command.
5. Watch it: **Watch this job** opens the job's own page, and so does its name in the job list. The page says what the job is doing and why, and follows its log live. Scroll up to pause the log; **Jump to latest** catches up. From there you can stop or cancel it, run it again, copy a link to it or download its whole log. If it failed, the page shows the last lines it printed and what to do next.
6. Find jobs: the front page lists your jobs, with **Everyone** next to it for the whole team's (without accounts, there's one list with every job). Filter by Waiting, Running, Finished, Failed or Stopped, or search by recipe name, command or job ID. The page's address keeps your choices, so you can bookmark or share a view. Each job you can manage has a button to stop, cancel or remove it.

`ravel web` runs on waitress, a production web server, so it's fine to leave running for a team. It handles 16 requests at once; each open job page following a live log uses one, so raise it with `--threads 32` if many are open at once. If the port is taken, it says so; pick another with `--port`.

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

Members and power users can only stop, cancel, rerun or remove their own jobs; admins can manage anyone's. Stopping a running job asks first; canceling one that hasn't started happens straight away, with an **Undo** button for 10 seconds. Rerunning opens the job's form filled in, so you can change something before it runs. Removing a finished job hides it from the lists, with an **Undo** button for 10 seconds; after that, an admin can restore it for 30 days: the **Removed** filter on the front page, which only admins see, lists removed jobs with a **Restore** button. The web UI checks this on the server and says who can do it when it refuses. The command line isn't limited this way, since anyone with a shell on the machine can already stop anything it runs.

Every job shows who started it: `ravel logs`, `ravel queue`, the dashboard and the web UI all list its owner. Jobs you start from the command line belong to the ravel account with the same name as your login on this machine (`cli` if there isn't one), so it helps to invite teammates under their usual login names. Jobs from before owners were recorded show as `earlier jobs`.

Every job also keeps a history of who did what to it, such as "Stopped by maya at 14:02". `ravel history <job_id>` prints it. Things ravel does by itself (a time limit running out, an automatic retry, picking jobs back up after a restart) show as `ravel`.

Signing in:
- Once any account exists, or whenever the web UI listens beyond `127.0.0.1`, every page asks you to sign in first and then brings you back to where you were going. You stay signed in for 14 days, or until you click **Sign out**.
- After 5 wrong passwords in a row for a username, sign-in for that username pauses for a minute.
- A password reset signs that account out everywhere.
- If accounts exist but no one has chosen a password yet, the sign-in page says so; run `ravel user create-admin <username>` on the machine to get in.

## Recipes
A recipe turns a command into a simple form, so teammates can start a job by filling in a few fields instead of typing a command. Admins write them as YAML files in `~/.ravel/recipes/`; the file name (lowercase, like `features.yaml`) becomes the recipe's id.

To start from working examples, run `ravel recipes init`: it adds two recipes and the script they run, and never changes files you already have. The [admin guide to recipes](docs/recipes.md) goes through one of them line by line and shows how to make your own.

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

## When something goes wrong
Error messages say what happened and what to do next. If ravel hits a problem it doesn't recognise, the page shows a short code like `K7Q2MX` instead of technical details. Whoever runs ravel can look for that code in `~/.ravel/web.log`, which has the time, the request and the full error. If ravel couldn't start a job at all, look for the job's ID in `~/.ravel/daemon.log`.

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
   - `ravel run --timeout 1h "python3 path/to/script.py"` (stop it after 1 hour; seconds, or like `90s`, `30m`, `2h`)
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
9. Retry a failed, stopped or canceled job (re-queues with same command and settings):
   - `ravel retry <job_id>`
   - `ravel retry --no-wait <job_id>` (enqueue and exit without waiting)
   - `ravel history <job_id>` (who submitted, stopped or reran a job, and when)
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
   - Save these files as UTF-8.
12. Validate a Ravelfile/jobs file:
   - `ravel validate Ravelfile`

## Windows
- Type paths as usual, with backslashes or forward slashes: `ravel run "python C:\work\train.py --out C:\data\new"`.
- Put quotes around a path with spaces: `ravel run 'python "C:\my work\train.py"'`. A backslash is always part of the path, never an escape, so to use one kind of quote inside an argument, wrap it in the other kind.
- Folders need a drive or a network share, like `C:\data` or `\\server\share`. `\data` or `/data` is refused, because it depends on the current drive.
- In a recipe, write paths without quotes or in single quotes. In double quotes, YAML treats a backslash as an escape.
- A job that ravel stops shows exit code 15, where Linux and macOS show -15.
- Python jobs write their output as UTF-8, unless you set `PYTHONIOENCODING` yourself.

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
