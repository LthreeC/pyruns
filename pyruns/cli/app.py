"""Declarative, script-friendly command line interface for Pyruns."""

from __future__ import annotations

import argparse
import difflib
import math
import os
import shutil
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from typing import NoReturn, Sequence

from pyruns import __version__
from pyruns.cli.errors import CliError, CliUsageError


_RECORD_HELP_TOPICS = ("record", "pyr.record", "pyruns.record")
_TRACK_HELP_TOPICS = ("track", "pyr.track", "pyruns.track")
_AGENT_HELP_TOPICS = ("agent",)


class _HelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Keep examples readable while retaining argparse's option formatting."""

    def __init__(self, prog: str) -> None:
        columns = shutil.get_terminal_size(fallback=(100, 24)).columns
        super().__init__(prog, max_help_position=30, width=max(40, min(columns, 100)))

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        """Reflow prose while preserving the indentation of examples and notes."""

        rendered: list[str] = []
        paragraph: list[str] = []

        def flush_paragraph() -> None:
            if not paragraph:
                return
            rendered.extend(
                textwrap.wrap(
                    " ".join(paragraph),
                    width=width,
                    initial_indent=indent,
                    subsequent_indent=indent,
                    break_long_words=False,
                    break_on_hyphens=False,
                )
            )
            paragraph.clear()

        for line in text.splitlines():
            if not line.strip():
                flush_paragraph()
                rendered.append("")
            elif line[:1].isspace():
                flush_paragraph()
                leading = line[: len(line) - len(line.lstrip())]
                prefix = indent + leading
                rendered.extend(
                    textwrap.wrap(
                        line.lstrip(),
                        width=width,
                        initial_indent=prefix,
                        subsequent_indent=prefix + "  ",
                        replace_whitespace=False,
                        break_long_words=False,
                        break_on_hyphens=False,
                    )
                )
            else:
                paragraph.append(line.strip())
        flush_paragraph()
        return "\n".join(rendered)


class _ArgumentParser(argparse.ArgumentParser):
    """ArgumentParser with concise, consistent errors."""

    def __init__(self, *args, **kwargs) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        if message == "unrecognized arguments: --json":
            message = (
                "--json is command-specific; append it only to a command "
                "that advertises --json in its help"
            )
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")

    def _check_value(self, action: argparse.Action, value: object) -> None:
        """Keep command typos concise while preserving exact matching."""

        choices = action.choices
        command_like = isinstance(action, argparse._SubParsersAction) or action.dest == "topic"
        if command_like and choices is not None and value not in choices:
            choice_names = [str(choice) for choice in choices]
            suggestions = difflib.get_close_matches(
                str(value),
                choice_names,
                n=1,
                cutoff=0.75,
            )
            kind = "action" if action.dest.endswith("_action") else "command"
            message = f"unknown {kind} '{value}'"
            if suggestions:
                message += f"\nDid you mean '{suggestions[0]}'?"
            self.error(message)
        super()._check_value(action, value)


@dataclass(frozen=True)
class CliContext:
    """Resolved invocation context shared with command handlers."""

    directory: str
    workspace: str | None
    json_output: bool
    debug: bool
    program: str = "pyr"


def _invoked_program(argv0: str | None = None) -> str:
    """Return the official executable name used for this invocation."""

    stem = os.path.splitext(os.path.basename(argv0 or sys.argv[0]))[0].lower()
    if stem.startswith("pyruns"):
        return "pyruns"
    if stem.startswith("pyr"):
        return "pyr"
    return "pyr"


def _configure_output_streams() -> None:
    """Keep Unicode output usable on restrictive terminal encodings."""

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(errors="backslashreplace")
        except (OSError, ValueError):
            pass


def _example_block(
    program: str,
    *examples: str,
    notes: Sequence[str] = (),
) -> str:
    sections = ["Examples:\n" + "\n".join(f"  {program} {example}" for example in examples)]
    if notes:
        sections.append("Notes:\n" + "\n".join(f"  {note}" for note in notes))
    return "\n\n".join(sections)


def _gpu_queue_argument(value: str) -> str:
    from pyruns.utils.gpu_wait import parse_gpu_wait_rule

    try:
        rule = parse_gpu_wait_rule(value)
        if not rule.enabled:
            raise ValueError("--gpu-queue requires all 5 fields; omit the option to use the task default")
        return rule.canonical
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _add_gpu_queue_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--gpu-queue", type=_gpu_queue_argument, metavar="RULE",
        help="GPU Queue rule for this run: COUNT-FREE_GIB-IDLE_PERCENT-STABLE_SECONDS-TIMEOUT_HOURS (all required)",
    )


def _gpu_queue_help(program: str) -> str:
    return (
        "GPU Queue:\n"
        "  --gpu-queue COUNT-FREE_GIB-IDLE_PERCENT-STABLE_SECONDS-TIMEOUT_HOURS\n"
        "  Bare numbers use the same units as the Web UI: GPUs, GiB, idle %, seconds, hours.\n"
        "  Example 2-20-70-15-2: two GPUs, each with >=20 GiB free and >=70% idle,\n"
        "  continuously eligible for 15 seconds; wait at most 2 hours before starting.\n"
        "  GPU idle percent = 100 - reported GPU utilization. All thresholds are per GPU.\n"
        "  For example, 93% utilization means 7% idle; 100% idle requires 0% utilization.\n"
        "  All requested GPUs must qualify together.\n"
        "  All five fields are required; incomplete rules such as 1-8 are usage errors.\n"
        "  Stability 0 starts as soon as eligible; timeout 0 waits indefinitely.\n"
        "  Optional units are case-insensitive: G/GiB, M/MiB (binary); GB/MB (decimal);\n"
        "  s/sec, m/min, h/hr for time. For example 2-20GiB-70%-15s-2hr.\n"
        "  Use device=0,1-20-70-15-2 to select exactly GPU indices 0 and 1.\n"
        "  Execution never falls back to CPU while waiting.\n"
        "  Each GPU is reserved for one task in this workspace; live metrics detect other work.\n"
        "  --gpu-queue overrides every saved rule for this invocation only; it is not saved.\n"
        "  Without it, a task saved in Manager > Details can use its GPU Queue default.\n"
        "  CLI does not inherit the Web Runtime project default; a task default still applies.\n"
        "  In the UI, choose Inherit project default, Off for this task, or a custom rule.\n"
        "  CUDA_VISIBLE_DEVICES is respected; unavailable devices remain queued until timeout.\n"
        "  GPU timeout limits queueing only, not the running command's duration.\n"
        "  Waiting output compares current values with requirements: ready/required GPU count,\n"
        "  per-GPU free memory and idle %, stable elapsed/required seconds, and wait elapsed/timeout.\n"
        "  ready/blocked states explain each condition; all blocking reasons are shown.\n"
        "  Stability resets on failed memory/idle thresholds, missing metrics, or interrupted sampling.\n"
        "  A reserved GPU can meet the stability target and still be blocked from allocation.\n"
        "  Missing metrics, devices outside the visible set, and workspace reservations are explicit.\n"
        f"  {program} exec --gpu-queue 2-20-70-15-2 -c \"python train.py --epochs 10\"\n"
        f"  {program} -w shell run TASK --gpu-queue 1-8-70-15-2\n"
        f"  {program} -w shell show TASK --json    current run's rule and GPU wait details\n"
        f"  Inspect devices with '{program} metrics'; use '{program} ui shell' for GPU settings."
    )


def _exec_help_epilog(program: str) -> str:
    """Return the command examples shown by ``pyr exec --help``."""

    return (
        "Examples:\n"
        "  Linux/Bash; adapt shell syntax and paths on other platforms.\n\n"
        "  Record complete commands and parameters:\n"
        f"    {program} exec -nt pipeline -d --stdin < pipeline.sh\n"
        "    With -d --json, check submission_status for 'accepted' before reading\n"
        "    claimed[0] (exact task name) and tasks[0].payload (saved script path).\n"
        "    If submission is uncertain, check 'ls --json' before retrying.\n"
        "    --stdin preserves parameters, assignments, quoting, continuations, and newlines.\n"
        "    The script is saved before starting (also with -d); reruns use the saved text.\n"
        "    It does not capture runtime-expanded argument values or external file contents.\n"
        "\n"
        "  Task naming:\n"
        f"    {program} exec -c \"python -V\"                       auto-name as task_<timestamp>\n"
        f"    {program} exec -nt smoke -c \"python -V\"             name as smoke_<timestamp>\n"
        f"    {program} exec -n smoke -c \"python -V\"               use the exact name smoke\n"
        "\n"
        "  Run an existing script by path:\n"
        f"    {program} exec -n setup -c \"bash ./scripts/setup.sh arg1\"\n"
        "    Include the interpreter. Reruns read the original script path again.\n"
        "    To save the script contents, use --stdin.\n\n"
        "  Quoted shell command (-c; also supports pipes, redirects, and chaining):\n"
        f"    {program} exec -n report -c \"python eval.py > metrics.txt\"\n"
        "    Redirects use the working directory. Another run can overwrite metrics.txt.\n"
        f"    {program} exec -n pipeline -c \"python prep.py && python train.py\"\n"
        f"    {program} exec -c \"python train.py --epochs 10\" -n train -d\n"
        "    -c accepts one quoted command string; Pyruns options can come before or after it.\n"
        "    Keep program options inside the quotes. Use --stdin for multiline scripts.\n"
        "    Do not use 'exec -- PROGRAM ARGS'; use -c or --stdin instead.\n"
        "    Single and double quotes follow the calling shell's rules. In Bash, single quotes\n"
        "    preserve $variables; double quotes can expand them before Pyruns receives the text.\n"
        "    Backticks substitute commands in Bash; use --stdin for scripts.\n\n"
        "  Multiline script (Bash):\n"
        f"    {program} exec -n pipeline -d --stdin <<'BASH'\n"
        "    set -euo pipefail\n"
        "    python prep.py\n"
        "    python train.py\n"
        "    BASH\n"
        "    Quote the marker to preserve variables; close with BASH alone at column 1.\n"
        "    UTF-8 input up to 4 MiB; CRLF is normalized to LF. Task processes do not inherit stdin.\n"
        f"    {program} exec -n pipeline --dry-run --json --stdin < pipeline.sh\n"
        "\n"
        "Shell selection:\n"
        "  By default, shell_mode=follow detects the invoking terminal's shell.\n"
        "  Match the shell to your script; shebangs do not switch it. To select Bash (Linux/WSL):\n"
        f"    {program} init\n"
        f"    {program} config set shell_executable /bin/bash\n"
        f"    {program} config set shell_mode custom\n"
        "  On other platforms, use the path to your installed shell.\n"
        f"  Restore terminal detection with '{program} config set shell_mode follow'.\n"
        "  Settings affect new tasks; reruns keep their saved interpreter.\n\n"
        "Platform notes:\n"
        "  Adjust quoting, variables, continuations, and input redirection to your shell.\n"
        "  Use paths/programs in the execution environment: D:\\data is normally /mnt/d/data in WSL.\n"
        "  PowerShell uses pipes or single-quoted here-strings instead of Bash '< file'/heredocs:\n"
        "    Get-Content -Raw -Encoding UTF8 .\\pipeline.ps1 |\n"
        f"      {program} exec -nt pipeline -d --stdin\n"
        "  The PowerShell pipeline can add a trailing newline. Check command in 'show TASK --json'.\n"
        "  Windows PowerShell 5.1: set UTF-8 pipe encoding before submitting:\n"
        "    $OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
        "  Windows PowerShell 5.1 lacks &&; cmd groups with double quotes.\n"
        "  Multistep scripts must explicitly stop/exit on errors using their shell's rules.\n\n"
        "Environment:\n"
        f"  {program} exec -n gpu0 -e CUDA_VISIBLE_DEVICES=0 SEED=42 -c \"python train.py\"\n"
        f"  {program} exec -n gpu0 --env-file .env.train -e SEED=42 -c \"python train.py\"\n"
        "  One -e accepts multiple KEY=VALUE entries; repeating -e is optional.\n"
        "  -e and --env-file are saved for reruns. Later env files override earlier ones; -e wins.\n"
        "  Set/export required variables in the script, or persist them with -e/--env-file.\n"
        "  Variables inherited from the invoking terminal affect this run but are not saved.\n"
        "  PYTHONUNBUFFERED=1, PYTHONIOENCODING=utf-8, and PYTHONUTF8=1 are automatic.\n"
        "  Persisted environment values are visible in task_info.json and 'show'; do not store secrets.\n\n"
        "Check the task (same project directory; use the exact printed name for TASK):\n"
        f"  {program} -w shell show TASK --json    status, saved script (payload), and log path\n"
        f"  {program} -w shell log TASK -f         follow the active log\n"
        f"  {program} -w shell wait TASK           wait for the final result\n"
        f"  {program} -w shell show TASK@1 --json  read selected_run.record and selected_run.track\n"
        f"  {program} -w shell run TASK            rerun the saved task\n"
        "  Automation: verify the payload file; report the exact name, status, payload and log paths.\n"
        "  Default exec follows logs and waits for the result.\n"
        "  With -d, exit 0 means accepted; use wait or show to check the task's final status.\n"
        "  Task results follow the launched command; scripts must wait/join their background jobs.\n"
        "  Ctrl+C during foreground exec requests cancellation of the task submitted by this call.\n"
        "  --dry-run and -d/--detach are mutually exclusive.\n\n"
        + _gpu_queue_help(program)
    )


def _agent_help_text(program: str) -> str:
    """Return the compact, package-only workflow for automation clients."""

    return (
        "Use this one-shot protocol for scripts, CI, and AI agents. One-shot CLI commands "
        "exit after their operation. 'ui' and 'dev' intentionally keep a Web service "
        "running until stopped. There is no interactive terminal mode.\n\n"
        "Choose one input form:\n"
        f"  {program} exec -n smoke -c \"python -V\"\n"
        f"  {program} exec -nt train -d --json --stdin < train.sh\n"
        "  -c records one quoted command. --stdin records complete multiline text.\n"
        "  Do not use 'exec -- PROGRAM ARGS'. Put the command in -c or --stdin.\n"
        "  Use --stdin for long commands so quoting, assignments, and newlines are saved.\n"
        "  Use --dry-run --json to preview without creating a task or starting a process.\n\n"
        "Workspace and reruns:\n"
        "  exec uses the current directory's shell workspace. Put -w before wait, show,\n"
        "  log, or run when a project contains more than one workspace.\n"
        "  Rerun a saved task with:\n"
        f"  {program} -w shell run TASK\n"
        "  For YAML-generated Python tasks:\n"
        f"  {program} init train.py\n"
        f"  {program} -w train run --config configs/quick.yaml\n\n"
        "After a detached submission:\n"
        "  Require submission_status == accepted. Read claimed[0] as the exact TASK name\n"
        "  and tasks[0].payload as the saved script path. If the receipt is missing or\n"
        f"  invalid, run '{program} -w shell ls --json' before retrying to avoid duplicates.\n\n"
        "Wait and inspect:\n"
        f"  {program} -w shell wait TASK --json\n"
        f"  {program} -w shell show TASK@1 --json\n"
        f"  {program} -w shell log TASK@1\n"
        "  -d only confirms acceptance. It does not confirm experiment success.\n"
        "  For a batch, process only claimed names and record every unclaimed name; a\n"
        "  partial acceptance exits 1. In wait JSON, check each tasks[].status,\n"
        "  tasks[].run_index, tasks[].exit_code, and tasks[].exit_code_source.\n"
        "  In selected_run, check status, exit_code, log, record, track,\n"
        "  metric_warnings, checkpoints, and the artifact paths. Use TASK@N or --run N\n"
        "  when a task has more than one run. A bare show TASK --json has no selected_run.\n\n"
        "Record results inside the launched Python code:\n"
        f"  {program} help record\n"
        f"  {program} help track\n"
        "  Use pyr.record() for parameters and final values, pyr.track() for curves,\n"
        "  and pyr.artifact_dir() for files that belong to this task and run.\n"
        "  Outside a Pyruns task, record() and track() do not save data.\n\n"
        "Control and export:\n"
        f"  {program} -w shell stop TASK\n"
        f"  {program} -w shell export TASK -f json\n"
        f"  {program} -w shell export --tracks TASK@1 -o curves.csv\n"
        "  stop cancels active work. A wait timeout or Ctrl+C only stops observing.\n"
        f"  Use '{program} metrics' for a host/GPU snapshot, '{program} doctor' for\n"
        f"  installation checks, and '{program} ui' only when the Web UI is wanted.\n"
        "  Add --json only to commands that advertise it; export uses -f csv/json.\n\n"
        "GPU queue:\n"
        f"  {program} exec -d --gpu-queue 2-20-70-15-2 --stdin < train.sh\n"
        "  The five fields are count, free GiB, idle percent, stable seconds, and\n"
        "  timeout hours. All requested GPUs must qualify together.\n"
        f"  Only this run uses the rule. See '{program} exec --help' for units and device\n"
        "  selection.\n\n"
        "Pyruns does not rewrite training code for distributed execution. Put torchrun,\n"
        "Accelerate, FSDP, or another launcher inside -c or --stdin.\n\n"
        "Final reports should include TASK, run number, status, raw exit_code, payload,\n"
        "latest log, artifact paths, key record fields, and any metric_warnings."
    )


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid port: {value}") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def _non_empty(value: str) -> str:
    text = str(value)
    if not text.strip():
        raise argparse.ArgumentTypeError("value must not be empty")
    return text


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a positive integer: {value}") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("value must be greater than zero")
    return parsed


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a non-negative integer: {value}") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("value must be zero or greater")
    return parsed


def _run_index(value: str) -> int:
    from pyruns.utils.info_io import MAX_RUN_HISTORY_SLOTS

    text = str(value)
    if not text.isdecimal():
        raise argparse.ArgumentTypeError("run must be a positive integer")
    normalized = text.lstrip("0") or "0"
    maximum = str(MAX_RUN_HISTORY_SLOTS)
    if (
        normalized == "0"
        or len(normalized) > len(maximum)
        or (len(normalized) == len(maximum) and normalized > maximum)
    ):
        raise argparse.ArgumentTypeError(
            f"run must be between 1 and {MAX_RUN_HISTORY_SLOTS}"
        )
    return int(normalized)


def _non_negative_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a non-negative number: {value}") from exc
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError("value must be a finite number that is zero or greater")
    return parsed


def _add_browser_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-p", "--port", type=_port, help="TCP port for the web application")
    browser = parser.add_mutually_exclusive_group()
    browser.add_argument("--browser", action="store_true", help="open the browser after startup")
    browser.add_argument("--no-browser", action="store_true", help="do not open a browser")


def _add_json_option(
    parser: argparse.ArgumentParser,
    *,
    help_text: str = "emit strict versioned JSON for this command",
) -> None:
    """Add machine output only to the command scope that owns it."""

    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help=help_text,
    )


def _validate_leading_option_scope(
    argv: Sequence[str],
    parser: argparse.ArgumentParser,
    command_names: set[str],
) -> None:
    """Reject command options placed before COMMAND with an actionable error."""

    index = 0
    while index < len(argv):
        token = str(argv[index])
        if token in command_names:
            return
        if token in {"-h", "--help", "--debug", "--version"}:
            index += 1
            continue
        if token in {"-C", "--directory", "-w", "--workspace"}:
            index += 2
            continue
        if token.startswith(("--directory=", "--workspace=")):
            index += 1
            continue
        if (token.startswith("-C") or token.startswith("-w")) and len(token) > 2:
            index += 1
            continue
        if token == "--json":
            parser.error(
                "--json is command-specific; place it after a command that advertises --json"
            )
        if token in {"-p", "--port"} or token.startswith(("-p", "--port=")):
            parser.error(
                f"-p/--port belongs to ui and dev; use '{parser.prog} ui --port PORT'"
            )
        if token in {"--browser", "--no-browser"}:
            parser.error(
                f"{token} belongs to ui and dev; place it after the command"
            )
        if token == "--":
            parser.error("COMMAND must appear before '--'")
        if token.startswith("-"):
            parser.error(
                f"unrecognized global option: {token}\n"
                "Put command-specific options after COMMAND"
            )
        return


def build_parser(
    program: str = "pyr",
    *,
    show_all_commands: bool = False,
) -> tuple[argparse.ArgumentParser, dict[str, argparse.ArgumentParser]]:
    """Build the complete CLI parser and its command-help index."""

    alternate = "pyruns" if program == "pyr" else "pyr"
    command_overview = (
        "All command groups:\n"
        "  task setup       init  exec  add  run\n"
        "  inspect          ls  status  show  diff  log\n"
        "  wait/control     wait  stop  rm  restore  mv  pin\n"
        "  output/settings  export  config  metrics  doctor\n"
        "  optional Web UI  ui  dev\n\n"
        if show_all_commands
        else ""
    )
    parser = _ArgumentParser(
        prog=program,
        formatter_class=_HelpFormatter,
        description=(
            "Pyruns saves terminal commands and Python experiments as named tasks under _pyruns_.\n"
            f"  {program} and {alternate} are identical. Use 'ui' (normal) or 'dev' (development) for the Web UI.\n\n"
            "Quick start -- track one terminal command:\n"
            f'  {program} exec -n check -c "python -V"   # save one command and wait\n'
            f"  {program} run check                      # rerun as check@2\n\n"
            "Save a complete shell script (Bash, no YAML needed):\n"
            f"  {program} exec -n train -d --stdin < train.sh\n"
            f"  {program} -w shell wait train            # -d only confirms submission\n"
            f"  {program} -w shell show train@1 --json   # inspect run 1\n"
            f"  {program} ui shell                       # optional Monitor > Charts\n"
            "  --stdin saves the script text and explicit arguments. Referenced files can change.\n"
            f"  See '{program} help exec' for heredocs, PowerShell, --dry-run and --gpu-queue.\n\n"
            "In Python launched by a shell or configuration task:\n"
            "  import pyruns as pyr\n"
            "  pyr.track(step=1, loss=0.4)     # append a point in the training loop\n"
            "  score = 0.93\n"
            '  pyr.record("Validation accuracy:", score, accuracy=score)\n'
            '  output = pyr.artifact_dir()      # path string for this task and run\n\n'
            f"  {program} help record   # append text to notes, save results in selected_run.record\n"
            f"  {program} help track    # log each step or import rows into selected_run.track\n"
            f"  {program} help agent    # submit, inspect, and report from automation\n"
            f"  {program} help export   # result tables and raw curves (--tracks TASK@N)\n"
            "  Use show TASK@N --json for selected_run. Outside a task, record and track save nothing."
        ),
        epilog=(
            command_overview
            + "Model: project -> workspace -> task -> numbered run\n"
            "  project    nearest project found from the current directory (or -C PATH) and its parents\n"
            "  workspace  shell for commands, or a script name for Python YAML tasks\n"
            "  task       one exact name (-n NAME) or a timestamped name (-nt PREFIX)\n"
            "  run        each rerun adds a number and keeps previous logs\n\n"
            "Notes:\n"
            "  Put context options (-C, -w, --debug) before COMMAND.\n"
            "  Object JSON output includes schema_version 1; export -f json emits a raw\n"
            "  JSON array for one row per run.\n"
            "  Task names are exact. With several workspaces, select one with -w.\n"
            "  exec uses the current directory's shell workspace and creates it automatically.\n"
            "  Examples use Linux/Bash; adapt shell syntax and paths on other platforms.\n\n"
            "More help:\n"
            f"  {program} COMMAND --help    show command options (for example, ui --port)\n\n"
            "Exit status: 0 success, 1 operation failed, 2 invalid usage, 130 interrupted."
        ),
    )
    parser.set_defaults(json_output=False)
    parser.add_argument(
        "-C",
        "--directory",
        type=_non_empty,
        default=".",
        metavar="PATH",
        help="resolve the project as if Pyruns was started in PATH; place before COMMAND",
    )
    parser.add_argument(
        "-w",
        "--workspace",
        type=_non_empty,
        metavar="NAME|PATH|SCRIPT.py",
        help="select an exact task workspace; use 'shell'; place before COMMAND",
    )
    parser.add_argument("--debug", action="store_true", help="show Python tracebacks for internal failures")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(
        dest="command",
        title="commands",
        metavar="COMMAND",
        parser_class=_ArgumentParser,
    )
    command_parsers: dict[str, argparse.ArgumentParser] = {}

    def command(
        name: str,
        *,
        help_text: str,
        description: str | None = None,
        epilog: str | None = None,
        json_help: str | None = "emit strict versioned JSON for this command",
    ) -> argparse.ArgumentParser:
        subparser = subparsers.add_parser(
            name,
            help=help_text,
            description=description or help_text,
            epilog=epilog,
            formatter_class=_HelpFormatter,
        )
        subparser.set_defaults(handler=name)
        if json_help is not None:
            _add_json_option(subparser, help_text=json_help)
        command_parsers[name] = subparser
        return subparser

    init = command(
        "init",
        help_text="create this project's shell workspace, or one for SCRIPT.py",
        description=(
            "Create workspace metadata and exit without starting a task or the Web UI.\n"
            "With no SCRIPT.py, initialize the project's shared shell workspace. With a Python\n"
            "script, initialize its script workspace and optionally import an initial YAML template."
        ),
        epilog=_example_block(
            program,
            "init",
            "init train.py",
            "init train.py --config configs/default.yaml",
            notes=(
                "exec creates the shell workspace automatically, so 'init' is optional for exec.",
                "--config requires SCRIPT.py and is copied as the script workspace template.",
                "Use 'ui ...' explicitly when a browser interface is wanted.",
            ),
        ),
    )
    init.add_argument(
        "script",
        nargs="?",
        type=_non_empty,
        metavar="SCRIPT.py",
        help="Python script for a script workspace",
    )
    init.add_argument(
        "--config",
        type=_non_empty,
        help="initial YAML template for the script workspace",
    )

    execute = command(
        "exec",
        help_text="create and run a tracked command or shell script",
        description=(
            "Create a new task in the current directory's shell workspace and run it.\n"
            "Any program, including Python, can be tracked. Use 'run' to rerun saved tasks.\n"
            "Choose one input: -c COMMAND_STRING or --stdin.\n"
            "Prefer --stdin to record a complete script and its\n"
            "explicit parameters, especially for long commands and AI agents.\n"
            "Supply a file redirect, pipe, or heredoc; --stdin never opens an interactive input prompt."
        ),
        epilog=_exec_help_epilog(program),
    )
    execute_name = execute.add_mutually_exclusive_group()
    execute_name.add_argument(
        "-n",
        "--name",
        type=_non_empty,
        help="exact task name",
    )
    execute_name.add_argument(
        "-nt",
        "--name-timestamp",
        type=_non_empty,
        metavar="PREFIX",
        help="task-name prefix followed by the current timestamp",
    )
    execute.add_argument(
        "-d", "--detach", action="store_true",
        help="run in the background; return after the runner accepts the task",
    )
    execute.add_argument(
        "--dry-run",
        action="store_true",
        help="preview the task and command without creating or running anything",
    )
    execute_source = execute.add_mutually_exclusive_group()
    _add_gpu_queue_option(execute)
    execute_source.add_argument(
        "-c",
        "--command",
        dest="shell_command",
        type=_non_empty,
        metavar="COMMAND_STRING",
        help="run a quoted command string through the workspace shell",
    )
    execute_source.add_argument(
        "--stdin",
        action="store_true",
        help="read and save a complete UTF-8 script; preferred for full command/parameter records",
    )
    execute.add_argument(
        "-e",
        "--env",
        action="extend",
        nargs="+",
        default=[],
        metavar="KEY=VALUE",
        help="persist one or more KEY=VALUE entries after one -e; repeatable",
    )
    execute.add_argument(
        "--env-file",
        action="append",
        type=_non_empty,
        default=[],
        metavar="PATH",
        help="persist KEY=VALUE lines from UTF-8 files; later files then -e take precedence",
    )

    add = command(
        "add",
        help_text="create named script tasks from YAML without running them",
        description=(
            "Read and validate YAML in a selected Python script workspace, expand any supported\n"
            "batch values, and create immutable task snapshots without running them. This command\n"
            "does not apply to the shell workspace.\n\n"
            "Example sweep.yaml (four tasks: two learning rates times two paired seed/tag values):\n"
            "  lr: '0.001 | 0.01'\n"
            "  seed: '(1 | 2)'\n"
            "  tag: '(a | b)'\n"
            "Bare pipes expand as a Cartesian product; parenthesized pipes pair values by position.\n"
            "All paired fields must have the same length. Integer ranges such as '(1, 4)' expand\n"
            "to 1, 2, 3 (end excluded). Ordinary values stay fixed."
        ),
        epilog=_example_block(
            program,
            "-w train add configs/quick.yaml",
            "-w train add sweep.yaml -n ablation --json",
            notes=(
                "Select a script workspace with -w when discovery is ambiguous.",
                "Relative CONFIG paths are checked beside the workspace's Python script, then in the current directory.",
                "Use an absolute CONFIG path to select a specific file.",
                "Batches use PREFIX_1-of-N names; existing names receive an extra unique suffix.",
                "Success prints the exact created names; use 'run TASK ...' to execute them later.",
            ),
        ),
    )
    add.add_argument("config", type=_non_empty, metavar="CONFIG", help="YAML configuration path")
    add.add_argument(
        "-n",
        "--name",
        type=_non_empty,
        help="task-name prefix; defaults to the YAML filename",
    )

    run = command(
        "run",
        help_text="run exact tasks, or create and run tasks from YAML",
        description=(
            "Run or rerun saved tasks in either a shell workspace or a Python script workspace.\n"
            "Use 'exec' to create and run a new command task. Alternatively,\n"
            "--config CONFIG creates script tasks from YAML and immediately runs them. By default Pyruns\n"
            "waits for every requested task and returns non-zero if any task fails."
        ),
        epilog=_example_block(
            program,
            "-w shell run pipeline",
            "-w train run baseline",
            "-w train run a b c -j 3",
            "-w train run --config configs/quick.yaml -n quick",
            "-w train run --config configs/quick.yaml -n quick --dry-run",
            "-w train run baseline --detach",
            notes=(
                "Use either TASK names or --config CONFIG, never both.",
                "Relative CONFIG paths are checked beside the workspace's Python script, then in the current directory.",
                "Use an absolute CONFIG path to select a specific file.",
                f"See '{program} add --help' for YAML batch syntax and generated task names.",
                "--name and --dry-run are valid only with --config.",
                "--dry-run validates and expands YAML but creates and runs nothing.",
                "--dry-run and -d/--detach are mutually exclusive.",
                "-j/--jobs controls how many tasks may run concurrently.",
                "By default Pyruns waits for every task and reports aggregate failure.",
                "Ctrl+C while waiting requests cancellation of tasks submitted by this run command.",
                "--detach changes waiting only; accepted tasks continue under the hidden runner.",
                "With --detach, exit 0 means accepted; use 'wait' or 'show' to check final status.",
                "Task results follow the launched command; scripts must wait/join their background jobs.",
                "A partial runner acceptance is reported with claimed and unclaimed names and exits 1.",
            ),
        ),
    )
    run.add_argument("tasks", nargs="*", type=_non_empty, metavar="TASK", help="exact task name")
    run.add_argument(
        "--config",
        type=_non_empty,
        metavar="CONFIG",
        help="create tasks from this YAML configuration before running",
    )
    run.add_argument("-n", "--name", type=_non_empty, help="task-name prefix used with --config")
    run.add_argument(
        "-j",
        "--jobs",
        type=_positive_int,
        default=1,
        metavar="N",
        help="maximum number of tasks to run concurrently",
    )
    run.add_argument("-d", "--detach", action="store_true", help="return after the runner accepts all tasks")
    _add_gpu_queue_option(run)
    run.epilog = str(run.epilog or "") + "\n\n" + _gpu_queue_help(program)
    run.add_argument(
        "--dry-run",
        action="store_true",
        help="preview task creation from --config without creating or running anything",
    )

    listing = command(
        "ls",
        help_text="list tasks in the selected workspace",
        description=(
            "List task summaries from one workspace. QUERY performs a case-insensitive text search;\n"
            "repeat --status to include several states. Use --trash to inspect recoverable deleted\n"
            "tasks instead of the active task list. Pinned active tasks always remain first."
        ),
        epilog=_example_block(
            program,
            "ls",
            "-w train ls loss",
            "ls --status failed --limit 20",
            "ls --status running --status queued --json",
            "ls --sort name --reverse",
            "ls --trash",
            notes=(
                "Without -w, Pyruns uses the only workspace discovered from the current directory.",
                "QUERY searches task names, notes, and saved configuration or command text.",
                "Use Web UI search to include log contents; --trash searches names only.",
                "--status is repeatable; --limit applies after filtering and ordering.",
                "--reverse reverses each pinned/unpinned group; pinned tasks still remain first.",
                "Use --json for strict, versioned machine-readable task summaries.",
            ),
        ),
    )
    listing.add_argument("query", nargs="?", metavar="QUERY", help="case-insensitive text filter")
    listing.add_argument(
        "-s",
        "--status",
        action="append",
        choices=("pending", "queued", "running", "completed", "failed", "cancelled"),
        metavar="STATUS",
        help="filter by pending, queued, running, completed, failed, or cancelled; repeatable",
    )
    listing.add_argument("-n", "--limit", type=_positive_int, help="maximum number of rows")
    listing.add_argument("--sort", choices=("created", "name", "status"), default="created", help="sort key")
    listing.add_argument(
        "--reverse",
        action="store_true",
        help="reverse ordering within pinned and unpinned groups",
    )
    listing.add_argument("--trash", action="store_true", help="list soft-deleted tasks")

    command(
        "status",
        help_text="summarize task states in one workspace",
        description=(
            "Print the selected workspace path and kind, total task count, counts for every lifecycle\n"
            "state, and exact names of queued or running tasks. This is a one-shot snapshot."
        ),
        epilog=_example_block(
            program,
            "status",
            "-w shell status",
            "-w train status --json",
            notes=(
                "Use 'metrics' for host CPU, memory, and GPU data; status reports task state only.",
                "-w remains a context option before 'status'; --json may follow it.",
            ),
        ),
    )

    show = command(
        "show",
        help_text="show one task's metadata, command, and paths",
        description=(
            "Show one exact task's status, pin, payload, command, working directory, environment, runtime\n"
            "history, and log paths. Use --run RUN or append @RUN to inspect one run."
        ),
        epilog=_example_block(
            program,
            "show smoke",
            "show smoke@2",
            "show smoke --run 2",
            "-w train show baseline --json",
            notes=(
                "TASK is an exact name. New task names reserve @ for the TASK@RUN shorthand.",
                "TASK@RUN and --run RUN select the same historical run.",
                "TASK@RUN cannot be combined with --run.",
                "With --json and a run selector, selected_run contains that run's status, index, exit_code, and log.",
                "Top-level JSON fields still describe the current task.",
                f"Read task-wide notes and selected_run.record for this run's results. See '{program} help record'.",
                f"Read curves in selected_run.track and chart names in selected_run.track_titles. See '{program} help track'.",
                "payload is the current task file path. For --stdin, command is the current shell script text.",
                "New shell runs have null selected_run.input.",
                "Python configuration runs save launch settings in selected_run.input when available.",
                "Use 'log TASK[@RUN]' to print the corresponding log content.",
            ),
        ),
    )
    show.add_argument("task", metavar="TASK[@RUN]", help="exact task name, optionally at one run number")
    show.add_argument("--run", type=_run_index, help="select a historical run number")

    diff = command(
        "diff",
        help_text="compare run inputs or recorded results",
        description="Compare saved inputs, or use --results to compare pyr.record() fields for any two runs.",
        epilog=_example_block(
            program, "-w train diff baseline@1 baseline@2", "-w shell diff baseline@1 candidate@1 --results --json",
            notes=(
                "Both references require @RUN and belong to the selected workspace.",
                "Python configuration runs save input snapshots. New shell runs share one task script.",
                "--results shows the union of recorded fields. Numeric delta = right minus left.",
                "Returns 0 for a comparison, 1 for a missing input or if neither run recorded fields.",
                "Snapshots contain task inputs, not external files or all inherited environment variables.",
                "Large diffs are shortened (256 KiB / 4000 lines); --json reports truncated.",
                "Check selected_run.input in 'show TASK@RUN --json'. A null value means no snapshot.",
            ),
        ),
    )
    diff.add_argument("left", metavar="TASK@RUN", help="first run")
    diff.add_argument("right", metavar="TASK@RUN", help="second run")
    diff.add_argument("--results", action="store_true", help="compare recorded parameters and scores instead of inputs")

    logs = command(
        "log",
        help_text="print, follow, or locate one task log",
        description=(
            "Print the latest log, select a historical run, follow an active run as raw stdout, or\n"
            "print only the resolved log path. TASK@RUN and --run RUN select the same history."
        ),
        epilog=_example_block(
            program,
            "log smoke",
            "log smoke -f",
            "log smoke --tail 100 -f",
            "log smoke@2",
            "log smoke --run 2",
            "log smoke --path",
            "log smoke@2 --path --json",
            notes=(
                "TASK@RUN cannot be combined with --run or --follow.",
                "--follow cannot be combined with --run or --path and rejects a pending task.",
                "Raw log output is intentionally not JSON; combine --json with --path instead.",
                "--tail N starts with the last N lines; --tail 0 -f shows only new output. Cannot combine with --path.",
                "--follow streams bytes until the task finishes; it is not an interactive terminal.",
                "Plain log returns 0 when read successfully; --follow returns 0 for completed tasks, 1 for failed or cancelled tasks.",
                "Ctrl+C stops following and returns 130; it does not stop the task.",
            ),
        ),
        json_help="with --path, emit a JSON object containing the selected log path",
    )
    logs.add_argument("task", metavar="TASK[@RUN]", help="exact task name, optionally at one run number")
    logs.add_argument("-f", "--follow", action="store_true", help="wait for new output until the task finishes")
    logs.add_argument("--tail", type=_non_negative_int, metavar="N", help="print the last N lines, then follow if -f; zero skips existing output")
    logs.add_argument("--run", type=_run_index, help="select a historical run number")
    logs.add_argument("--path", action="store_true", help="print only the selected log path")

    wait = command(
        "wait",
        help_text="wait for submitted tasks and return their result",
        description=(
            "Wait until every exact queued or running task reaches a final state, then return success\n"
            "only when all of them completed successfully. Pending tasks have not been submitted and\n"
            "are rejected instead of waiting forever."
        ),
        epilog=_example_block(
            program,
            "wait train",
            "-w train wait seed1 seed2 --timeout 600",
            notes=(
                "Already-finished tasks return their recorded result immediately.",
                "--notify sends task names, run numbers, status and warning types once after all tasks finish.",
                "Set PYRUNS_WEBHOOK_URL only in the waiting shell. Delivery failure does not change exit status.",
                "--timeout 0 means wait indefinitely; a positive timeout is measured in seconds.",
                "Timeout or Ctrl+C stops waiting only; the tasks continue running.",
                "With --json, each final tasks[] item includes run_index, exit_code, and "
                "exit_code_source. Recorded runs use selected_run; an unstarted legacy "
                "item uses unavailable.",
                "Exit status is 1 for task failure, cancellation, or timeout, and 130 if interrupted.",
            ),
        ),
    )
    wait.add_argument("tasks", nargs="+", metavar="TASK", help="exact task name")
    wait.add_argument("--notify", action="store_true", help="POST final results to PYRUNS_WEBHOOK_URL over HTTPS")
    wait.add_argument("--timeout", type=_non_negative_float, default=0.0, help="seconds to wait; zero means forever")

    cancel = command(
        "stop",
        help_text="stop active tasks through their owning runner",
        description=(
            "Persist a cancellation request for each exact queued or running task and wait for its\n"
            "owning runner to finish cancellation. If the runner has expired, Pyruns can stop a\n"
            "local process after verifying its identity. Remote or unverifiable live work keeps\n"
            "the cancellation request pending. Once the local process is confirmed gone,\n"
            "the cancellation request is finalized as 'cancelled'."
        ),
        epilog=_example_block(
            program,
            "stop train",
            "-w train stop seed1 seed2 --timeout 30",
            notes=(
                "Only active queued or running tasks can be stopped.",
                "The default timeout is 15 seconds, including workspace lookup and saving the request.",
                "Timeout or Ctrl+C stops waiting; cancellation requests already sent remain active.",
                "Exit status is 0 only when every target ends as cancelled, 1 on failure or timeout, 130 if interrupted.",
            ),
        ),
    )
    cancel.add_argument("tasks", nargs="+", metavar="TASK", help="exact active task name")
    cancel.add_argument(
        "--timeout",
        type=_non_negative_float,
        default=15.0,
        help="seconds for the entire Stop operation; zero means forever",
    )

    remove = command(
        "rm",
        help_text="soft-delete tasks to recoverable workspace trash",
        description=(
            "Move exact inactive tasks into this workspace's trash. Removal is immediate and\n"
            "non-interactive, but it is recoverable with 'restore'; task files are not permanently\n"
            "deleted by this command."
        ),
        epilog=_example_block(
            program,
            "rm obsolete-run",
            "-w train rm seed1 seed2",
            "ls --trash",
            notes=(
                "rm has no confirmation prompt and no --yes option.",
                "Queued or running tasks must be stopped before removal.",
            ),
        ),
    )
    remove.add_argument("tasks", nargs="+", metavar="TASK", help="exact task name")

    restore = command(
        "restore",
        help_text="restore tasks from workspace trash",
        description=(
            "Move exact trashed tasks back into the active task list with their metadata, payloads,\n"
            "logs, and run history intact."
        ),
        epilog=_example_block(
            program,
            "ls --trash --json",
            "restore obsolete-run",
            "-w train restore obsolete-run",
            notes=(
                "Use the task name; if ambiguous, copy trash_name from 'ls --trash --json'.",
                "Restore fails rather than overwriting an active task with the same name.",
            ),
        ),
    )
    restore.add_argument("tasks", nargs="+", metavar="TASK", help="exact trashed task name or trash_name")

    rename = command(
        "mv",
        help_text="rename one inactive task",
        description=(
            "Rename one exact inactive task and its task directory while preserving its payload,\n"
            "metadata, logs, and run history."
        ),
        epilog=_example_block(
            program,
            "mv baseline baseline-lr1e3",
            "-w train mv seed1 seed1-final",
            notes=(
                "Queued or running tasks cannot be renamed.",
                "NEW_NAME must be a valid unused exact task name; @ is reserved for run references.",
            ),
        ),
    )
    rename.add_argument("task", metavar="TASK", help="exact task name")
    rename.add_argument("new_name", metavar="NEW_NAME", help="new exact task name")

    pin = command(
        "pin",
        help_text="set or clear the pinned state of tasks",
        description=(
            "Mark exact tasks as pinned for prominent, stable ordering in task views, or clear that\n"
            "state with --off. Pinning does not start, stop, or otherwise modify a task run."
        ),
        epilog=_example_block(
            program,
            "pin baseline",
            "pin seed1 seed2",
            "pin baseline --off",
            notes=(
                "The operation is idempotent and accepts both active and inactive tasks.",
            ),
        ),
    )
    pin.add_argument("tasks", nargs="+", metavar="TASK", help="exact task name")
    pin.add_argument("--off", action="store_true", help="clear pinned state instead of setting it")

    export = command(
        "export",
        help_text="export task run records as CSV or JSON",
        description=(
            "Export one row per run with status, timing, exit code and pyr.record() fields.\n"
            "Omit task names to export all tasks in the workspace."
        ),
        epilog=_example_block(
            program,
            "export",
            "export -f json",
            "export baseline -f csv -o report.csv",
            "export --tracks baseline@1 -o curves.csv",
            "export -s completed -o -",
            notes=(
                "The default format is CSV and the default output '-' means stdout.",
                "-f json writes an array of objects. Each object has name, run (1-based), status",
                "and recorded fields at the same level, e.g. row['run'] and row['accuracy'].",
                "Built-in columns take priority over identically named record fields.",
                f"For notes and full curves see '{program} help show'.",
                "--tracks TASK@RUN writes metric,sample,value,elapsed_seconds for that run.",
                "Sample is 1-based within a metric. Steps are separate series. Missing cells stay blank.",
                "--status is repeatable. Runs without metrics still include lifecycle fields.",
                "--status filters individual run records by their recorded status, not the task's current status.",
                "Tasks with no recorded runs produce no rows.",
                "Choose CSV or JSON records with --format; output filenames do not select a format.",
            ),
        ),
        json_help=None,
    )
    export.add_argument("tasks", nargs="*", metavar="TASK", help="exact task names; defaults to all")
    export.add_argument("--tracks", action="store_true", help="export raw curves for one TASK@RUN as CSV, including steps and gaps")
    export.add_argument(
        "-s",
        "--status",
        action="append",
        choices=("pending", "queued", "running", "completed", "failed", "cancelled"),
        metavar="STATUS",
        help="filter by pending, queued, running, completed, failed, or cancelled; repeatable",
    )
    export.add_argument("-f", "--format", choices=("csv", "json"), help="output format; defaults to CSV")
    export.add_argument("-o", "--output", default="-", metavar="PATH", help="output path; '-' means stdout")

    config = command(
        "config",
        help_text="read or change project settings",
        description=(
            "Read or update settings shared by every workspace in the current project. Config does\n"
            "not accept -w/--workspace. Values passed to 'set' use YAML syntax and are validated against the\n"
            "known setting's type and allowed range before anything is persisted."
        ),
        epilog=_example_block(
            program,
            "config list",
            "config get monitor_scrollback",
            "config set monitor_scrollback 200000",
            "config set global_env '{CUDA_VISIBLE_DEVICES: 0, SEED: 42}'",
            "config unset monitor_scrollback",
            "config path",
            notes=(
                "Settings are project-wide; use -C PATH before config to select the project.",
                "In a new directory, run 'init' first to create the project settings location.",
                "VALUE is one YAML scalar, list, or mapping; quote mappings as one shell argument.",
                "global_env is persisted for Web UI runs; CLI tasks inherit the invoking terminal.",
                "Use 'exec -e' or '--env-file' for environment values saved with a task.",
                "Use 'unset' to restore the built-in default rather than writing a guessed value.",
            ),
        ),
        json_help=None,
    )
    config_subparsers = config.add_subparsers(
        dest="config_action",
        title="config actions",
        metavar="ACTION",
        parser_class=_ArgumentParser,
    )
    config_list = config_subparsers.add_parser(
        "list",
        help="list effective settings",
        description="Print every effective project setting after defaults and saved values are merged.",
        epilog=_example_block(program, "config list", "config list --json"),
        formatter_class=_HelpFormatter,
    )
    config_list.set_defaults(config_action="list")
    _add_json_option(config_list)
    config_get = config_subparsers.add_parser(
        "get",
        help="print one effective setting",
        description="Print one known setting after defaults and saved values are merged.",
        epilog=_example_block(program, "config get monitor_scrollback"),
        formatter_class=_HelpFormatter,
    )
    config_get.add_argument("key", metavar="KEY", help="known project setting name")
    _add_json_option(config_get)
    config_set = config_subparsers.add_parser(
        "set",
        help="set one project setting",
        description=(
            "Parse VALUE as YAML, validate it for KEY, persist it in the project settings file,\n"
            "and print the normalized saved value."
        ),
        epilog=_example_block(
            program,
            "config set monitor_scrollback 200000",
            "config set gpu_scheduler_device_ids '[0, 1]'",
            "config set global_env '{CUDA_VISIBLE_DEVICES: 0, SEED: 42}'",
            notes=(
                "Quote lists and mappings so the shell passes VALUE as one argument.",
                "Environment variable names and values are validated before global_env is saved.",
            ),
        ),
        formatter_class=_HelpFormatter,
    )
    config_set.add_argument("key", metavar="KEY", help="known project setting name")
    config_set.add_argument("value", metavar="VALUE", help="YAML scalar, list, or mapping")
    _add_json_option(config_set)
    config_unset = config_subparsers.add_parser(
        "unset",
        help="restore one setting to its default",
        description="Remove one saved override so its built-in default becomes effective.",
        epilog=_example_block(program, "config unset monitor_scrollback"),
        formatter_class=_HelpFormatter,
    )
    config_unset.add_argument("key", metavar="KEY", help="known project setting name")
    _add_json_option(config_unset)
    config_path = config_subparsers.add_parser(
        "path",
        help="print the project settings path",
        description="Print the normalized path of this project's settings YAML file.",
        epilog=_example_block(program, "config path"),
        formatter_class=_HelpFormatter,
    )
    _add_json_option(config_path)

    metrics = command(
        "metrics",
        help_text="print a CPU, memory, and GPU snapshot",
        description=(
            "Sample host CPU, memory, and available GPU metrics once, print the result, and exit.\n"
            "This command does not require a workspace. With --record, write timestamped samples until Ctrl+C or --count."
        ),
        epilog=_example_block(
            program,
            "metrics",
            "metrics --json",
            "metrics --record host.csv --interval 60",
            notes=(
                "Use Home > Host > Host history to open a recording.",
                "Use --json for a strict, versioned machine-readable snapshot.",
            ),
        ),
    )
    metrics.add_argument("--record", metavar="NEW.csv", help="write a new host history CSV; existing files are protected")
    metrics.add_argument("--interval", type=_positive_int, metavar="SECONDS", help="recording interval (default: 60)")
    metrics.add_argument("--count", type=_positive_int, metavar="N", help="finish after N recorded samples")

    command(
        "doctor",
        help_text="check installation, runtimes, and optional workspace storage",
        description="Check Python/dependency imports, shell, ripgrep, optional NVIDIA GPUs, and existing workspace storage.",
        epilog=_example_block(
            program, "doctor", "doctor --json", "-w shell doctor",
            notes=(
                "Works without an initialized project. Does not install packages or change task/settings files.",
                "An existing workspace is checked with disposable read/write, atomic-replace, and lock probes.",
                "Missing optional NVIDIA GPUs do not fail the check. Exit 1 means a required check failed.",
            ),
        ),
    )

    ui = command(
        "ui",
        help_text="start the optional Web UI",
        description=(
            "Start the Web UI workspace launcher, open an exact existing WORKSPACE, or\n"
            "initialize and open SCRIPT.py. Use 'ui shell' for the project shell workspace.\n"
            "UI commands do not accept -w/--workspace or --json."
        ),
        epilog=_example_block(
            program,
            "ui",
            "ui train.py",
            "ui train.py --config settings.yaml",
            "ui shell",
            "ui shell --no-browser",
            "ui shell --no-browser --port 8099",
            notes=(
                "With no target, ui opens the workspace launcher and does not guess a workspace.",
                "Pass shell, an existing workspace name/path, or a Python script directly after ui.",
                "Do not write '-w shell ui'; pass the workspace directly after 'ui'.",
                "Use 'ui --help' to discover --port, --browser, and --no-browser.",
                "Startup prints a private tokenized loopback URL; do not share it.",
                "--no-browser keeps the server headless; stop it with Ctrl+C or the service manager.",
            ),
        ),
        json_help=None,
    )
    ui.add_argument(
        "target",
        nargs="?",
        type=_non_empty,
        metavar="WORKSPACE|SCRIPT.py",
        help="existing workspace name/path, 'shell', or Python script path",
    )
    ui.add_argument(
        "--config",
        type=_non_empty,
        help="initial YAML template; requires a SCRIPT.py target",
    )
    _add_browser_options(ui)

    dev = command(
        "dev",
        help_text="start the Web UI with hot reload",
        description=(
            "Initialize and open SCRIPT.py with Web UI hot reload.\n"
            "This is a development server, not the normal production UI entry.\n"
            "UI commands do not accept -w/--workspace or --json."
        ),
        json_help=None,
        epilog=_example_block(
            program,
            "dev train.py",
            "dev train.py --config configs/default.yaml",
            "dev train.py --no-browser --port 8099",
            notes=(
                "Use 'ui' for normal use; dev enables server hot reload for Pyruns development.",
                "SCRIPT.py is required and --config imports the initial YAML template.",
            ),
        ),
    )
    dev.add_argument(
        "script",
        type=_non_empty,
        metavar="SCRIPT.py",
        help="Python script workspace to open",
    )
    dev.add_argument(
        "--config",
        type=_non_empty,
        help="YAML template imported for the script workspace",
    )
    _add_browser_options(dev)

    help_parser = command(
        "help",
        help_text="show command, Agent, or Python record()/track() help",
        description=(
            "Show every command, one command guide, or the Agent and Python API guides.\n"
            "Help is read-only and never creates a workspace or starts the Web UI."
        ),
        json_help=None,
        epilog=_example_block(
            program,
            "help",
            "help -a",
            "help exec",
            "help record",
            "help track",
            "help agent",
            "exec --help",
            notes=(
                "'help COMMAND' and 'COMMAND --help' print the same command-specific guide.",
                "Top-level help lists every command; 'help -a' also adds a command-group summary.",
            ),
        ),
    )
    help_parser.add_argument(
        "topic",
        nargs="?",
        metavar="TOPIC",
        choices=(*command_parsers, *_RECORD_HELP_TOPICS, *_TRACK_HELP_TOPICS, *_AGENT_HELP_TOPICS),
        help="command, agent, record or track (Python SDK)",
    )
    help_parser.add_argument(
        "-a", "--all", action="store_true", dest="all_commands",
        help="list every command with a command-group summary",
    )

    return parser, command_parsers


def _run_timed_stop(argv: list[str], program: str, timeout: float) -> int:
    """Supervise Stop separately so the caller can return during a kernel I/O wait."""
    from pyruns.utils.process_utils import hidden_subprocess_kwargs

    package_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    worker = (
        "import sys; sys.path[0] = sys.argv[1]; from pyruns.cli.app import _main; "
        "raise SystemExit(_main(sys.argv[3:], prog=sys.argv[2], _stop_worker=True))"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", worker, package_root, program, *argv],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"}, **hidden_subprocess_kwargs(),
    )
    try:
        out, err = child.communicate(timeout=timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
        try:
            child.kill()
        except OSError:
            pass
        # An uninterruptible kernel wait may keep the helper alive. Its pipes
        # are private so waiting for it cannot hold the calling terminal open.
        if isinstance(exc, KeyboardInterrupt):
            raise
        raise CliError(
            "timed out waiting for Stop. A recorded cancellation may still take effect. Check task status before retrying."
        ) from exc
    if out:
        sys.stdout.write(out.decode("utf-8", errors="replace"))
    if err:
        sys.stderr.write(err.decode("utf-8", errors="replace"))
    return int(child.returncode or 0)


def _main(
    argv: Sequence[str] | None = None, *, prog: str | None = None, _stop_worker: bool = False,
) -> int:
    """Parse and execute one Pyruns command."""

    _configure_output_streams()
    program = prog or (_invoked_program() if argv is None else "pyr")
    parser, command_parsers = build_parser(program)
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    _validate_leading_option_scope(raw_argv, parser, set(command_parsers))
    args, extra = parser.parse_known_args(raw_argv)

    try:
        if extra:
            if args.command == "exec" and extra == ["help"] and args.shell_command is None and not args.stdin:
                command_parsers["exec"].print_help()
                return 0
            message = f"unrecognized arguments: {' '.join(extra)}"
            if args.command == "exec":
                raise CliUsageError(f'{message}\nPass a single quoted command to -c or use --stdin.')
            command_parsers.get(args.command, parser).error(message)
        if args.command == "stop" and args.timeout and not _stop_worker:
            return _run_timed_stop(raw_argv, program, args.timeout)
        directory = os.path.abspath(os.path.expanduser(os.path.expandvars(args.directory)))
        if not os.path.isdir(directory):
            parser.error(f"directory does not exist: {args.directory}")
        os.chdir(directory)

        if args.command is None:
            if args.workspace:
                parser.error("-w/--workspace requires a command")
            parser.print_help()
            return 0

        if args.command == "help":
            if args.workspace:
                command_parsers["help"].error("help does not use -w/--workspace")
            if args.all_commands and args.topic:
                command_parsers["help"].error("--all cannot be combined with COMMAND")
            if args.topic in _TRACK_HELP_TOPICS:
                formatter = _HelpFormatter(program)
                formatter.add_text(
                    "Use track() for curves and record() for final results. Both save data only "
                    "inside a Pyruns task. Save this example as train.py.\n\n"
                    "  import pyruns as pyr\n"
                    "  for step in range(1, 5):\n"
                    "      loss = 1 / step\n"
                    '      pyr.track(step=step, loss=loss, title="Training loss")\n'
                    "      if step % 2 == 0:\n"
                    "          pyr.track(val_step=step, val_loss=2 / step)\n"
                    '  pyr.record("Final loss", loss, final_loss=loss)\n\n'
                    "Run it and inspect run 1. In the UI, open Monitor > Charts.\n"
                    f'  {program} exec -n training -c "python train.py"\n'
                    f"  {program} -w shell show training@1 --json\n"
                    f"  {program} ui shell\n\n"
                    "Each key appends independently. Here validation runs at steps 2 and 4.\n"
                    "  selected_run.track.step       [1, 2, 3, 4]\n"
                    "  selected_run.track.val_step   [2, 4]\n"
                    "  selected_run.track.val_loss   [1.0, 0.5]\n"
                    "  selected_run.record.final_loss  0.25\n\n"
                    "Group metrics for each step. Repeating a step appends it again. Use val_step with "
                    "val_loss for sparse validation. Without a matching step or epoch, charts "
                    "use sample numbers starting at 1. Choose one form per step.\n"
                    "  pyr.track(step=step, loss=loss, acc=acc)\n"
                    '  pyr.track({"train/loss": loss}, step=step)\n\n'
                    'Use title="Loss" for one metric or title={"loss": "Loss", "acc": "Accuracy"} '
                    "for several. The first title per key is saved in selected_run.track_titles. "
                    "Compare runs matches metric keys by default.\n\n"
                    "Already have rows? Use this alternative train.py. Pass a list or iterator "
                    "as the first argument, one dictionary per step. Only title= may follow.\n\n"
                    "  import pyruns as pyr\n"
                    '  rows = [{"step": 1, "loss": 0.8}, {"step": 2, "loss": 0.4}]\n'
                    '  pyr.track(rows, title="Training loss")\n\n'
                    "Each batch is limited to 1,024 rows and 16 MiB. Malformed batches are skipped. "
                    "In a loop, track() batches points automatically. Normal Python exit tries to "
                    "save pending points. A hard kill can lose them.\n\n"
                    "Python and NumPy scalars work. NaN and infinity leave gaps without discarding "
                    "other fields. Check selected_run.metric_warnings and the log. Elapsed time is "
                    "recorded for live points only. In CSV, pair val_step and val_loss by "
                    "sample number within each metric.\n"
                    f"  {program} -w shell export --tracks training@1 -o curves.csv\n\n"
                    "Separate phases explicitly. Seed values do not split curves.\n"
                    '  pyr.track({"A/step": step, "A/loss": loss})\n'
                    "  pyr.record(A_score=score)\n"
                    '  pyr.track({"B/step": step, "B/loss": loss})\n'
                    "  pyr.record(B_score=score)\n"
                    f"For a saved model use A/checkpoint with A/score. See '{program} help record'.\n\n"
                    "With RANK and WORLD_SIZE set for distributed training, only global rank 0 "
                    "records by default. Set PYRUNS_METRIC_RANKS=all to prefix each rank's keys with rankN/."
                )
                print(formatter.format_help(), end="")
            elif args.topic in _AGENT_HELP_TOPICS:
                formatter = _HelpFormatter(program)
                formatter.add_text(_agent_help_text(program))
                print(formatter.format_help(), end="")
            elif args.topic in _RECORD_HELP_TOPICS:
                from inspect import getdoc

                from pyruns import record

                formatter = _HelpFormatter(program)
                formatter.add_text(getdoc(record))
                formatter.add_text(
                    "Run example.py and read the results:\n"
                    f'  {program} exec -n example -c "python example.py"\n'
                    f"  {program} -w shell show example@1\n"
                    f"  {program} -w shell show example@1 --json\n\n"
                    "In JSON, notes includes My notes and Script records across runs. "
                    "selected_run.record contains this run's summary. Repeating a field replaces its value "
                    "within the run. Use record() for key parameters and results. "
                    f"Compare two runs with '{program} -w shell diff example@1 candidate@1 --results'. "
                    f"Use '{program} help track' for curves.\n\n"
                    "Use A_score and B_score for separate summaries. To link a saved model "
                    "to its score, give all fields the same prefix in one call. "
                    "This example saves a file in <task>/artifacts/runN.\n\n"
                    "  from pathlib import Path\n"
                    "  import pyruns as pyr\n"
                    '  model = Path(pyr.artifact_dir()) / "A.json"\n'
                    "  model.write_text('{\"weight\": 0.5}', encoding=\"utf-8\")\n"
                    '  pyr.record({"A/checkpoint": model, "A/step": 4, "A/score": 0.75})\n\n'
                    "selected_run.record keeps A/score. selected_run.checkpoints[0].metrics "
                    "contains step and score at save time. A_score stays separate. "
                    "Recording the same checkpoint key and path again updates that snapshot. "
                    "Guard model writes yourself in distributed jobs. Check selected_run.metric_warnings. "
                    "Python and NumPy scalars work. NaN and infinity become null."
                )
                print(formatter.format_help(), end="")
            elif args.topic:
                command_parsers[args.topic].print_help()
            elif args.all_commands:
                full_parser, _ = build_parser(program, show_all_commands=True)
                full_parser.print_help()
            else:
                parser.print_help()
            return 0

        context = CliContext(
            directory=directory,
            workspace=args.workspace,
            json_output=bool(args.json_output),
            debug=bool(args.debug),
            program=parser.prog,
        )

        if args.handler == "doctor":
            from pyruns.cli.doctor import cmd_doctor

            return cmd_doctor(context)

        from pyruns.cli.commands import dispatch

        return int(dispatch(context, args) or 0)
    except BrokenPipeError:
        raise
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        if isinstance(exc, CliError):
            if isinstance(exc, CliUsageError):
                handler = str(getattr(args, "handler", "") or "")
                command_parsers.get(handler, parser).print_usage(sys.stderr)
            print(f"{parser.prog}: error: {exc}", file=sys.stderr)
            return exc.exit_code
        if bool(getattr(args, "debug", False)):
            raise
        print(f"{parser.prog}: internal error: {exc}", file=sys.stderr)
        print("Run again with --debug to show the traceback.", file=sys.stderr)
        return 1


def _silence_broken_pipe() -> None:
    """Prevent a second BrokenPipeError while Python flushes stdout at exit."""

    try:
        stdout_fd = sys.stdout.fileno()
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
    except (AttributeError, OSError, ValueError):
        return
    try:
        os.dup2(devnull_fd, stdout_fd)
    except OSError:
        pass
    finally:
        os.close(devnull_fd)


def main(argv: Sequence[str] | None = None, *, prog: str | None = None) -> int:
    """Parse and execute one Pyruns command without leaking pipe tracebacks."""

    try:
        from pyruns.update_release import current_release_root, launch_cli_release, selected_release

        release_root = current_release_root()
        if release_root is not None or (argv is None and prog is None):
            _, release = selected_release(__version__)
            if release is not None and release != release_root:
                return launch_cli_release(release, prog or _invoked_program(), list(sys.argv[1:] if argv is None else argv))
        return _main(argv, prog=prog)
    except BrokenPipeError:
        _silence_broken_pipe()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
