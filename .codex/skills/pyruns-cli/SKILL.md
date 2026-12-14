---
name: pyruns-cli
description: Use the equivalent Git-style `pyr` and `pyruns` CLIs for tracked shell commands and Python experiment workspaces. Use one-shot commands for execution, inspection, lifecycle control, logs, configuration, metrics, exports, and explicit Web UI startup. There is no interactive terminal mode.
---

# Pyruns CLI

## Typical Experiment

For one command, use `pyr exec -n smoke -c "python -V"`. To preserve a whole Bash script with explicit flags and line breaks, submit its text from the project directory. This also works for Python projects without YAML.

```bash
pyr exec -nt train -d --json --stdin < train.sh
```

1. Check `submission_status` for `accepted`. Read the exact name from `claimed[0]` and the saved script path from `tasks[0].payload`. If submission is uncertain, inspect `pyr -w shell ls --json` before retrying.
2. Run `pyr -w shell wait TASK`. Detachment confirms submission only. Inspect `pyr -w shell log TASK` for failures.
3. For the first run, use `pyr -w shell show TASK@1 --json`. Check `selected_run.status`, `exit_code` and `log`. Read `payload` to verify the saved script. A bare `show TASK --json` has no `selected_run`.
4. `--stdin` captures the supplied text. Runtime expansions and referenced files such as `train.py` are external. Keep secrets out of the saved text and persisted environment. Use `pyr help exec` for PowerShell, heredocs, `--dry-run` and per-run `--gpu-queue` rules.

## Command Model

Use either official executable: short `pyr` or explicit `pyruns`. They expose the same commands, options, output contracts, and exit codes. Prefer `pyr` for brevity in repeated automation; use `pyruns` when the project name should be obvious. Every invocation performs one operation and exits.

```bash
pyr --help
pyruns --help
pyr help record
pyr help track
pyr exec --help
pyr COMMAND [OPTIONS]
pyruns COMMAND [OPTIONS]
pyr -w WORKSPACE COMMAND [OPTIONS]
```

Examples in this card use `pyr`, but replacing it with `pyruns` changes nothing. Use only the formal commands below; there is no interactive REPL:

```text
init exec add run ls status show diff log wait stop
rm restore mv pin export config metrics doctor ui dev help
```

Project context options must precede the command:

```text
-C, --directory PATH
-w, --workspace NAME|PATH|SCRIPT.py
--debug
--version
```

Machine-readable commands expose their own `--json` option. Put it after the command; there is no global leading form.

Use exact task names. Do not pass task indices or fuzzy names. For `show` and `log`, use `--run RUN` or append the shorter `@RUN` to select one positive historical run number; `@` is reserved and cannot appear in a new task name.

Use `pyr COMMAND --help` for command details. `exec` creates a new shell-workspace task for any program, including Python. `run` runs saved tasks of either workspace kind, or creates Python configuration tasks with `--config`; it is not a Python-only execution mode.

## Choose A Workspace

Use the shell workspace for arbitrary commands, repository reproduction, smoke tests, installs, preprocessing, training, evaluation, and other terminal workflows.

Use a script workspace when a Python entry point needs `argparse`, `pyruns.load()`, YAML snapshots, batch expansion, or per-task `config.yaml`.

Pyruns searches the current directory and its parents for `_pyruns_`. If it finds exactly one workspace, commands can omit `-w`. If it finds more than one, select one explicitly:

```bash
pyr -w shell ls
pyr -w train status
pyr -w path/to/train.py show baseline
pyr -w path/to/_pyruns_/train log baseline
```

`exec` is the exception to ancestor discovery: without an explicit workspace path, it always creates or uses `<current-directory>/_pyruns_/_shell_`. `-w shell` has the same current-directory anchor. Use an exact workspace path to target a shell workspace elsewhere.

Use `-C PATH` to run as if invoked from another directory:

```bash
pyr -C path/to/project -w shell status
```

## Track A Terminal Command

`exec` initializes the shell workspace automatically when needed. Supply a complete quoted command with `-c` / `--command`, or a complete script with `--stdin`.

```bash
pyr exec -c "python -V"
pyr exec -nt env-check -c "python -V"
pyr exec -n env-check -c "python -V"
pyr exec -n smoke -c "python train.py --epochs 1"
```

Omitting the name generates `task_YYYY-MM-DD_HH-MM-SS`. Use `-nt PREFIX` or
`--name-timestamp PREFIX` for `PREFIX_YYYY-MM-DD_HH-MM-SS`; use `-n NAME` or
`--name NAME` only when the exact stable name is important. Exact and timestamped naming
are mutually exclusive. Automatic names receive an additional unique suffix if they collide;
an explicit duplicate exact name remains an error.

Include the interpreter when tracking a call to an existing script. Reruns use the saved command and working directory to read that script again. Use `--stdin` to save the script text in the task.

```bash
pyr exec -n setup -c "bash ./scripts/setup.sh arg1"
pyr exec -n setup-ps -c "powershell -NoProfile -File .\scripts\setup.ps1"
pyr exec -n setup-cmd -c "cmd.exe /d /c .\scripts\setup.cmd"
pyr exec -n setup-bat -c "cmd.exe /d /c .\scripts\setup.bat"
```

Put program options, pipes, redirects, and other shell syntax inside the quotes. Use the calling shell's quoting rules so it passes one command string to Pyruns. Pyruns runs that string through the workspace shell and stores the shell executable and working directory for reruns.

```bash
pyr exec -n report -c "python eval.py > metrics.txt"
pyr exec -n train -c 'python train.py --label "run one"'
```

Relative paths like `metrics.txt` are shared by tasks in the same working directory. Omit the redirect for automatic per-run logs. For multiline scripts, use `--stdin` with a file redirect, pipe, or heredoc:

```bash
pyr exec -n pipeline -d --stdin <<'BASH'
set -euo pipefail
DATA_ROOT=${DATA_ROOT:-./data}
python preprocess.py --data "$DATA_ROOT"
python train.py --data "$DATA_ROOT" \
  --epochs 10
BASH

pyr exec -n from-file --stdin < pipeline.sh
pyr exec -n preview --dry-run --json --stdin < pipeline.sh
```

Quote the heredoc marker and place its closing marker alone at the start of its line. `--stdin` reads the complete UTF-8 script (up to 4 MiB), preserves its text with CRLF normalized to LF, and saves it before starting the task. Detached runs and reruns use the saved text. The configured workspace shell interprets the script. Set that shell to match the script's syntax.

Choose either `-c` or `--stdin`. Feed `--stdin` with raw script text via a pipe, redirect, or heredoc. In PowerShell, use a single-quoted here-string piped to `pyr exec --stdin`.

Shell tasks preserve terminal colors through one cross-platform pseudoterminal contract: Linux and macOS use the system PTY, while Windows explicitly uses native ConPTY without creating a visible console window. SGR colors are stored and replayed; screen clearing, cursor positioning, mode, and window-title controls are filtered. If terminal capture is unavailable, Pyruns falls back to ordinary stdout and stderr pipes.

The START banner and source state are written to the run log before Pyruns copies command output, so framework metadata never appears between command output lines. Source collection runs concurrently with the child process while stdout/stderr is continuously drained into a disk-backed spool; ordering adds no sleep or child-process backpressure.

Use `pyr -w shell run TASK` for a saved task. When creating a task, pass one quoted command to `-c` or feed a shell script to `--stdin`. Do not use `pyr exec -- PROGRAM ARGS`.

Set a few task-local environment variables with one `-e` or `--env` followed by multiple `KEY=VALUE` entries. Put these entries before `-c` or `--stdin`. You can also repeat `-e`.

```bash
pyr exec -n train -e CUDA_VISIBLE_DEVICES=0 TOKENIZERS_PARALLELISM=false SEED=42 -c "python train.py"
```

Pyruns already sets `PYTHONUNBUFFERED=1`, `PYTHONIOENCODING=utf-8`, and `PYTHONUTF8=1` for child processes. For larger sets, load one or more UTF-8 files containing blank lines, whole-line `#` comments, and `KEY=VALUE` entries:

```bash
pyr exec -n train --env-file .env.train -e SEED=42 -c "python train.py"
```

Later env files override earlier files; command-line `-e` values override every file. Env files do not evaluate shell syntax or interpolation. Task-local environment values are persisted in `task_info.json` and shown by `show`; do not put secrets there.

Environment variables set on the invoking shell are inherited for that invocation but are not persisted with the task. Use `-e` or `--env-file` when later CLI or Web UI reruns must receive the same value.

Foreground execution follows plain log output and returns the task result. Add `-d` or `--detach` only when the caller should return after the hidden runner accepts the task:

```bash
pyr exec -n train -d -c "python train.py --epochs 100"
pyr -w shell wait train
```

Ctrl+C during foreground `exec` or `run` requests cancellation of tasks submitted by that invocation. Ctrl+C during `wait` or `log -f`, and a `wait` timeout, stop observing only; the tasks continue. Use `stop` to cancel existing work.

On Windows, detached runners and their managed task processes do not open new console windows.

Preview `exec` without creating a workspace or task and without starting the user command:

```bash
pyr exec --dry-run -n smoke -c "python -V"
pyr exec --dry-run -n smoke --json -c "python -V"
```

The plan reports workspace creation, task-name availability, working directory, shell command text, runtime, and environment. `planned_name: null` indicates that automatic timestamp naming needs an additional unique suffix. Choose `--dry-run` to preview or `--detach` to start in the background.

## Use A Python Script Workspace

Initialize a script workspace without starting the Web UI:

```bash
pyr init train.py
pyr init train.py --config configs/default.yaml
```

Create task configurations from YAML:

```bash
pyr -w train add configs/quick.yaml
pyr -w train add configs/sweep.yaml -n ablation
```

Run existing tasks by exact name:

```bash
pyr -w train run quick
pyr -w train run ablation_a ablation_b -j 2
```

Create and run in one operation:

```bash
pyr -w train run --config configs/quick.yaml -n quick
pyr -w train run --config configs/quick.yaml -n quick --dry-run
pyr -w train run --config configs/quick.yaml -n quick --dry-run --json
```

`run --config ... --dry-run` reads and validates the YAML, reports expanded task candidates, and creates nothing. Dry-run is intentionally rejected for rerunning existing tasks and cannot be combined with `--detach`. Normal `run` waits for all requested tasks by default. It exits `1` if any task fails. `--detach` changes only waiting behavior. `-j/--jobs` is capped at the number of selected tasks. If a runner accepts only part of a batch, Pyruns reports exact `claimed` and `unclaimed` names and exits `1`.

## Record Results And Track Progress

Use `pyr help record` and `pyr help track` for runnable examples. Both APIs work inside Python started by a shell task or configuration task. Outside a managed task neither saves data.

```python
from pathlib import Path
import pyruns as pyr

for step in range(1, 5):
    loss = 1 / step
    pyr.track(step=step, loss=loss, title="Training loss")
pyr.record("Final loss", loss, final_loss=loss, steps=step)
(Path(pyr.artifact_dir()) / "score.txt").write_text(str(loss), encoding="utf-8")
```

- `record` appends messages to Notes → Script records, separate from My notes. Named fields such as `seed`, `lr` and `best_accuracy` update the run summary. Repeated keys keep their latest value. Use `print` for routine logs.
- Call `track` once per step. Pair sparse `val_loss` with `val_step`. Writes batch automatically and drain on normal Python exit. A hard kill may lose pending points. To import existing data, pass a list of dictionaries as `pyr.track(rows)` (up to 1,024 rows and 16 MiB per call).
- Use `show TASK@N --json` for run N. Read task-wide `notes` and per-run `selected_run.record`, `selected_run.track` and `selected_run.track_titles`. For the example, expect final loss 0.25 and four step values. Open Monitor → Charts for plots.

- To associate a saved model with a result, write the file yourself under `Path(pyr.artifact_dir())`, then call `pyr.record(checkpoint=path, step=step, score=score)` together. Read `selected_run.checkpoints[0].metrics` for the value at save time. Later summary updates can have a different score.
- To split phases within one run, use explicit keys like `pyr.track({"A/step": step, "A/loss": loss})`. Seed fields do not change grouping. Use `pyr.record(A_score=score)` for a summary alone. For a saved model, use `pyr.record({"A/checkpoint": path, "A/step": step, "A/score": score})`. The summary keeps `A/score`. The matching checkpoint's `metrics` contains `step` and `score`.
- In a distributed job with global `RANK` and `WORLD_SIZE > 1`, only rank 0 records by default. Use `PYRUNS_METRIC_RANKS=all` for per-rank keys. Guard model writes separately.
- Verify `selected_run.metric_warnings`, the log, point counts and model files before reporting success. Non-finite values produce gaps. Use `pyr -w shell export --tracks TASK@N -o raw.csv` for raw values. The sample number is local to each metric. Match `val_step` to `val_loss` by sample number.


## Inspect And Control Tasks

Use these one-shot commands after either shell or script tasks exist:

```bash
pyr -w shell ls
pyr -w shell ls -s running -s queued
pyr -w shell status
pyr -w shell show train
pyr -w shell show train@2
pyr -w shell show train --run 2
pyr -w shell log train
pyr -w shell log train -f
pyr -w shell log train@2
pyr -w shell log train --run 2
pyr -w shell log train --path
pyr -w shell wait train --timeout 600
pyr -w shell stop train
pyr -w shell mv train train-lr1e3
pyr -w shell pin train-lr1e3
pyr -w shell pin train-lr1e3 --off
pyr -w shell ls --sort name --reverse
pyr -w shell rm train-lr1e3
pyr -w shell ls --trash
pyr -w shell restore train-lr1e3
```

`rm` is immediate and non-interactive, but recoverable: it moves tasks into workspace trash. There is no confirmation prompt and no `--yes` option.

`stop` asks the owning runner to terminate active work. A successful stop ends in `cancelled`, distinct from an execution failure, and the task remains rerunnable. `stop --timeout 0` waits indefinitely.

Pinned tasks show a `PIN` marker in human listings and a `pinned` boolean in JSON. They remain first for every active-task sort; `--reverse` changes order inside the pinned and unpinned groups without moving pinned tasks below normal tasks.

`log -f` streams bytes to stdout until the task finishes. It is not a prompt, REPL, full-screen viewer, or other interactive terminal mode. Ctrl+C stops following without stopping the task.

`show` and `log` both accept `TASK@RUN` and `TASK --run RUN`. Do not combine `TASK@RUN` with `--run`, and do not follow a historical log. A selected `show` run includes its start time, finish time, duration, raw exit code, PID, source state, record, track, and log path.

## Machine-Readable Operations

Put `--json` after commands that explicitly support it:

```bash
pyr -w shell ls --json
pyr -w shell status --json
pyr -w shell show train --json
pyr -w shell show train@2 --json
pyr -w shell log train --path --json
pyr -w shell log train@2 --path --json
pyr config list --json
pyr metrics --json
```

`log` prints the raw log by default and intentionally does not wrap it in JSON. Use `log --path` with `--json` when an automation client needs a machine-readable log reference. A task without an existing log is an operation error; Pyruns never returns a fabricated future path.

Strict JSON preserves YAML dates and timestamps as ISO 8601 strings. Unsupported objects, NaN, and Infinity remain errors instead of being stringified silently.

Export records to stdout by default:

```bash
pyr -w train export -f csv
pyr -w train export baseline --format json
pyr -w train export -s completed -o report.csv
```

CSV and JSON both emit one row per run with lifecycle columns and `pyr.record()` fields. Built-in columns take priority. Select the format with `--format` (or `-f`). Use `show TASK@N --json` for curves and notes. Use `diff` only when both runs have input snapshots. New shell runs share the task's current script, even with `--stdin`.

## Configuration And Metrics

```bash
pyr config list
pyr config get monitor_scrollback
pyr config set monitor_scrollback 200000
pyr config unset monitor_scrollback
pyr config path
pyr metrics
```

`config` edits project-level settings shared by the project's workspaces, so it does not require `-w`. Values passed to `config set` are parsed as YAML scalars, lists, or mappings and validated against known settings.

Concurrency is a per-run choice, not a project setting. Select it explicitly with `run -j/--jobs`. Pyruns coordinates tasks with threads while each tracked command still runs in its own child process.

## Start The Web UI Explicitly

The Web UI never starts from a bare `pyr` or `pyruns` call. Use:

```bash
pyr ui
pyr ui train.py
pyr ui train.py --config configs/default.yaml
pyr ui shell
pyr dev train.py
```

Pass an exact existing workspace name/path, `shell`, or a Python script path directly after `ui`. `ui` and `dev` do not accept `-w` or `--json`. Use `--no-browser` for headless servers.

The UI listens on loopback and prints a fresh tokenized URL on every start. The first browser request exchanges that token for a persistent HttpOnly, SameSite session cookie and redirects to a clean URL. The cookie renews while in use and survives normal UI updates or restarts for the same host, port, and workspace. Clearing browser data or local `~/.pyruns/sessions` state requires opening the latest complete URL again. With `--no-browser`, do not share that URL; this is a local UI, not a remote multi-user service.

## Disk Layout

Use `show TASK@N --json` to get the actual `directory`, `payload` and `selected_run.log` paths. Shell tasks normally live under `_pyruns_/_shell_/tasks/` and Python configuration tasks under `_pyruns_/<script>/tasks/`. Local storage can use a device-specific tasks folder.

Each task keeps its payload, `task_info.json` and `run_logs/runN.log`. Configuration runs also save `runN.input.json`. New shell runs have null `selected_run.input`. Large curves move to `tracks.sqlite3`, so use the CLI to read results. Leave recovery files and `task_info.json.revisions/` intact. Use `pyr.artifact_dir()` to save models and images in `<task_dir>/artifacts/runN` for either task kind. Shell tasks before 0.4.0 used the working directory. Old files remain there.

## Exit Status

```text
0    command and requested tasks succeeded
1    workspace, target, runtime, or task failure
2    invalid command-line usage
130  command interrupted by Ctrl+C
```

## Report Back

Report the exact `pyr` or `pyruns` command used, selected workspace, exact task name, final status, payload path, and latest log path. For long work, submit with `-d`, then use `wait`, `show`, and `log`; never drive a stateful prompt.

## Skill Limits

This skill is an instruction card only. Use the local Pyruns CLI and normal shell/Python tools for execution and validation.
