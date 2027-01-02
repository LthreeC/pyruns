# pyruns

<img src="https://raw.githubusercontent.com/LthreeC/pyruns/main/docs/assets/pyruns_logo2.png" alt="Pyruns" width="180" align="right">

English | [简体中文](README.md)

[![PyPI version](https://img.shields.io/pypi/v/pyruns.svg)](https://pypi.org/project/pyruns/)
[![Python versions](https://img.shields.io/pypi/pyversions/pyruns.svg)](https://pypi.org/project/pyruns/)
[![License](https://img.shields.io/pypi/l/pyruns.svg)](https://github.com/LthreeC/pyruns/blob/main/LICENSE)
[![Docs](https://img.shields.io/badge/docs-GitHub%20Pages-2563eb.svg)](https://lthreec.github.io/pyruns/)

**Queue a training command now. Check the parameters later.** Submit your existing command with `pyr exec` to wait for a GPU in the background. Follow logs and rerun tasks by name. For Python configuration tasks, `pyr diff` compares the inputs captured when each run started.

```bash
pyr exec -n baseline -d --gpu-queue 1-20GiB-70%-15s-2h \
  -c "python train.py --lr 0.0003 --seed 42"
```

This waits up to two hours for one GPU with at least 20 GiB free and at least 70% idle capacity for 15 consecutive seconds. Run `pyr -w shell show baseline` to see what is holding it up. [See the queue output and a CPU-only experiment comparison (in Chinese)](https://lthreec.github.io/pyruns/showcase)

## Start in 30 seconds

Try this in an empty directory with Python 3.10 or later. You only need a CPU. The `pyr` and `pyruns` commands are equivalent.

```bash
python -m pip install pyruns
pyr exec -n smoke -c "python -V"
pyr -w shell run smoke
pyr -w shell show smoke@2
pyr -w shell log smoke@1
```

Look for `Run status: completed` and `Exit code:  0` in the `show` output. `exec` creates a task and `run` repeats it. `smoke@2` selects the second run. The log for `smoke@1` still shows the first run's Python version. Pyruns saves commands and logs under `_pyruns_` in the current directory.

| Next step | How |
| --- | --- |
| Create a task with a timestamp | `pyr exec -nt check -c "python -V"` |
| Save a full Bash script and run it in the background | `pyr exec -n train -d --stdin < train.sh` |
| Wait for that task and read its first log | `pyr -w shell wait train`, then `pyr -w shell log train@1` |
| Record results and curves from Python | `pyr help record` and `pyr help track`, or [try the complete example](https://lthreec.github.io/pyruns/cli-guide#agent-quickstart) |
| Submit and verify experiments from an agent or CI | `pyr help agent` · [Receipt and result fields](https://lthreec.github.io/pyruns/cli-guide#automation) |
| Open the Web UI | `pyr ui shell`. Both `ui` and `dev` keep serving until stopped with Ctrl+C. |

**A successful `-d` submission only confirms acceptance.** Check the result with `wait`. A wait timeout or Ctrl+C during `wait` or `log -f` stops observation only. Ctrl+C during foreground `exec` or `run` requests cancellation of the tasks submitted by that command. Use `pyr -w shell stop TASK` to cancel an existing task.

Examples use Linux/Bash. See the [platform notes](https://lthreec.github.io/pyruns/cli-guide#exec-platform-notes) for quoting, paths, and standard input on other shells. Use `pyr --help` to list commands and `pyr COMMAND --help` to see options.

## GPU Queue

Run these commands in a project with a multi-GPU training script. `exec` submits and saves the script. `show` identifies the GPUs and conditions holding up the task.

```bash
pyr exec -n gpu-train -d --gpu-queue 2-20-70-15-2 --stdin < train.sh
pyr -w shell show gpu-train
```

`2-20-70-15-2` requests **2 GPUs**, each with at least **20 GiB** free and **70%** idle at the same time for **15 seconds**. The **2-hour** timeout applies only to queueing. Your launcher in `train.sh` handles multi-GPU training.

- **Check completion** with `pyr -w shell wait gpu-train`. To repeat the experiment once it finishes, use `pyr -w shell run gpu-train --gpu-queue 2-20-70-15-2`.
- **CLI rules** apply to one submission. Without `--gpu-queue`, a rerun uses the task's saved rule, if any. Otherwise it starts immediately.
- **Web project defaults** apply only to tasks submitted from the Web UI that inherit them. In task details, save a custom rule or enter `off` to disable queueing by default for that task.

[Select devices, specify units, and diagnose queue delays](https://lthreec.github.io/pyruns/cli-guide#gpu-queue)

## Git-style CLI

```text
pyr [GLOBAL OPTIONS] COMMAND [COMMAND OPTIONS]
```

Context options must appear before the command:

```text
-C, --directory PATH
-w, --workspace NAME|PATH|SCRIPT.py
--debug
--version
```

Command options appear after the command. The common forms are easier to read separately:

```text
pyr -C path/to/project ls             # discover a project from another directory
pyr -w train ls --json                # select a workspace; --json belongs to ls
pyr ui shell -p 8099                  # -p/--port belongs only to ui/dev
pyr exec -n check -c "python -V"      # complete command string after -c
```

Use `-w` only to disambiguate task commands such as `ls`, `run`, `show`, and `log` when a project has several workspaces; omit it when only one workspace exists. `exec` always targets the shell workspace, while the Web UI takes its target directly: `pyr ui shell`, `pyr ui train`, or `pyr ui train.py`; do not write `pyr -w shell ui`. `ui` / `dev` also expose `-p, --port`, `--browser`, and `--no-browser`, all after the command. `--json` is not global: append it only to a command that advertises machine output, such as `pyr status --json`.

Keep one hierarchy in mind: `project -> workspace -> task -> run`. A project owns `_pyruns_`; a workspace groups related tasks; a task has an exact name; every execution creates a numbered run.

Commands:

| Command | Purpose |
| --- | --- |
| `init` | initialize a shell or Python script workspace |
| `exec` | create and run one tracked terminal command or shell script |
| `add` | add immutable task snapshots from YAML |
| `run` | run exact tasks, or create and run them from YAML |
| `ls` | filter and sort tasks deterministically |
| `status` | summarize one workspace |
| `show` | show task metadata and paths |
| `diff` | compare saved inputs or use `--results` to compare recorded fields |
| `log` | print, follow, or locate logs |
| `wait` | wait for submitted tasks and return their result |
| `stop` | ask the owning runner to stop tasks; normal stops become `cancelled`, while stale tasks may become `failed` |
| `rm` / `restore` | soft-delete and restore tasks |
| `mv` / `pin` | manage task names and pinned state |
| `export` | export CSV or JSON records |
| `config` | inspect and update project settings |
| `metrics` | inspect system resources or start collecting samples with `--record` |
| `doctor` | check dependencies, shell, search tools and optional GPU support |
| `ui` / `dev` | start the Web UI explicitly |
| `help` | show top-level or command help |

Every command has its own scenario-oriented help. For example, `pyr exec --help`
explains `-c`, `--stdin`, script execution, and persisted environment
values. See the [complete CLI guide](https://lthreec.github.io/pyruns/cli-guide) for every option and contract.

## Two workspace types

### Shell Workspace

`exec` creates the shell workspace automatically. Omit the name to generate `task_YYYY-MM-DD_HH-MM-SS`. Choose either `-nt PREFIX` to append a timestamp or `-n NAME` for an exact, unique name.

| What to save | Example | What a rerun reads |
| --- | --- | --- |
| One complete command | `pyr exec -nt train -c "python train.py --lr 0.001"` | The saved command and the current `train.py` |
| A call to an existing script | `pyr exec -nt setup -c 'bash setup.sh "dataset A"'` | The saved invocation and the current `setup.sh` |
| The script text | `pyr exec -nt pipeline -d --stdin < pipeline.sh` | The task's saved script, even if `pipeline.sh` changes |

Choose either `-c` or `--stdin`. Pass a single quoted string to `-c`, including program arguments, pipes, and redirections. Pyruns options can go before or after it. Do not use `pyr exec -- PROGRAM ARGS`. Pyruns saves logs automatically. Redirecting output to `metrics.txt` can overwrite a previous run's file.

Prefer `--stdin` for long commands and multiline scripts. This Bash example assumes both Python programs already exist in your project.

```bash
pyr exec -n pipeline -d --stdin <<'BASH'
set -euo pipefail
DATA_ROOT=${DATA_ROOT:-./data}
python preprocess.py --data "$DATA_ROOT"
python train.py --data "$DATA_ROOT" \
  --epochs 10 --lr 0.001
BASH
pyr -w shell wait pipeline
pyr -w shell show pipeline@1 --json
```

The quoted `'BASH'` marker preserves variables, quotes, continuations, and newlines until execution. `--stdin` takes up to 4 MiB of UTF-8 text via a file redirect, pipe, or heredoc. The workspace shell runs it. In `show`, `payload` points to the saved script. Referenced files and expanded argument values remain external. See the [multiline script guide](https://lthreec.github.io/pyruns/cli-guide#通过标准输入提交多行脚本).

Shell tasks preserve terminal colors through a cross-platform pseudoterminal: Linux and macOS use the system PTY; Windows uses native ConPTY when a console is already attached. Without an attached Windows console, Pyruns uses hidden stdout/stderr pipes to avoid opening a console window; colors may be lost. Captured SGR colors are stored and replayed; screen clearing, cursor positioning, and window-title controls are filtered.

Unless given an explicit workspace path, `exec` uses `<current-directory>/_pyruns_/_shell_`; it does not reuse a parent directory's shell workspace. The start banner and source state are written before command output is copied into the log. Source collection runs concurrently with the child process; stdout/stderr is continuously drained into a disk-backed buffer without sleeps or child-process blocking.

Use one `-e` followed by multiple `KEY=VALUE` entries, then `-c` for the complete command.
Repeating `-e` remains supported. Use a UTF-8 env file for larger sets:

```bash
pyr exec -nt train -e CUDA_VISIBLE_DEVICES=0 TOKENIZERS_PARALLELISM=false SEED=42 -c "python train.py"
pyr exec -nt train --env-file .env.train -e SEED=42 -c "python train.py"
```

Pyruns already sets `PYTHONUNBUFFERED=1`, `PYTHONIOENCODING=utf-8`, and `PYTHONUTF8=1` for child processes. In a POSIX shell, `CUDA_VISIBLE_DEVICES=0 pyr exec ...` also reaches the child for that invocation, but it is not persisted in task metadata and is not guaranteed on a later `pyr run`, Web UI run, or invocation from another terminal. Use `-e` or `--env-file` for reproducible values visible in `show`.

`--env-file` is repeatable; later files override earlier files and command-line `-e` values override all files. Files accept blank lines, whole-line `#` comments, and `KEY=VALUE` only. Values are persisted in task metadata, so do not store secrets there.

Preview an execution with no filesystem or process side effects; append `--json` for a strict,
versioned plan object:

```bash
pyr exec --dry-run -n report -c "python eval.py"
pyr exec --dry-run -n report --json -c "python eval.py"
```

The preview does not create `_pyruns_`, tasks, or settings files, and it does not start the user command. `--dry-run` and `--detach` are mutually exclusive.

```text
<project>/_pyruns_/_shell_/tasks/<task>/
├── task_info.json
├── config.sh | config.ps1 | config.cmd
├── run_logs/runN.log
└── artifacts/runN/    created by artifact_dir()
```

### Script Workspace

Use it for `argparse`, `pyruns.load()`, YAML configuration, batch expansion, and parameterized experiments:

```bash
pyr init train.py
pyr -w train add configs/quick.yaml
pyr -w train run quick
pyr -w train run --config configs/sweep.yaml -n sweep -j 4 --dry-run
pyr -w train run --config configs/sweep.yaml -n sweep -j 4
```

`run --config ... --dry-run` validates the YAML and lists expanded task candidates without creating or running them.

```text
<project>/_pyruns_/train/tasks/<task>/
├── task_info.json
├── config.yaml
├── run_logs/runN.log
└── artifacts/runN/    created by artifact_dir()
```

## Workspace selection

Inspection and management commands walk from the current directory toward its parents to find the nearest `_pyruns_`. They select the workspace automatically only when exactly one exists. Multiple workspaces require `-w`. `exec` is the exception: without an explicit workspace path, it always uses the current directory's `_pyruns_/_shell_`:

```bash
pyr -w shell ls
pyr -w train status
pyr -w ./train.py show baseline
pyr -w ./_pyruns_/train log baseline
```

Task names must be exact. Indices and fuzzy target resolution are not supported. `show` and `log` accept `TASK --run RUN` or the shorter `TASK@RUN` for a historical run, so `@` is reserved in new task names.

## Python integration

### Zero-intrusion `argparse`

```python
import argparse

parser = argparse.ArgumentParser()
parser.add_argument("--lr", type=float, default=1e-3)
parser.add_argument("--epochs", type=int, default=10)
args = parser.parse_args()
```

```bash
pyr init train.py
pyr ui train.py
```

### `pyruns.load()` configuration

```python
import os

import pyruns

cfg = pyruns.load()
print(cfg.training.lr)
```

```bash
pyr init train.py --config configs/default.yaml
pyr -w train add configs/default.yaml -n baseline
pyr -w train run baseline
```

## In-script API

| API | Purpose |
| --- | --- |
| `pyruns.load()` | load the current task configuration as a dot-accessible object |
| `pyruns.read(file_path=None)` | explicitly read YAML or JSON |
| `pyruns.record(*values, **kwargs)` | join strings and variables with spaces like `print` and append one run note. Named fields update the run summary |
| `pyruns.track(...)` | log one step or import a batch of measurements |
| `pyruns.get_task_dir()` | return the current shell or configuration task directory |
| `pyruns.get_run_index()` | return the current run number starting at 1 |
| `pyruns.artifact_dir()` | create and return `artifacts/runN/` inside the task directory |

Starting in 0.4.0, shell tasks also store `artifact_dir()` outputs under their own task directory. Existing files stay in the working directory. Paths explicitly chosen by your script are unchanged.

```python
import os
import pyruns

cfg = pyruns.load()

for epoch in range(cfg.training.epochs):
    loss = train_one_epoch()
    pyruns.track(epoch=epoch, loss=loss, title="Training loss")

model.save(os.path.join(pyruns.artifact_dir(), "model.pt"))
pyruns.record("Training finished. Final loss:", loss, final_loss=loss, seed=cfg.training.seed)
```

`record` and `track` also work in Python scripts launched by a Pyruns shell task. The example appends a message to **Notes → Script records** and updates `final_loss` and `seed` in the run summary. Saving or clearing **My notes** preserves script messages grouped by run. If two people edit the notes, both versions remain available. For edits to separate passages, you can preview the combined text before saving. For edits to the same line, compare the saved version and revise your draft.

Open **Monitor → Charts** to load `track()` data on demand. Hover to see the step and metric value together. With smoothing enabled, the tooltip shows raw and smoothed values at the same step. Overlay training and validation curves, use log scales, or switch to a histogram. Drag dividers to resize the layout, click a legend entry to hide a curve, and drag to zoom. Save the current view as a PNG.

**Compare runs** matches metric keys across tasks and past runs. The optional `title` sets the default chart name. For different keys, choose the corresponding curve in **Chart settings → Compare metrics**. Inspect several charts at the same step or plot the mean and standard deviation across seeds at shared steps.

Record parameters and scores with `pyruns.record(lr=lr, score=score)`. Open **Task Manager → Results**, press Enter to keep each filter and download the matching rows as CSV. Select 2–6 runs and open **Parameters & results** to change the baseline or show only differences. If the runs share at least two numeric fields and at least one varies, switch to a scatter plot or parallel coordinates and export an SVG. Try the [CPU example](https://github.com/LthreeC/pyruns/tree/main/examples/8_live_metrics) or run `pyr help track`.

Run `python run_examples.py` in [examples/8_live_metrics](https://github.com/LthreeC/pyruns/tree/main/examples/8_live_metrics), then open `pyr ui shell`. The five CPU tasks demonstrate multi-run notes, comparisons across metric names and a 20,000-point curve.

Call `track()` directly in the training loop. Pyruns batches writes in the background and drains pending points on normal Python exit. A hard kill can lose unsaved points. To import existing data, pass a list of dictionaries to `pyruns.track(rows)` with up to 1,024 rows and 16 MiB per batch.

```bash
pyr help record
pyr help track
pyr -w train show baseline@1
pyr -w train show baseline@1 --json
```

Use `show TASK@N --json` to select run N. Read task-wide `notes`, the run summary in `selected_run.record` and metric arrays in `selected_run.track`. Each key appends independently. Write `val_step` alongside `val_loss` for intermittent validation.

### Find and compare results

- In **Manager → Results**, filter individual fields, rank runs, group by method and dataset, and compare up to six curves. Each group shows the mean and population standard deviation of the available numeric values.
- Open **Statistics and export** on a chart to see raw statistics, locate extrema, save SVG or download the run's original CSV. In a terminal, use `pyr -w shell export --tracks train@1 -o curves.csv`.
- Save your model, then call `pyr.record(checkpoint=path, step=step, score=score)` to associate that path with the reported result. Optional notifications in Preferences are off by default.
- Common NumPy scalars work. Only global rank 0 records by default in distributed jobs. Set `PYRUNS_METRIC_RANKS=all` to separate data by rank. Within one script you can choose explicit keys like `A/loss`, `B/loss`, `A_score` and `B_score`. See the [example](https://github.com/LthreeC/pyruns/blob/main/examples/8_live_metrics/groups.py).


## Inspection and lifecycle

```bash
pyr -w train ls -s running -s queued
pyr -w train status
pyr -w train show baseline
pyr -w train show baseline@2
pyr -w train show baseline --run 2
pyr -w train diff baseline@1 baseline@2
pyr -w shell diff baseline@1 candidate@1 --results
pyr -w train log baseline -f
pyr -w train log baseline --tail 100 -f
pyr -w train log baseline@2
pyr -w train wait baseline --timeout 600
```

`ls` marks pinned tasks with `PIN` and keeps them ahead of normal tasks for every sort. `--reverse` changes order inside each group. JSON listings and `show` expose an explicit `pinned` field.

`diff` compares saved inputs by default. Use `diff --results` for the named fields saved by `pyr.record`, including Shell runs. Numeric deltas are right minus left. Add `--json` to read `metric_rows` and `changed_fields`.

`log --tail 100 -f` prints the last 100 lines and follows the captured run. Use `--tail 0 -f` for new output only. Ctrl+C ends the log viewer and leaves the task running.

`wait --json` returns `{"schema_version": 1, "tasks": [...]}`. Each final task item includes `run_index`,
`exit_code`, and `exit_code_source`. Recorded runs use `"selected_run"`; an unstarted legacy
task uses `"unavailable"`, so scripts do not need to infer the exit code from a history array.

| Task operation | Command |
| --- | --- |
| Cancel a queued or running task | `pyr -w train stop baseline` |
| Rename an inactive task | `pyr -w train mv baseline new-name` |
| Pin or unpin | `pyr -w train pin baseline`, add `--off` to unpin |
| Move to trash immediately without prompting | `pyr -w train rm baseline` |
| Inspect trash and restore | `pyr -w train ls --trash`, then `pyr -w train restore baseline` |

## JSON and automation

Append `--json` only to commands that advertise machine output. Object results are strict JSON
objects with top-level `"schema_version": 1`; `export -f json` intentionally keeps its compatible
raw JSON array, with one element per run and no wrapper. YAML dates and timestamps become ISO 8601
strings, while NaN, Infinity, and unsupported objects are rejected rather than emitted as
non-standard JSON:

```bash
pyr -w shell ls --json
pyr -w shell status --json
pyr -w shell show smoke --json
pyr -w shell show smoke@2 --json
pyr -w shell show smoke --run 2 --json
pyr -w shell log smoke --path --json
pyr -w shell log smoke@2 --path --json
pyr config list --json
pyr metrics --json
pyr doctor --json
```

Logs are raw stdout by default; use `log --path` for a structured reference. Exports go to stdout unless a file is selected:

```bash
pyr -w train export -f csv
pyr -w train export baseline --format json
pyr -w train export -s completed -o results.csv
```

Select the export record format only with `--format` (or `-f`); filename extensions do not implicitly change it.

Exit status:

```text
0    command and all waited tasks succeeded
1    workspace, target, runtime, or task failure
2    invalid command-line usage
130  command interrupted by Ctrl+C
```

## Web UI

![Home](https://raw.githubusercontent.com/LthreeC/pyruns/main/docs/assets/tab_home.png)

![Generator](https://raw.githubusercontent.com/LthreeC/pyruns/main/docs/assets/tab_generator.png)

![Manager](https://raw.githubusercontent.com/LthreeC/pyruns/main/docs/assets/tab_manager.png)

```bash
pyr ui
pyr ui train.py
pyr ui train.py --config configs/default.yaml
pyr ui train
pyr ui shell
pyr ui shell -p 8099
pyr ui shell --no-browser
pyr dev train.py
```

Each form has one clear purpose:

- `pyr ui` opens the workspace chooser instead of guessing a target.
- `pyr ui shell` opens or creates the current project's shell workspace.
- `pyr ui train.py` initializes or opens that Python script workspace; add `--config` when its first template is required.
- `pyr ui train` or `pyr ui PATH` opens an existing exact workspace name or path.
- `pyr dev ...` enables hot reload for Pyruns frontend development; normal use belongs to `ui`.

`-p, --port` chooses the listening port. `--no-browser` starts only the server and prints its URL, while `--browser` forces automatic browser opening.

The UI listens only on the local loopback interface and generates a fresh private access token on
every start. The first browser request exchanges that token for a persistent `HttpOnly`, same-site
session cookie and removes it from the address bar. The cookie is renewed while in use and survives
normal updates or restarts for the same host, port, and workspace. Clearing browser data or local
`~/.pyruns/sessions` state requires opening the latest complete URL again. Do not share that URL;
the Web UI is a local tool, not a remote multi-user service.

Pyruns is not a code sandbox. Task commands and Python scripts inherit the current user's system
permissions; run only scripts, configurations, and commands that you trust.

- Home / Dashboard shows GPU and system state, task totals, and recent tasks for the current workspace.
- Generator edits script configuration through Grid, Tree, or YAML views, or edits shell commands before creating tasks.
- Manager searches, filters, sorts, and controls tasks in bulk, with run, stop, rename, pin, and recoverable removal actions.
- Monitor shows live or historical logs, log search, run and stop actions, details, and record export.
- The sidebar's Workspace control switches workspaces; Runtime configures Python, environment variables, GPUs, and execution behavior.

![Monitor](https://raw.githubusercontent.com/LthreeC/pyruns/main/docs/assets/tab_monitor.png)

## Disk is the source of truth

```text
<project>/_pyruns_/
├── _pyruns_settings.yaml
├── _shell_/
│   ├── script_info.json
│   └── tasks/
└── <script_name>/
    ├── script_info.json
    ├── config_default.yaml
    └── tasks/
```

The CLI and Web UI share the same files. Each `tasks/<name>/` contains a script or configuration, `task_info.json` and `run_logs/runN.log`. Large curves move to `tracks.sqlite3` automatically. See the [directory and recovery file guide](https://lthreec.github.io/pyruns/configuration#layout).

## Documentation

- [Getting started](https://lthreec.github.io/pyruns/getting-started)
- [CLI guide](https://lthreec.github.io/pyruns/cli-guide)
- [Configuration](https://lthreec.github.io/pyruns/configuration)
- [Web UI guide](https://lthreec.github.io/pyruns/ui-guide)
- [Batch syntax](https://lthreec.github.io/pyruns/batch-syntax)
- [Script API](https://lthreec.github.io/pyruns/api-reference)
- [Architecture](https://lthreec.github.io/pyruns/architecture)

## License

MIT
