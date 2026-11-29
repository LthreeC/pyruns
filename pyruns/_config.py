"""
Internal configuration constants for Pyruns.

Changing a constant here should propagate through the core runtime, web API,
CLI helpers, and UI layers.
"""

from __future__ import annotations

import os

# Environment variables
ENV_KEY_ROOT = "__PYRUNS_ROOT__"
ENV_KEY_CONFIG = "__PYRUNS_CONFIG__"
ENV_KEY_SHELL = "PYRUNS_SHELL_EXECUTABLE"
ENV_KEY_RUN_INDEX = "PYRUNS_RUN_INDEX"
ENV_KEY_RUN_ATTEMPT_ID = "PYRUNS_RUN_ATTEMPT_ID"
ENV_KEY_PYTHON_EXECUTABLE = "PYRUNS_PYTHON_EXECUTABLE"
ENV_KEY_CONDA_ENV = "PYRUNS_CONDA_ENV"
ENV_KEY_CONDA_EXE = "PYRUNS_CONDA_EXE"
ENV_KEY_CLI_TERMINAL_RUNTIME = "PYRUNS_CLI_TERMINAL_RUNTIME"
ENV_KEY_CLI_SHELL_EXECUTABLE = "PYRUNS_CLI_SHELL_EXECUTABLE"
ACTIVE_WORKSPACE_FILENAME = ".active_workspace"

# Directory / file names
DEFAULT_ROOT_NAME = "_pyruns_"
SHELL_WORKSPACE_NAME = "_shell_"

ROOT_DIR = os.getenv(ENV_KEY_ROOT, os.path.join(os.getcwd(), DEFAULT_ROOT_NAME))


def ensure_root_dir(root: str | None = None) -> None:
    """Create the root directory on disk if it does not already exist."""

    target = root or ROOT_DIR
    if not os.path.exists(target):
        os.makedirs(target, exist_ok=True)


TASKS_DIR = "tasks"
STAGED_TASK_PREFIX = ".pyruns-task-"

TASK_INFO_FILENAME = "task_info.json"
SCRIPT_INFO_FILENAME = "script_info.json"

CONFIG_FILENAME = "config.yaml"
CONFIG_DEFAULT_FILENAME = "config_default.yaml"
SHELL_CONFIG_FILENAME = "config.sh"
POWERSHELL_CONFIG_FILENAME = "config.ps1"
CMD_CONFIG_FILENAME = "config.cmd"
FISH_CONFIG_FILENAME = "config.fish"
RUN_LOGS_DIR = "run_logs"
ARTIFACTS_DIR = "artifacts"
ERROR_LOG_FILENAME = "error.log"
QUEUE_LOG_FILENAME = "queue.log"
TRASH_DIR = ".trash"
RECORDS_KEY = "records"
TRACKS_KEY = "tracks"
SETTINGS_FILENAME = "_pyruns_settings.yaml"

# Workspace / task kinds
WORKSPACE_KIND_SCRIPT = "script"
WORKSPACE_KIND_SHELL = "shell"
TASK_KIND_PYTHON = "python"
TASK_KIND_CONFIG = TASK_KIND_PYTHON
TASK_KIND_SHELL = "shell"

WORKSPACE_KINDS = (
    WORKSPACE_KIND_SCRIPT,
    WORKSPACE_KIND_SHELL,
)

TASK_KINDS = (
    TASK_KIND_CONFIG,
    TASK_KIND_SHELL,
)

TASK_KIND_TO_CONFIG_FILENAME = {
    TASK_KIND_CONFIG: CONFIG_FILENAME,
    TASK_KIND_SHELL: SHELL_CONFIG_FILENAME,
}

SHELL_KIND_TO_CONFIG_FILENAME = {
    "powershell": POWERSHELL_CONFIG_FILENAME,
    "cmd": CMD_CONFIG_FILENAME,
    "bash": SHELL_CONFIG_FILENAME,
    "sh": SHELL_CONFIG_FILENAME,
    "wsl": SHELL_CONFIG_FILENAME,
    "zsh": SHELL_CONFIG_FILENAME,
    "fish": FISH_CONFIG_FILENAME,
}

SHELL_CONFIG_FILENAMES = (
    SHELL_CONFIG_FILENAME,
    POWERSHELL_CONFIG_FILENAME,
    CMD_CONFIG_FILENAME,
    FISH_CONFIG_FILENAME,
)

# System constraints & defaults
CSV_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"

DEFAULT_UI_PORT = 8099
DEFAULT_HEADER_REFRESH_INTERVAL = 3

DEFAULT_RUNNER_LEASE_SECONDS = 120
DEFAULT_RUNNER_HEARTBEAT_SECONDS = 30

DEFAULT_MONITOR_CHUNK_SIZE = 50000
DEFAULT_MONITOR_SCROLLBACK = 10_000
DEFAULT_MONITOR_LINE_HEIGHT = 1.0
DEFAULT_MONITOR_SIDEBAR_WIDTH_PCT = 15
MAX_MONITOR_CHUNK_SIZE = 4 * 1024 * 1024
MAX_MONITOR_SCROLLBACK = 1_000_000
MAX_MONITOR_LINE_HEIGHT = 2.5
DEFAULT_TASK_SUMMARY_SEARCH_TEXT_CHARS = 50_000
MAX_CONFIG_FILE_BYTES = 4 * 1024 * 1024

# GPU scheduling. This UI/runtime default is usable on common 8-24 GiB cards;
# the CLI ``--gpu-wait`` rule remains explicit and does not use this setting.
DEFAULT_GPU_MIN_FREE_MEMORY_GB = 8.0

DEFAULT_SHELL_MODE = "follow"

# Generator syntax
BATCH_SEPARATOR = "|"
BATCH_ESCAPE = "\\" + BATCH_SEPARATOR
DEFAULT_BATCH_CONFIG_LIMIT = 10_000
