# Admin guide: recipes

A recipe turns a command into a form. You write it once, as a small text file; your teammates pick it on the **New job** page, fill in a few fields and press **Run**. They never see or type the command, and they can only change what you let them.

This guide goes from two working examples to a recipe of your own.

## 1. Add the starter recipes

On the machine ravel runs on:

```
ravel recipes init
```

This adds:

- `feature-pipeline.yaml`: number and choice fields. The walk-through below is about this one.
- `feature-report.yaml`: a text and a folder field. It saves its results in `ravel-results` in the home folder of whoever runs ravel.
- `feature_pipeline.py`, the script both of them run. It needs no GPU and nothing installed.

The recipes go in `~/.ravel/recipes/` and the script in `~/.ravel/examples/` (or inside `RAVEL_STATE_DIR`, if you set it). Files you already have are never changed, so it's safe to run again. To get an original back, rename or delete your copy and run it again.

Open **New job** in the web UI: both are there, with no restart. Start one to see how it looks to your team.

## 2. The first recipe, line by line

This is `feature-pipeline.yaml`:

<!-- Kept the same as examples/recipes/feature-pipeline.yaml by tests/test_starter_recipes.py -->
```yaml
# A starter recipe: numbers and a choice. docs/recipes.md explains every line.
# `ravel recipes init` copies it for you and fills in command and working_dir
# for your machine. Change anything you like; ravel sees it when you save.
name: Feature pipeline
description: Builds features from synthetic records. CPU only, takes a few seconds.
command: python3 feature_pipeline.py --rows {rows} --dim {dim} --sleep {sleep} --seed {seed}
working_dir: ~/.ravel/examples
gpus: 0
time_limit: 10m
fields:
  rows:
    type: number
    label: Records
    whole: true
    min: 100
    max: 100000
    default: 5000
    help: How many synthetic records to generate.
  dim:
    type: choice
    label: Embedding size
    choices: [32, 64, 128]
    default: 64
  sleep:
    type: number
    label: Pause between steps (seconds)
    min: 0
    max: 5
    default: 0.2
    help: Makes the job run longer, so you can watch it.
  seed:
    type: number
    label: Seed
    whole: true
    default: 7
    help: Same seed, same results.
```

### The recipe itself

| Setting | What it does |
| --- | --- |
| The file's name | `feature-pipeline` becomes the recipe's id, which commands like `ravel recipes try` use. Lowercase letters, digits, dashes and underscores only. |
| `name` | What your team sees in the list, and what jobs started from it are called. Needed. |
| `description` | One line under the name. Say what it's for and how long it takes. |
| `command` | What runs. Each `{name}` is replaced by the field of that name. Needed. In your copy, `init` has put the full path of ravel's own Python here instead of `python3`; for your own scripts, use the Python that has your packages. |
| `working_dir` | The folder the command runs in, which is why the command can say just `feature_pipeline.py`. It must be a full path or start with `~`. Your copy has the folder `init` used. Left out, it's the home folder of whoever runs ravel. |
| `gpus` | How many GPUs a job gets. This one needs none, so it's `0`. Left out, it's 1. |
| `time_limit` | ravel stops the job after this long: `90s`, `30m`, `2h` or `1h 30m`. Set it a bit above the longest normal run, so a stuck job doesn't hold a GPU forever. |

`gpus` and `time_limit` are what the form starts with; people can change them under **More options**.

### The fields

Everything under `fields` becomes one box on the form, in the same order. Every field must be used in the command, and every `{name}` in the command needs a field.

**`rows`: a number with limits**

- `type: number` accepts only numbers.
- `label: Records` is the name on the form. Without it, people would see `rows`.
- `whole: true` refuses decimals like `10.5`.
- `min` and `max` refuse anything outside the range. Pick limits your machine can handle: this is how you stop a typo from starting a week-long job.
- `default: 5000` is filled in to start with. A good default means people can just press **Run**.
- `help` is a line of explanation above the box.

**`dim`: pick from a list**

- `type: choice` shows a menu, so there's nothing to mistype.
- `choices: [32, 64, 128]` is the list. Use it whenever only certain values make sense.
- `default: 64` must be one of the choices.

**`sleep`: a number with decimals**

- There's no `whole: true`, so `0.2` is fine.
- The `label` says the unit, seconds, so nobody has to guess.

**`seed`: a number without limits**

- With no `min` or `max`, any whole number works.

## 3. The other two kinds of field

`feature-report.yaml` has them:

- `title` is `type: text`. It has no `default`, so the form marks it **(needed)** and won't run without it. `max_length` is the most characters it accepts. Text can't start with a dash, so it can't pose as an option like `--delete`.
- `folder` is `type: folder`. `within` lists the folders it must be inside, so nobody can point a job at someone else's files. It's needed for every folder field.

Whatever people type goes to your program as a single argument. It never goes through a shell, so `; rm -rf ~` in a text box is just text.

## 4. Make your own

1. Copy `feature-pipeline.yaml` to a new name in the same folder, like `train-model.yaml`.
2. Change `name` and `description`, then `command` and `working_dir` to run your own script.
3. Change the fields to match the command: one for each thing people should choose. Fewer is better; anything nobody should change belongs in the command.
4. Save, then check it:
   - `ravel recipes check` says what's wrong with any recipe, with the line where it can.
   - `ravel recipes try train-model rows=200` shows the exact command it would run, without running it.
5. Open **New job** and run it once yourself with small values.

A recipe with a mistake is left out of the list until it's fixed, and the others keep working. Admins see what's wrong on the Jobs page.

Don't want a starter recipe any more? Delete its file. Jobs already started from it stay.

On Windows, write paths in a recipe without quotes or in single quotes; in double quotes, YAML treats a backslash as an escape.

The [usage guide](usage.md#recipes) lists every setting.
