"""Run a single task as a subprocess and persist its lifecycle."""

from __future__ import annotations

import atexit
import codecs
import hashlib
import json
import math
import os
import re
import shutil
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from typing import Any, Callable, Dict, List, NoReturn, Optional, Tuple

from omegaconf import DictConfig, ListConfig

from pyruns._config import (
    CONFIG_FILENAME,
    DEFAULT_RUNNER_HEARTBEAT_SECONDS,
    DEFAULT_RUNNER_LEASE_SECONDS,
    DEFAULT_ROOT_NAME,
    ENV_KEY_CLI_TERMINAL_RUNTIME,
    ENV_KEY_CONDA_ENV,
    ENV_KEY_CONDA_EXE,
    ENV_KEY_CONFIG,
    ENV_KEY_METRIC_SPOOL,
    ENV_KEY_METRIC_TASK_DIR,
    ENV_KEY_PYTHON_EXECUTABLE,
    ENV_KEY_RUN_INDEX,
    ENV_KEY_RUN_ATTEMPT_ID,
    ERROR_LOG_FILENAME,
    RECORDS_KEY,
    SCRIPT_INFO_FILENAME,
    SHELL_CONFIG_FILENAME,
    SHELL_WORKSPACE_NAME,
    TASK_KIND_CONFIG,
    TASK_KIND_SHELL,
    TRACKS_KEY,
)
from pyruns.core.gpu_scheduler import CUDA_VISIBLE_DEVICES, PYRUNS_ASSIGNED_GPUS
from pyruns.core.run_environment import collect_run_environment
from pyruns.core.run_inputs import materialize_config_run_input, save_run_input
from pyruns.utils import get_logger, get_now_str
from pyruns.utils.events import log_emitter
from pyruns.utils.info_io import (
    existing_workspace_script,
    ensure_run_slot,
    load_script_info,
    load_task_metadata,
    prepare_task_log_path,
    task_attempt_matches,
    update_task_metadata,
)
from pyruns.utils.log_io import RunLogMirror, nfs_log_spool_directories, normalize_log_newlines
from pyruns.utils.metric_values import MetricDiagnostics
from pyruns.utils.run_result import compact_run_result, write_run_result
from pyruns.utils.runner_device import record_runner_device
from pyruns.utils.process_utils import (
    get_process_create_time,
    hidden_subprocess_kwargs,
    kill_process,
)
from pyruns.utils.shell_runtime import (
    get_shell_runtime_for_task,
    quote_windows_cmd_argument,
    _is_windows_wsl_bash_executable,
    _windows_posix_script_arg,
)
from pyruns.utils.settings import load_settings
from pyruns.utils.env_utils import normalize_environment
from pyruns.utils.temp_paths import create_inherited_temp_dir
from pyruns.utils.task_files import (
    normalize_task_kind,
    read_task_payload_text,
    resolve_task_config_file,
    resolve_task_payload_path,
)
from pyruns.utils.terminal_capture import _SgrOutputFilter, spawn_terminal_process

logger = get_logger(__name__)
_ISOLATED_IMPORT_ROOT_LOCK = threading.Lock()
_ISOLATED_IMPORT_ROOT_CACHE: Dict[tuple[str, str | None], str] = {}
_SITE_GUARD_ROOT_CACHE: Dict[str, str] = {}
_PRIVATE_RUNTIME_ROOTS: set[str] = set()
_PRIVATE_RUNTIME_ROOT_OWNER_PID = os.getpid()
_SOURCE_STATE_GIT_TIMEOUT_SEC = 1.0
_SOURCE_STATE_FINAL_WAIT_SEC = 5.0
_SOURCE_STATE_DIGEST_LEN = 12
_SOURCE_OUTPUT_SPOOL_MAX_BYTES = 1024 * 1024
_OUTPUT_READER_DRAIN_TIMEOUT_SEC = 5.0
_CUDA_OOM_MARKERS = (
    "cuda out of memory",
    "torch.cuda.outofmemoryerror",
    "cublas_status_alloc_failed",
)
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _lifecycle_banner(phase: str, name: str, timestamp: str) -> str:
    """Build a more visible lifecycle banner for task start/finish logs."""

    title = phase.upper()
    return (
        f"[PYRUNS] {'=' * 20} {title} {'=' * 20}\n"
        f"[PYRUNS] Task {name} {phase.lower()}ed at {timestamp}\n"
        f"[PYRUNS] {'=' * (42 + len(title))}\n"
    )


def _detect_cuda_oom_text(text: str) -> bool:
    """Return whether a log/error snippet looks like a CUDA OOM failure."""

    lowered = str(text or "").lower()
    return any(marker in lowered for marker in _CUDA_OOM_MARKERS)


def _gpu_assignment_log(
    env: Dict[str, str],
    *,
    run_index: int | None = None,
) -> str:
    """Build run-log lines describing the GPU assignment used by a task."""

    assigned = str(env.get(PYRUNS_ASSIGNED_GPUS, "") or "").strip()
    cuda_visible = str(env.get(CUDA_VISIBLE_DEVICES, "") or "").strip()
    if not assigned and not cuda_visible:
        return ""

    gpu_label = assigned or cuda_visible
    lines = [
        f"[PYRUNS] {'-' * 20} GPU CONTEXT {'-' * 20}",
        f"[PYRUNS] GPU assignment: {gpu_label}",
    ]
    if run_index is not None:
        lines.append(f"[PYRUNS] Run #{run_index} uses GPU(s): {gpu_label}")
        lines.append(f"[PYRUNS] Run log: run{run_index}.log")
    if assigned:
        lines.append(f"[PYRUNS] PYRUNS_ASSIGNED_GPUS={assigned}")
    if cuda_visible:
        lines.append(f"[PYRUNS] CUDA_VISIBLE_DEVICES={cuda_visible}")
    lines.append(f"[PYRUNS] {'-' * 53}")
    return "\n".join(lines) + "\n"


def _read_log_tail_text(log_path: str, max_bytes: int = 64 * 1024) -> str:
    """Read a bounded log suffix for failure classification."""

    try:
        with open(log_path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            return handle.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _gpu_failure_detail_lines(env: Dict[str, str]) -> List[str]:
    """Return GPU details that are useful in failure summaries."""

    details: List[str] = []
    assigned = str(env.get(PYRUNS_ASSIGNED_GPUS, "") or "").strip()
    cuda_visible = str(env.get(CUDA_VISIBLE_DEVICES, "") or "").strip()
    if assigned:
        details.append(f"assigned_gpus={assigned}")
    if cuda_visible:
        details.append(f"cuda_visible_devices={cuda_visible}")
    return details


def _append_run_log_text(log_path: str, text: str, *, clean_boundary: bool = False) -> str:
    payload = text
    if clean_boundary and text:
        try:
            if os.path.getsize(log_path) > 0:
                with open(log_path, "rb") as handle:
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":
                        payload = "\n" + text
        except OSError:
            pass

    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(payload)
    return payload


def _text_log_write_size(text: str) -> int:
    """Count UTF-8 bytes after text-mode newline conversion on this platform."""
    return len(text.replace("\n", os.linesep).encode("utf-8"))


def _prepend_pythonpath(env: Dict[str, str], path: str) -> None:
    """Ensure child scripts can import the same pyruns package as the parent."""

    if not path or not os.path.isdir(path):
        return

    existing = str(env.get("PYTHONPATH", "") or "")
    entries = [entry for entry in existing.split(os.pathsep) if entry]
    normalized_entries = {
        os.path.normcase(os.path.abspath(entry))
        for entry in entries
    }
    normalized_path = os.path.normcase(os.path.abspath(path))
    if normalized_path in normalized_entries:
        return

    env["PYTHONPATH"] = path if not existing else f"{path}{os.pathsep}{existing}"


def _copy_ignore(_: str, names: List[str]) -> set[str]:
    return {
        name
        for name in names
        if name == "__pycache__" or name == ".pytest_cache" or name.endswith(".pyc")
    }


def _copy_dist_info(package_parent: str, import_root: str) -> None:
    try:
        entries = os.listdir(package_parent)
    except OSError:
        return
    for name in entries:
        lower_name = name.lower()
        if not lower_name.startswith("pyruns-") or not lower_name.endswith(".dist-info"):
            continue
        source = os.path.join(package_parent, name)
        target = os.path.join(import_root, name)
        if not os.path.isdir(source) or os.path.exists(target):
            continue
        try:
            shutil.copytree(source, target, ignore=_copy_ignore)
        except OSError:
            logger.debug("Skipping pyruns dist-info copy for %s", source, exc_info=True)


def _new_private_runtime_root(prefix: str, directory: str | None = None) -> str:
    """Create an unpredictable process-private directory for executable support code."""

    # Runtime import guards and sitecustomize copies may contain executable
    # support code, so keep this directory private to the current process.
    root = tempfile.mkdtemp(prefix=prefix, dir=directory)
    # A few managed Windows/OneDrive profiles create the private root but
    # reject child directories.  Probe before copying support code and fall
    # back to a uniquely named ordinary directory only in that environment.
    probe = os.path.join(root, ".pyruns-write-probe")
    try:
        os.mkdir(probe)
        os.rmdir(probe)
    except OSError:
        shutil.rmtree(root, ignore_errors=True)
        if os.name != "nt":
            raise
        root = str(create_inherited_temp_dir(prefix, parent=directory))
    try:
        if os.name != "nt":
            os.chmod(root, 0o700)
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise
    _PRIVATE_RUNTIME_ROOTS.add(root)
    return root


def _cleanup_private_runtime_roots() -> None:
    """Remove only temporary roots created by this process, never inherited fork state."""

    if os.getpid() != _PRIVATE_RUNTIME_ROOT_OWNER_PID:
        return
    with _ISOLATED_IMPORT_ROOT_LOCK:
        roots = list(_PRIVATE_RUNTIME_ROOTS)
        _PRIVATE_RUNTIME_ROOTS.clear()
    for root in roots:
        shutil.rmtree(root, ignore_errors=True)


atexit.register(_cleanup_private_runtime_roots)


def _pyruns_package_fingerprint(package_dir: str) -> str:
    """Fingerprint Python-loadable package files while ignoring bulky static assets."""

    package_dir = os.path.abspath(package_dir)
    hasher = hashlib.sha1(package_dir.encode("utf-8"))
    suffixes = (".py", ".pyw", ".pyi", ".pyd", ".so", ".dll", ".dylib")
    ignored_dirs = {"__pycache__", ".pytest_cache", "static"}
    try:
        walker = os.walk(package_dir)
        for dirpath, dirnames, filenames in walker:
            dirnames[:] = sorted(name for name in dirnames if name not in ignored_dirs)
            for filename in sorted(filenames):
                if not filename.endswith(suffixes):
                    continue
                path = os.path.join(dirpath, filename)
                relative_path = os.path.relpath(path, package_dir).replace(os.sep, "/")
                try:
                    stat_result = os.stat(path)
                except OSError:
                    hasher.update(f"{relative_path}:missing".encode("utf-8"))
                    continue
                hasher.update(
                    f"{relative_path}:{stat_result.st_mtime_ns}:{stat_result.st_size}".encode("utf-8")
                )
    except OSError:
        hasher.update(b":walk-error")
    return hasher.hexdigest()


def _isolated_pyruns_import_root(package_dir: str, directory: str | None = None) -> str:
    """Expose only the current pyruns package, not its parent import root."""

    package_dir = os.path.abspath(package_dir)
    package_parent = os.path.dirname(package_dir)
    cache_key = (_pyruns_package_fingerprint(package_dir), directory)

    with _ISOLATED_IMPORT_ROOT_LOCK:
        cached_root = _ISOLATED_IMPORT_ROOT_CACHE.get(cache_key)
        if cached_root and os.path.isdir(os.path.join(cached_root, "pyruns")):
            return cached_root
        import_root = _new_private_runtime_root("pyruns-import-", directory)
        target_package = os.path.join(import_root, "pyruns")
        try:
            shutil.copytree(package_dir, target_package, ignore=_copy_ignore)
            _copy_dist_info(package_parent, import_root)
        except Exception as exc:
            _PRIVATE_RUNTIME_ROOTS.discard(import_root)
            shutil.rmtree(import_root, ignore_errors=True)
            raise RuntimeError("Unable to isolate the current pyruns package for child tasks.") from exc
        _ISOLATED_IMPORT_ROOT_CACHE[cache_key] = import_root
    return import_root


def _sitecustomize_guard_content(import_root: str) -> str:
    return f"""# Auto-generated by pyruns. Route pyruns imports to the server package before user scripts run.
import importlib.machinery
import importlib.util
import os
import sys

_PYRUNS_IMPORT_ROOT = {import_root!r}
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_THIS_FILE = os.path.abspath(__file__)


def _norm(path):
    try:
        value = path or os.getcwd()
        return os.path.normcase(os.path.abspath(value))
    except Exception:
        return os.path.normcase(str(path or ""))


class _PyrunsImportGuard:
    _pyruns_import_root = _PYRUNS_IMPORT_ROOT

    def find_spec(self, fullname, path=None, target=None):
        if fullname != "pyruns":
            return None
        if not _PYRUNS_IMPORT_ROOT or not os.path.isdir(_PYRUNS_IMPORT_ROOT):
            return None
        return importlib.machinery.PathFinder.find_spec(fullname, [_PYRUNS_IMPORT_ROOT])


def _install_pyruns_guard():
    if not _PYRUNS_IMPORT_ROOT or not os.path.isdir(_PYRUNS_IMPORT_ROOT):
        return
    for finder in sys.meta_path:
        if getattr(finder, "_pyruns_import_root", None) == _PYRUNS_IMPORT_ROOT:
            return
    sys.meta_path.insert(0, _PyrunsImportGuard())


def _chain_user_sitecustomize():
    for entry in list(sys.path):
        if _norm(entry) == _norm(_THIS_DIR):
            continue
        try:
            spec = importlib.machinery.PathFinder.find_spec("sitecustomize", [entry or os.getcwd()])
        except Exception:
            continue
        if not spec or not spec.loader or not spec.origin:
            continue
        if _norm(spec.origin) == _norm(_THIS_FILE):
            continue
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        break


_install_pyruns_guard()
_chain_user_sitecustomize()
"""


def _pyruns_sitecustomize_guard_root(import_root: str) -> str:
    """Create a startup guard that preloads pyruns before project-local shadows."""

    import_root = os.path.abspath(import_root)
    content = _sitecustomize_guard_content(import_root)

    with _ISOLATED_IMPORT_ROOT_LOCK:
        cached_root = _SITE_GUARD_ROOT_CACHE.get(import_root)
        if cached_root:
            cached_path = os.path.join(cached_root, "sitecustomize.py")
            try:
                with open(cached_path, "r", encoding="utf-8") as handle:
                    if handle.read() == content:
                        return cached_root
            except OSError:
                pass
        guard_root = _new_private_runtime_root("pyruns-guard-", os.path.dirname(import_root))
        guard_path = os.path.join(guard_root, "sitecustomize.py")
        try:
            with open(guard_path, "x", encoding="utf-8") as handle:
                handle.write(content)
        except OSError as exc:
            _PRIVATE_RUNTIME_ROOTS.discard(guard_root)
            shutil.rmtree(guard_root, ignore_errors=True)
            raise RuntimeError("Unable to prepare pyruns import guard for child tasks.") from exc
        _SITE_GUARD_ROOT_CACHE[import_root] = guard_root
    return guard_root


def _runtime_import_paths(nfs_workspace: bool) -> tuple[str, str]:
    package_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))

    def prepare(directory: str | None) -> tuple[str, str]:
        root = _isolated_pyruns_import_root(package_dir, directory)
        return root, _pyruns_sitecustomize_guard_root(root)

    if not nfs_workspace:
        return prepare(None)
    # These files contain executable Python. Use the process's temp location,
    # separately from the log-data directory supplied by a shared workspace.
    try:
        if tempfile.gettempdir() != os.getcwd():
            return prepare(None)
    except (OSError, RuntimeError) as exc:
        logger.warning("Could not prepare the runner SDK in the system temp directory: %s", exc)
    return prepare("/dev/shm")


def _is_windows() -> bool:
    return os.name == "nt"


def _popen_process_group_kwargs() -> Dict[str, Any]:
    """Return platform process options for managed task execution."""

    if _is_windows():
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def _path_env_key(env: Dict[str, str]) -> str:
    """Return the existing PATH key while preserving platform spelling."""

    for key in ("PATH", "Path", "path"):
        if key in env:
            return key
    for key in env:
        if key.upper() == "PATH":
            return key
    return "PATH"


def _prepend_path_entries(env: Dict[str, str], paths: List[str]) -> None:
    """Move valid path entries to the front of PATH without duplicates."""

    key = _path_env_key(env)
    existing = str(env.get(key, "") or "")
    entries = [entry for entry in existing.split(os.pathsep) if entry]
    normalized_front: set[str] = set()
    front: List[str] = []
    for path in paths:
        if not path or not os.path.isdir(path):
            continue
        normalized = os.path.normcase(os.path.abspath(path))
        if normalized in normalized_front:
            continue
        normalized_front.add(normalized)
        front.append(path)

    if not front:
        return

    retained: List[str] = []
    seen = set(normalized_front)
    for entry in entries:
        normalized = os.path.normcase(os.path.abspath(entry))
        if normalized in seen:
            continue
        seen.add(normalized)
        retained.append(entry)

    env[key] = os.pathsep.join(front + retained)
    for duplicate_key in list(env):
        if duplicate_key != key and duplicate_key.upper() == "PATH":
            env.pop(duplicate_key, None)


def _prepend_current_python_to_path(env: Dict[str, str]) -> None:
    """Make shell tasks resolve ``python`` to the interpreter running pyruns."""

    executable_dir = os.path.dirname(sys.executable)
    candidates = [executable_dir]
    if _is_windows():
        candidates.append(os.path.join(executable_dir, "Scripts"))
    _prepend_path_entries(env, candidates)


def _python_runtime_settings_root(task_dir: str | None = None) -> str | None:
    if not task_dir:
        return None
    return os.path.dirname(os.path.dirname(os.path.abspath(task_dir)))


def _clean_runtime_value(value: Any) -> str:
    return str(value or "").strip()


def _cli_terminal_runtime_enabled() -> bool:
    return str(os.getenv(ENV_KEY_CLI_TERMINAL_RUNTIME, "")).strip().lower() in {"1", "true", "yes", "on"}


def _resolve_executable_path(candidate: str) -> str:
    raw = os.path.expanduser(os.path.expandvars(_clean_runtime_value(candidate)))
    if not raw:
        return ""
    if os.path.isabs(raw) or os.path.dirname(raw):
        return os.path.abspath(raw) if os.path.exists(raw) else ""
    resolved = shutil.which(raw)
    return os.path.abspath(resolved) if resolved else ""


def _runtime_from_values(
    *,
    python_executable: Any = None,
    conda_env: Any = None,
    conda_executable: Any = None,
    source: str,
) -> Dict[str, str] | None:
    python_raw = _clean_runtime_value(python_executable)
    conda_raw = _clean_runtime_value(conda_env)
    conda_exe_raw = _clean_runtime_value(conda_executable) or "conda"

    if python_raw:
        resolved_python = _resolve_executable_path(python_raw)
        if not resolved_python:
            raise RuntimeError(f"python_executable is set but not found: {python_raw}")
        return {
            "mode": "python",
            "source": source,
            "python_executable": resolved_python,
        }

    if conda_raw:
        resolved_conda = _resolve_executable_path(conda_exe_raw)
        if not resolved_conda:
            raise RuntimeError(f"conda_env is set but conda_executable was not found: {conda_exe_raw}")
        return {
            "mode": "conda",
            "source": source,
            "conda_env": conda_raw,
            "conda_executable": resolved_conda,
        }

    return None


def _resolve_python_runtime(
    task_dir: str | None = None,
    extra_env: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Resolve the Python runtime used by Python tasks and shell task PATH."""

    extra_env = extra_env or {}
    task_runtime = _runtime_from_values(
        python_executable=extra_env.get(ENV_KEY_PYTHON_EXECUTABLE),
        conda_env=extra_env.get(ENV_KEY_CONDA_ENV),
        conda_executable=extra_env.get(ENV_KEY_CONDA_EXE),
        source="task_env",
    )
    if task_runtime:
        return task_runtime

    if not _cli_terminal_runtime_enabled():
        settings_root = _python_runtime_settings_root(task_dir)
        settings = load_settings(settings_root) if settings_root else load_settings()
        settings_runtime = _runtime_from_values(
            python_executable=settings.get("python_executable"),
            conda_env=settings.get("conda_env"),
            conda_executable=settings.get("conda_executable"),
            source="workspace_settings",
        )
        if settings_runtime:
            return settings_runtime

    process_runtime = _runtime_from_values(
        python_executable=os.getenv(ENV_KEY_PYTHON_EXECUTABLE),
        conda_env=os.getenv(ENV_KEY_CONDA_ENV),
        conda_executable=os.getenv(ENV_KEY_CONDA_EXE) or os.getenv("CONDA_EXE"),
        source="process_env",
    )
    if process_runtime:
        return process_runtime

    return {
        "mode": "follow",
        "source": "pyruns_process",
        "python_executable": sys.executable,
    }


def _load_workspace_global_env(task_dir: str | None = None) -> Dict[str, str]:
    if _cli_terminal_runtime_enabled():
        return {}
    settings_root = _python_runtime_settings_root(task_dir)
    settings = load_settings(settings_root) if settings_root else load_settings()
    raw_env = settings.get("global_env", {})
    if not isinstance(raw_env, dict):
        return {}
    return normalize_environment(raw_env, drop_none_values=True)


def _python_command_prefix(python_runtime: Dict[str, str] | None = None) -> List[str]:
    runtime = python_runtime or {"mode": "follow", "python_executable": sys.executable}
    mode = runtime.get("mode")
    if mode == "python":
        return [runtime["python_executable"]]
    if mode == "conda":
        return [
            runtime["conda_executable"],
            "run",
            "-n",
            runtime["conda_env"],
            "--no-capture-output",
            "python",
        ]
    return [sys.executable]


def _apply_python_runtime_to_shell_command(
    command: List[str],
    python_runtime: Dict[str, str] | None = None,
) -> List[str]:
    runtime = python_runtime or {"mode": "follow"}
    if runtime.get("mode") != "conda":
        return command
    return [
        runtime["conda_executable"],
        "run",
        "-n",
        runtime["conda_env"],
        "--no-capture-output",
        *command,
    ]


def _prepend_runtime_python_to_path(env: Dict[str, str], python_runtime: Dict[str, str] | None = None) -> None:
    runtime = python_runtime or {"mode": "follow", "python_executable": sys.executable}
    mode = runtime.get("mode")
    if mode == "conda":
        env[ENV_KEY_CONDA_ENV] = runtime["conda_env"]
        env[ENV_KEY_CONDA_EXE] = runtime["conda_executable"]
        return

    executable = runtime.get("python_executable") or sys.executable
    executable_dir = os.path.dirname(executable)
    candidates = [executable_dir]
    if _is_windows():
        candidates.append(os.path.join(executable_dir, "Scripts"))
    _prepend_path_entries(env, candidates)
    env[ENV_KEY_PYTHON_EXECUTABLE] = executable


def _prepare_env(
    extra_env: Optional[Dict[str, str]] = None,
    *,
    task_dir: Optional[str] = None,
    task_kind: str = TASK_KIND_CONFIG,
    config_file: str = CONFIG_FILENAME,
    python_runtime: Optional[Dict[str, str]] = None,
    wsl_env_keys: Optional[set[str]] = None,
    nfs_workspace: bool = False,
) -> Dict[str, str]:
    """Build the subprocess environment."""

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    if task_dir and normalize_task_kind(task_kind) == TASK_KIND_CONFIG:
        env[ENV_KEY_CONFIG] = resolve_task_payload_path(
            task_dir,
            config_file or CONFIG_FILENAME,
        )
    else:
        env.pop(ENV_KEY_CONFIG, None)
    workspace_env = _load_workspace_global_env(task_dir)
    task_env = normalize_environment(extra_env) if extra_env else {}
    env.update(workspace_env)
    env.update(task_env)
    # The Web UI bootstrap credential is process-private and must never become
    # part of a user task's environment, including through workspace overrides.
    env.pop("PYRUNS_UI_TOKEN", None)
    _prepend_runtime_python_to_path(env, python_runtime)
    pyruns_import_root, guard_root = _runtime_import_paths(nfs_workspace)
    _prepend_pythonpath(env, pyruns_import_root)
    _prepend_pythonpath(env, guard_root)
    if wsl_env_keys is not None:
        wsl_env_keys.update(
            {
                "PYTHONIOENCODING",
                "PYTHONUTF8",
                "PYTHONUNBUFFERED",
                *workspace_env.keys(),
                *task_env.keys(),
            }
        )
        wsl_env_keys.discard("PYRUNS_UI_TOKEN")
    return env


def _get_log_path(task_dir: str, run_index: int) -> str:
    """Return ``run_logs/runN.log`` and create the directory when needed."""

    return prepare_task_log_path(task_dir, f"run{run_index}.log")


def _open_log_mirror(
    directories: tuple[str, ...], task_dir: str, name: str, run_index: int, attempt_id: str | None,
    emit: Callable[[str, int, int], None],
) -> RunLogMirror | None:
    original_task = os.lstat(task_dir)

    def destination() -> str:
        if not os.path.samestat(original_task, os.lstat(task_dir)) or not task_attempt_matches(
            load_task_metadata(task_dir, raise_error=True), attempt_id, run_index=run_index,
        ):
            raise ValueError(f"Task changed before publishing its log: {task_dir}")
        return _get_log_path(task_dir, run_index)

    for directory in directories:
        try:
            return RunLogMirror(directory, name, run_index, destination, emit)
        except OSError as exc:
            logger.warning("Cannot stage run log in %s: %s", directory, exc)
    logger.warning("Writing run output directly to %s", task_dir)
    return None


def _file_sha256(path: str | None) -> str:
    if not path:
        return "none"
    try:
        hasher = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                hasher.update(chunk)
        return hasher.hexdigest()[:_SOURCE_STATE_DIGEST_LEN]
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "error"


def _git_bytes(cwd: str, args: List[str], *, timeout: float = _SOURCE_STATE_GIT_TIMEOUT_SEC) -> bytes | None:
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            **hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _build_git_source_state(cwd: str) -> str:
    git_root_raw = _git_bytes(cwd, ["rev-parse", "--show-toplevel"])
    if not git_root_raw:
        return "git none | unknown"
    git_root = git_root_raw.decode("utf-8", errors="replace").strip()
    head = (_git_bytes(git_root, ["rev-parse", "--short=12", "HEAD"]) or b"").decode(
        "utf-8",
        errors="replace",
    ).strip() or "unknown"

    status_bytes = _git_bytes(git_root, ["status", "--porcelain=v1", "-z", "--untracked-files=normal"])
    if status_bytes is None:
        source_status = "unknown"
    elif status_bytes:
        source_status = "dirty"
    else:
        source_status = "clean"

    return f"git {head} | {source_status}"


def _append_run_slot_value(info: Dict[str, Any], key: str, slot: int, value: Any) -> None:
    values = list(info.get(key, []) or [])
    while len(values) <= slot:
        values.append("")
    values[slot] = value
    info[key] = values


def _set_runner_lease(
    info: Dict[str, Any],
    *,
    runner_id: str,
    runner_host: str,
    lease_seconds: int,
) -> None:
    if not runner_id:
        return
    info["runner_id"] = runner_id
    if runner_host:
        info["runner_host"] = runner_host
    record_runner_device(info)
    now = time.time()
    info["lease_heartbeat"] = now
    extension = now + max(1, int(lease_seconds or DEFAULT_RUNNER_LEASE_SECONDS))
    # A wall-clock correction must not shorten a live owner's lease.  The
    # heartbeat scheduler uses monotonic time, while the shared timestamp is
    # wall-clock based for other processes.  Preserve the later deadline when
    # both clocks disagree, and still let a different runner replace it after
    # ownership has changed.
    try:
        previous = float(info.get("lease_until", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        previous = 0.0
    if not math.isfinite(previous) or previous < 0:
        previous = 0.0
    info["lease_until"] = max(previous, extension)


def _clear_runner_lease(info: Dict[str, Any], runner_id: str) -> None:
    if runner_id and info.get("runner_id") not in {None, "", runner_id}:
        return
    for key in (
        "runner_id",
        "runner_host",
        "runner_device",
        "lease_heartbeat",
        "lease_until",
        "_scheduled_env",
        "_gpu_assignment",
        "_gpu_wait_override",
    ):
        info.pop(key, None)


def _build_run_source_state(
    *,
    task_dir: str,
    script_path: str | None,
    workdir: str | None,
) -> str:
    script_abs = os.path.abspath(script_path) if script_path and os.path.exists(script_path) else None
    git_cwd = script_abs and os.path.dirname(script_abs)
    if not git_cwd and workdir and os.path.isdir(workdir):
        git_cwd = workdir

    git_state = _build_git_source_state(git_cwd) if git_cwd else "git none | unknown"
    return " ".join(
        [
            git_state,
            f"| script {_file_sha256(script_abs)}",
        ]
    )


def _persist_run_source_state(
    *,
    task_dir: str,
    task_name: str,
    run_index: int,
    source_state: str,
    expected_attempt_id: str | None = None,
    append_log: Callable[[str], None] | None = None,
    skip_log: Callable[[], bool] | None = None,
) -> None:
    if not source_state:
        return

    def _apply(info: Dict[str, Any]) -> None:
        if not task_attempt_matches(info, expected_attempt_id, run_index=run_index):
            return
        slot = ensure_run_slot(info, run_index)
        _append_run_slot_value(info, "source_states", slot, source_state)

    try:
        info = update_task_metadata(task_dir, _apply)
        if not task_attempt_matches(info, expected_attempt_id, run_index=run_index):
            return
        if skip_log is not None and skip_log():
            return
        # Publication may retry the edit. Append the log exactly once after it commits.
        line = f"[PYRUNS] Source {source_state}\n"
        if append_log is not None:
            append_log(line)
            return
        log_path = _get_log_path(task_dir, run_index)
        payload = _append_run_log_text(log_path, line, clean_boundary=True)
        log_emitter.emit(
            task_name, payload.replace("\n", "\r\n"), offset=os.path.getsize(log_path),
            byte_length=_text_log_write_size(payload),
            log_file_name=os.path.basename(log_path), task_dir=task_dir,
        )
    except Exception as exc:
        logger.debug("Failed to persist source state for %s: %s", task_name, exc)


def _resolve_shell_executable(task_dir: str | None = None) -> str:
    """Resolve the shell executable used for shell tasks."""
    runtime = get_shell_runtime_for_task(task_dir)
    shell_path = str(runtime.get("executable", "") or "").strip()
    if shell_path and bool(runtime.get("available", False)):
        return shell_path

    if runtime.get("mode") == "custom":
        raise RuntimeError(
            "shell_mode=custom requires a valid shell_executable in "
            "_pyruns_settings.yaml before running shell tasks."
        )

    raise RuntimeError(
        "Unable to resolve the current terminal shell for shell tasks. "
        "Run pyr from the shell you want to follow, or switch to "
        "shell_mode=custom in _pyruns_settings.yaml."
    )


def _is_posix_shell_executable(shell_path: str) -> bool:
    """Return True when the resolved shell should execute the script directly."""

    name = _shell_executable_name(shell_path)
    return name in {"bash", "bash.exe", "sh", "sh.exe", "zsh", "zsh.exe", "fish", "fish.exe"}


def _is_powershell_executable(shell_path: str) -> bool:
    """Return True when the resolved shell uses PowerShell script semantics."""

    name = _shell_executable_name(shell_path)
    return "powershell" in name or name.startswith("pwsh")


def _shell_executable_name(shell_path: str) -> str:
    normalized = str(shell_path or "").replace("\\", "/").rstrip("/")
    return normalized.rsplit("/", 1)[-1].lower()


def _read_shell_script_body(task_dir: str, script_path: str) -> str:
    """Read the stored shell script and strip any shebang for native wrappers."""

    body = read_task_payload_text(task_dir, script_path).replace("\r\n", "\n").replace("\r", "\n")

    if body.startswith("#!"):
        _, _, remainder = body.partition("\n")
        body = remainder
    return body.lstrip("\r\n")


def _powershell_utf8_preamble() -> str:
    """Force PowerShell wrapper I/O through UTF-8 for stable log capture."""

    return "\n".join(
        [
            "$__pyrunsUtf8 = [System.Text.UTF8Encoding]::new($false)",
            "[Console]::InputEncoding = $__pyrunsUtf8",
            "[Console]::OutputEncoding = $__pyrunsUtf8",
            "$OutputEncoding = $__pyrunsUtf8",
        ]
    )


def _write_temp_shell_wrapper(
    *,
    suffix: str,
    content: str,
    encoding: str,
    newline: str,
    directory: str | None = None,
) -> str:
    """Write one temporary wrapper file and return its path."""

    if directory:
        os.makedirs(directory, exist_ok=True)
    fd, wrapper_path = tempfile.mkstemp(prefix=".pyruns-shell-", suffix=suffix, dir=directory)
    os.close(fd)
    with open(wrapper_path, "w", encoding=encoding, newline=newline) as handle:
        handle.write(content)
    return wrapper_path


def _normalize_execution_path(path: str) -> str:
    expanded = os.path.abspath(os.path.expanduser(os.path.expandvars(str(path))))
    return os.path.realpath(expanded).replace("\\", "/")


def _resolve_shell_workdir(task_dir: str) -> str:
    """Return the project directory where shell payloads should execute."""

    workspace_dir = os.path.dirname(os.path.dirname(task_dir))
    script_info_path = os.path.join(workspace_dir, SCRIPT_INFO_FILENAME)
    try:
        info = load_script_info(workspace_dir)
        project_root = str(info.get("project_root", "") or "").strip()
        if project_root:
            resolved = _normalize_execution_path(project_root)
            if os.path.isdir(resolved):
                return resolved
    except Exception as exc:
        logger.warning("Failed to read shell workspace project root from %s: %s", script_info_path, exc)

    parent_root = os.path.dirname(workspace_dir)
    if os.path.basename(workspace_dir) == SHELL_WORKSPACE_NAME and os.path.basename(parent_root) == DEFAULT_ROOT_NAME:
        project_root = _normalize_execution_path(os.path.dirname(parent_root))
        if os.path.isdir(project_root):
            return project_root

    return task_dir


def _materialize_windows_shell_wrapper(
    task_dir: str,
    script_path: str,
    shell_path: str,
) -> Tuple[List[str], str, List[str]]:
    """Create a native Windows wrapper script around the stored shell task body."""

    if _shell_executable_name(shell_path) in {"wsl", "wsl.exe"}:
        return [
            shell_path,
            "--exec",
            "/bin/bash",
            _windows_posix_script_arg(shell_path, script_path),
        ], task_dir, []
    if _is_posix_shell_executable(shell_path):
        return [shell_path, _windows_posix_script_arg(shell_path, script_path)], task_dir, []

    script_body = _read_shell_script_body(task_dir, script_path)
    if _is_powershell_executable(shell_path):
        wrapper_body = "\n".join(
            [
                _powershell_utf8_preamble(),
                "$global:LASTEXITCODE = 0",
                script_body.rstrip() or "exit 0",
                "$__pyrunsSucceeded = $?",
                "$__pyrunsExitCode = $LASTEXITCODE",
                "if (-not $__pyrunsSucceeded) {",
                "    if ($__pyrunsExitCode -ne 0) { exit $__pyrunsExitCode }",
                "    exit 1",
                "}",
            ]
        )
        wrapper_path = _write_temp_shell_wrapper(
            suffix=".ps1",
            content=wrapper_body,
            encoding="utf-8-sig",
            newline="\r\n",
            directory=task_dir,
        )
        return [
            shell_path,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            wrapper_path,
        ], task_dir, [wrapper_path]

    wrapper_lines = [
        "@echo off",
        "setlocal DisableDelayedExpansion",
        "chcp 65001 >nul",
        script_body.rstrip() or "exit /b 0",
    ]
    wrapper_path = _write_temp_shell_wrapper(
        suffix=".cmd",
        content="\r\n".join(wrapper_lines) + "\r\n",
        encoding="utf-8",
        newline="\r\n",
        directory=task_dir,
    )
    return [shell_path, "/d", "/c", wrapper_path], task_dir, [wrapper_path]


def _materialize_windows_command_file(
    command: List[str],
    task_dir: str,
) -> Tuple[List[str], List[str]] | None:
    """Wrap a persisted ``cmd.exe /c FILE`` argv without reparsing its arguments."""

    if len(command) < 6 or _shell_executable_name(command[0]) not in {"cmd", "cmd.exe"}:
        return None
    if str(command[4]).lower() != "/c":
        return None
    script_path = str(command[5])
    if os.path.splitext(script_path)[1].lower() not in {".cmd", ".bat"}:
        return None

    values = [script_path, *(str(value) for value in command[6:])]
    if any("\r" in value or "\n" in value for value in values):
        raise RuntimeError("cmd script arguments cannot contain newlines")

    def _quote(value: str) -> str:
        return quote_windows_cmd_argument(value)

    wrapper_lines = [
        "@echo off",
        "setlocal DisableDelayedExpansion",
        "chcp 65001 >nul",
        # Do not use CALL here. CALL reparses the command and expands literal
        # percent-delimited values such as %PATH% a second time. Transferring
        # directly to the target batch file preserves argv and its exit code.
        " ".join(_quote(value) for value in values),
    ]
    wrapper_path = _write_temp_shell_wrapper(
        suffix=".cmd",
        content="\r\n".join(wrapper_lines) + "\r\n",
        encoding="utf-8",
        newline="\r\n",
        directory=task_dir,
    )
    # ``cmd /s /c`` strips the quotes around a command path and then splits a
    # wrapper path containing spaces. The generated wrapper already controls
    # quoting, so /s is unnecessary and unsafe here.
    command_prefix = [
        str(part)
        for part in command[:5]
        if str(part).lower() != "/s"
    ]
    return [*command_prefix, wrapper_path], [wrapper_path]


def _build_shell_command(
    task_dir: str,
    config_file: str,
    shell_executable: str | None = None,
) -> Tuple[List[str], str, List[str]]:
    script_path = resolve_task_payload_path(
        task_dir,
        config_file or SHELL_CONFIG_FILENAME,
    )
    if not os.path.exists(script_path):
        raise FileNotFoundError(script_path)
    shell_path = str(shell_executable or '').strip()
    if shell_path:
        resolved = shutil.which(shell_path) or (shell_path if os.path.isfile(shell_path) else '')
        if not resolved:
            raise RuntimeError(f'Stored shell executable is unavailable: {shell_path}')
        shell_path = resolved
    else:
        shell_path = _resolve_shell_executable(task_dir)
    workdir = _resolve_shell_workdir(task_dir)
    if _is_windows():
        command, _, cleanup_paths = _materialize_windows_shell_wrapper(task_dir, script_path, shell_path)
        return command, workdir, cleanup_paths
    return [shell_path, script_path], workdir, []


def _spawn_captured_process(
    command: List[str],
    *,
    workdir: str | None,
    env: Dict[str, str],
    preserve_terminal_output: bool = False,
) -> Any:
    """Spawn through a PTY for shell colors, with a redirected fallback."""

    if preserve_terminal_output:
        try:
            return spawn_terminal_process(command, cwd=workdir, env=env)
        except Exception as exc:
            logger.warning(
                "Terminal capture unavailable; falling back to redirected output: %s",
                exc,
            )

    return subprocess.Popen(
        command,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=workdir,
        env=env,
        **_popen_process_group_kwargs(),
    )


def _augment_wsl_env(command: List[str] | str, env: Dict[str, str], task_env_keys: set[str]) -> None:
    if isinstance(command, str):
        return
    if not any(
        _is_windows_wsl_bash_executable(str(part))
        or _shell_executable_name(str(part)) in {'wsl', 'wsl.exe'}
        for part in command
    ):
        return

    entries = [entry for entry in str(env.get("WSLENV", "") or "").split(":") if entry]
    for index, entry in enumerate(entries):
        base, separator, flags = entry.partition("/")
        if base in (ENV_KEY_CONFIG, ENV_KEY_METRIC_TASK_DIR) and "p" not in flags:
            flags = f"{flags}p"
            entries[index] = f"{base}/{flags}" if separator or flags else base
    known = {entry.split("/", 1)[0] for entry in entries}
    for key in (ENV_KEY_CONFIG, ENV_KEY_METRIC_TASK_DIR):
        if key in env and key not in known:
            entries.append(f"{key}/p")
            known.add(key)
    for key in sorted(str(item) for item in task_env_keys):
        if key in known or key not in env or not _ENV_NAME_RE.match(key):
            continue
        entries.append(key)
        known.add(key)
    if entries:
        env["WSLENV"] = ":".join(entries)


def _build_command(
    meta_cmd,
    script_path,
    meta_workdir,
    config,
    *,
    task_kind: str = TASK_KIND_CONFIG,
    task_dir: str | None = None,
    config_file: str = CONFIG_FILENAME,
    python_runtime: Optional[Dict[str, str]] = None,
    shell_executable: str | None = None,
) -> Tuple[Any, Optional[str], List[str]]:
    """Build the subprocess command list from task metadata + payload."""

    normalized_kind = normalize_task_kind(task_kind)
    if normalized_kind == TASK_KIND_SHELL:
        if not task_dir:
            raise RuntimeError("Shell task execution requires a task directory")
        if isinstance(meta_cmd, list) and meta_cmd:
            command = [str(part) for part in meta_cmd]
            workdir = meta_workdir or _resolve_shell_workdir(task_dir)
            if _is_windows():
                materialized = _materialize_windows_command_file(command, task_dir)
                if materialized is not None:
                    command, cleanup_paths = materialized
                    command = _apply_python_runtime_to_shell_command(command, python_runtime)
                    return command, workdir, cleanup_paths
            return _apply_python_runtime_to_shell_command(command, python_runtime), workdir, []
        command, workdir, cleanup_paths = _build_shell_command(
            task_dir,
            config_file or SHELL_CONFIG_FILENAME,
            shell_executable=shell_executable,
        )
        workdir = meta_workdir or workdir
        return _apply_python_runtime_to_shell_command(command, python_runtime), workdir, cleanup_paths

    command = meta_cmd or config.get("command")
    workdir = meta_workdir

    if not command and script_path:
        cmd_list: List[str] = [*_python_command_prefix(python_runtime), script_path]

        from pyruns.utils.parse_utils import detect_config_source_fast, extract_argparse_params

        config_source, _ = detect_config_source_fast(script_path)

        if config_source == "argparse":
            positional_order: List[str] = []
            ap_params: Dict[str, Dict[str, Any]] = {}
            try:
                ap_params = extract_argparse_params(script_path)
                for dest, info in ap_params.items():
                    raw_name = info.get("name", "")
                    if isinstance(raw_name, (list, tuple)):
                        raw_name = raw_name[0] if raw_name else ""
                    if not raw_name:
                        flags = info.get("flags")
                        if isinstance(flags, (list, tuple)) and flags:
                            raw_name = flags[0]
                    if not str(raw_name).startswith("-"):
                        positional_order.append(dest)
            except Exception:
                pass

            def _option_flag_for_key(key: str) -> str:
                info = ap_params.get(key, {}) if isinstance(ap_params, dict) else {}
                flags = info.get("flags")
                if not isinstance(flags, (list, tuple)):
                    raw_name = info.get("name")
                    flags = [raw_name] if raw_name else []
                normalized_flags = [str(flag) for flag in flags if str(flag).startswith("-")]
                long_flags = [flag for flag in normalized_flags if flag.startswith("--")]
                if long_flags:
                    return long_flags[0]
                if normalized_flags:
                    return normalized_flags[0]
                return f"--{key}"

            def _uses_builtin_bool_type(info: Dict[str, Any]) -> bool:
                type_name = str(info.get("type", "") or "")
                return type_name == "bool" or type_name.endswith(".bool")

            def _argument_text(info: Dict[str, Any], value: Any, *, label: str) -> str:
                if not _uses_builtin_bool_type(info):
                    return str(value)
                if not isinstance(value, bool):
                    raise RuntimeError(
                        f"argparse type bool for {label} cannot represent configured "
                        f"value {value!r}"
                    )
                # argparse's bool converter treats every non-empty string as True.
                return "1" if value else ""

            def _append_option(key: str, value: Any) -> None:
                info = ap_params.get(key, {}) if isinstance(ap_params, dict) else {}
                action = str(info.get("action", "") or "")
                nargs = info.get("nargs")
                flag = _option_flag_for_key(key)
                default = info.get("default")

                def _cannot_represent() -> NoReturn:
                    raise RuntimeError(
                        f"argparse action {action or 'store'} for {flag} cannot represent "
                        f"configured value {value!r}; use a compatible argparse action or a shell task."
                    )

                def _appended_values() -> List[Any]:
                    if not isinstance(value, (list, tuple, ListConfig)):
                        _cannot_represent()
                    desired = list(value)
                    if default is None:
                        if not desired:
                            _cannot_represent()
                        baseline: List[Any] = []
                    elif isinstance(default, (list, tuple, ListConfig)):
                        baseline = list(default)
                    else:
                        _cannot_represent()
                    if desired[:len(baseline)] != baseline:
                        _cannot_represent()
                    return desired[len(baseline) :]

                def _text(item: Any) -> str:
                    return _argument_text(info, item, label=flag)

                def _negative_bool_flag(raw_flag: str) -> str | None:
                    if raw_flag.startswith("--"):
                        return f"--no-{raw_flag[2:]}"
                    return None

                if action == "store_const":
                    if value == default:
                        return
                    if value == info.get("const"):
                        cmd_list.append(flag)
                        return
                    _cannot_represent()

                if action == "append_const":
                    if value == default:
                        return
                    additions = _appended_values()
                    if any(item != info.get("const") for item in additions):
                        _cannot_represent()
                    cmd_list.extend([flag] * len(additions))
                    return

                if action == "count":
                    if value == default:
                        return
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        _cannot_represent()
                    if default is None:
                        if not isinstance(value, int) or value == 0:
                            _cannot_represent()
                        repeat = value
                    else:
                        if isinstance(default, bool) or type(value) is not type(default):
                            _cannot_represent()
                        repeat_delta = value - default
                        if isinstance(repeat_delta, int):
                            repeat = repeat_delta
                        elif isinstance(repeat_delta, float) and repeat_delta.is_integer():
                            repeat = int(repeat_delta)
                        else:
                            _cannot_represent()
                    if repeat < 0:
                        _cannot_represent()
                    cmd_list.extend([flag] * repeat)
                    return

                if action.endswith("BooleanOptionalAction") and value == default:
                    return

                if isinstance(value, bool):
                    if action.endswith("BooleanOptionalAction"):
                        if value == default:
                            return
                        selected_flag = flag if value else _negative_bool_flag(flag)
                        if selected_flag is None:
                            _cannot_represent()
                        cmd_list.append(selected_flag)
                    elif action == "store_false":
                        if value == default:
                            return
                        if value is False:
                            cmd_list.append(flag)
                        else:
                            _cannot_represent()
                    elif action == "store_true":
                        if value == default:
                            return
                        if value is True:
                            cmd_list.append(flag)
                        else:
                            _cannot_represent()
                    elif key in ap_params:
                        if value == default:
                            return
                        if not _uses_builtin_bool_type(info):
                            _cannot_represent()
                        cmd_list.append(flag)
                        cmd_list.append(_text(value))
                    elif value:
                        cmd_list.append(flag)
                    return

                if action.endswith("BooleanOptionalAction") or action in {"store_false", "store_true"}:
                    _cannot_represent()

                if action == "append" and value == default:
                    return

                if isinstance(value, (list, tuple, ListConfig)):
                    if action == "append":
                        for item in _appended_values():
                            cmd_list.append(flag)
                            if isinstance(item, (list, tuple, ListConfig)) and nargs not in (None, ""):
                                cmd_list.extend(_text(part) for part in item)
                            else:
                                cmd_list.append(_text(item))
                    elif nargs not in (None, ""):
                        cmd_list.append(flag)
                        cmd_list.extend(_text(item) for item in value)
                    else:
                        for item in value:
                            cmd_list.append(flag)
                            cmd_list.append(_text(item))
                    return

                if value is not None:
                    cmd_list.append(flag)
                    cmd_list.append(_text(value))

            for key in positional_order:
                if key in config and config[key] is not None:
                    value = config[key]
                    info = ap_params.get(key, {}) if isinstance(ap_params, dict) else {}
                    if isinstance(value, (list, ListConfig)):
                        for item in value:
                            cmd_list.append(_argument_text(info, item, label=key))
                    else:
                        cmd_list.append(_argument_text(info, value, label=key))

            for key, value in config.items():
                if key in positional_order:
                    continue
                _append_option(key, value)
        elif config_source == "hydra":
            raise RuntimeError(
                "Hydra script detected. Use a shell workspace/task to launch it explicitly."
            )
        elif config_source == "unknown":
            raise RuntimeError(
                "Unable to detect script configuration style safely. Use a shell workspace/task, "
                "or integrate via argparse / pyruns.load()."
            )

        command = cmd_list
        if not workdir:
            workdir = os.path.dirname(script_path)

    return command, workdir, []


def _append_error_summary(
    task_dir: str,
    *,
    run_index: int,
    title: str,
    detail_lines: List[str],
    traceback_text: str = "",
    expected_attempt_id: str | None = None,
) -> None:
    """Append one failure/error summary block into ``error.log``."""

    traceback_block = (
        f"\nTraceback:\n{traceback_text.rstrip()}\n"
        if traceback_text.strip()
        else ""
    )
    block = (
        f"\n\n{'=' * 70}\n"
        f"[PYRUNS] {title}\n"
        + "\n".join(detail_lines)
        + traceback_block
        + f"\n{'=' * 70}\n"
    )
    def _write() -> None:
        err_log_path = prepare_task_log_path(task_dir, ERROR_LOG_FILENAME)
        with open(err_log_path, "a", encoding="utf-8") as handle:
            handle.write(block)

    if expected_attempt_id is None:
        _write()
        return
    try:
        info = load_task_metadata(task_dir, raise_error=True)
        if task_attempt_matches(info, expected_attempt_id, run_index=run_index):
            _write()
    except FileNotFoundError:
        return


def _read_pending_stop_summary(
    task_dir: str, run_index: int, *, expected_attempt_id: str | None = None,
) -> Dict[str, Any] | None:
    """Read a cancellation marker; consume it with the terminal state write."""

    current = load_task_metadata(task_dir)
    if not task_attempt_matches(current, expected_attempt_id):
        return None
    raw_current = current.get("_pending_stop_summary") if isinstance(current, dict) else None
    if not isinstance(raw_current, dict):
        return None
    try:
        raw_index = int(raw_current.get("run_index", 0) or 0)
    except (TypeError, ValueError):
        return None
    if raw_index != int(run_index):
        return None

    return dict(raw_current)


def _terminate_started_process(
    proc: Any,
    *,
    expected_create_time: float | None,
    task_name: str,
    run_index: int,
) -> bool:
    """Kill a child process that survived an internal worker failure."""

    if proc is None:
        return False
    try:
        if proc.poll() is not None:
            return False
        if expected_create_time is None:
            logger.warning(
                "Terminating child process for %s run #%d through its owned Popen handle "
                "because the OS creation time is unavailable",
                task_name,
                run_index,
            )
        terminated = kill_process(
            int(proc.pid),
            expected_create_time=expected_create_time,
        )
        if not terminated:
            return False
        try:
            proc.wait(timeout=1)
        except Exception:
            pass
        return proc.poll() is not None
    except Exception as exc:
        logger.warning("Failed to terminate child process for %s run #%d: %s", task_name, run_index, exc)
        return False


def run_task_worker(
    task_dir: str,
    name: str,
    created_at: str,
    config: Dict[str, Any] | DictConfig,
    env_vars: Optional[Dict[str, str]] = None,
    run_index: int = 1,
    runner_id: str = "",
    runner_host: str = "",
    lease_seconds: int = DEFAULT_RUNNER_LEASE_SECONDS,
    attempt_id: str | None = None,
) -> Dict[str, Any]:
    """Worker function executed in a separate thread/process."""

    logger.info("Task %s starting  run=#%d", name, run_index)

    log_path = _get_log_path(task_dir, run_index)
    task_meta = load_task_metadata(task_dir)
    task_kind = normalize_task_kind(task_meta.get("task_kind", task_meta.get("config_mode")))
    command_mode = str(task_meta.get("command_mode", "") or "").lower()
    config_file = resolve_task_config_file(task_meta, task_kind, task_dir)
    script_path = task_meta.get("script")
    meta_cmd = task_meta.get("cmd")
    meta_workdir = task_meta.get("workdir")
    shell_executable = task_meta.get("shell_executable")

    workspace_dir = os.path.dirname(os.path.dirname(task_dir))
    if task_kind == TASK_KIND_CONFIG:
        try:
            s_info = load_script_info(workspace_dir)
            info_script = existing_workspace_script(workspace_dir, str(s_info.get("script_path") or ""))
            if info_script:
                script_path = info_script
        except Exception as exc:
            logger.warning("Failed to read script_info.json from %s: %s", workspace_dir, exc)

    command = None
    workdir = None
    cleanup_paths: List[str] = []
    proc = None
    output_closed = False
    status = "failed"
    progress = 0.0
    start_str = ""
    end_str = ""
    duration_seconds: float | None = None
    exit_code: int | None = None
    process_started_at: float | None = None
    process_create_time: float | None = None
    stop_summary: Dict[str, Any] | None = None
    heartbeat_stop = threading.Event()
    heartbeat_thread: threading.Thread | None = None
    source_state_ready = threading.Event()
    source_state_thread: threading.Thread | None = None
    reader_thread: threading.Thread | None = None
    source_output_flush_lock = threading.Lock()
    source_output_flush: Callable[[], None] | None = None
    output_capture_errors: List[Exception] = []
    output_detached = threading.Event()
    output_lock = threading.Lock()
    terminal_recorded = False
    started_state_applied = True
    mirrored_log: RunLogMirror | None = None
    metric_spool_dir: str | None = None
    diagnostics = MetricDiagnostics()

    def _finish_metrics() -> None:
        nonlocal metric_spool_dir
        if metric_spool_dir is None:
            return
        directory, metric_spool_dir = metric_spool_dir, None
        try:
            from pyruns.utils.metric_spool import finish_run_metrics

            if not finish_run_metrics(directory):
                diagnostics.kinds.add("storage")
        except Exception as exc:
            diagnostics.kinds.add("storage")
            logger.warning("Could not recover local metrics in %s: %s", directory, exc)

    def _owns_current_run(info: Dict[str, Any]) -> bool:
        if not task_attempt_matches(info, attempt_id):
            return False
        if not runner_id:
            return True
        try:
            current_run_index = int(info.get("run_index", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            return False
        return (
            str(info.get("runner_id", "") or "") == runner_id
            and current_run_index == int(run_index)
        )

    def _emit_mirrored_log(text: str, offset: int, byte_length: int) -> None:
        log_emitter.emit(
            name, normalize_log_newlines(text), offset=offset, byte_length=byte_length,
            log_file_name=os.path.basename(log_path), task_dir=task_dir,
        )

    def _append_owned_run_log(text: str, *, clean_boundary: bool = False) -> None:
        """Append lifecycle output for this run's immutable log slot."""
        if mirrored_log is not None:
            with output_lock:
                _append_run_log_text(mirrored_log.path, text, clean_boundary=clean_boundary)
                mirrored_log.notify()
            return
        try:
            info = load_task_metadata(task_dir, raise_error=True)
            if not task_attempt_matches(info, attempt_id, run_index=run_index):
                return
            current_log_path = _get_log_path(task_dir, run_index)
            payload = _append_run_log_text(current_log_path, text, clean_boundary=clean_boundary)
            offset = os.path.getsize(current_log_path)
        except FileNotFoundError:
            return
        log_emitter.emit(
            name, payload.replace("\n", "\r\n"), offset=offset,
            byte_length=_text_log_write_size(payload),
            log_file_name=os.path.basename(current_log_path), task_dir=task_dir,
        )

    def _refresh_runner_lease() -> None:
        if not runner_id:
            return

        def _apply(info: Dict[str, Any]) -> None:
            if not _owns_current_run(info):
                return
            if info.get("status") == "running":
                diagnostics.save(info, run_index)
                if not started_state_applied:
                    _mark_started(info)
                    return
                _set_runner_lease(
                    info,
                    runner_id=runner_id,
                    runner_host=runner_host,
                    lease_seconds=lease_seconds,
                )

        try:
            update_task_metadata(task_dir, _apply)
        except Exception as exc:
            logger.debug("Failed to refresh runner lease for %s: %s", name, exc)

    def _heartbeat_loop() -> None:
        interval = max(1, min(DEFAULT_RUNNER_HEARTBEAT_SECONDS, max(1, int(lease_seconds) // 3)))
        while not heartbeat_stop.wait(interval):
            _refresh_runner_lease()

    def _collect_source_state_async(command: List[str]) -> None:
        try:
            collected = _build_run_source_state(
                task_dir=task_dir,
                script_path=script_path,
                workdir=workdir,
            )
        except Exception as exc:
            logger.debug("Failed to build source state for %s: %s", name, exc)
        else:
            if source_state_ready.is_set():
                return
            _persist_run_source_state(
                task_dir=task_dir,
                task_name=name,
                run_index=run_index,
                source_state=collected,
                expected_attempt_id=attempt_id,
                append_log=(lambda text: _append_owned_run_log(text, clean_boundary=True)) if mirrored_log else None,
                skip_log=source_state_ready.is_set,
            )
        finally:
            source_state_ready.set()
            with source_output_flush_lock:
                if source_output_flush is not None:
                    source_output_flush()

        # GPU inventory may be slow; release live output before collecting it.
        # Keep it in this thread so finalization still saves the run snapshot.
        try:
            assignment = task_meta.get("_gpu_assignment") or {}
            environment = collect_run_environment(
                command, env, workdir,
                assigned_gpu_ids=assignment.get("gpu_ids"),
                conda_env=python_runtime.get("conda_env", "")
                if python_runtime.get("mode") == "conda" else "",
            )

            def _store_environment(info: Dict[str, Any]) -> None:
                if _owns_current_run(info) and info.get("status") == "running":
                    slot = ensure_run_slot(info, run_index)
                    info["run_environments"][slot] = environment

            update_task_metadata(task_dir, _store_environment)
        except Exception as exc:
            logger.debug("Failed to collect run environment for %s: %s", name, exc)

    def _join_source_state() -> None:
        nonlocal source_state_thread
        thread, source_state_thread = source_state_thread, None
        if thread is not None and thread.ident is not None:
            thread.join(timeout=_SOURCE_STATE_FINAL_WAIT_SEC)
        # The reader may have buffered output while waiting for the source header.
        source_state_ready.set()

    def _capture_process_metrics() -> None:
        nonlocal duration_seconds, exit_code
        if process_started_at is not None:
            duration_seconds = round(max(0.0, time.monotonic() - process_started_at), 6)
        raw_returncode = getattr(proc, "returncode", None) if proc is not None else None
        if isinstance(raw_returncode, int):
            exit_code = raw_returncode

    def _store_process_metrics(info: Dict[str, Any], slot: int) -> None:
        info["durations"][slot] = duration_seconds
        info["exit_codes"][slot] = exit_code
        diagnostics.save(info, slot + 1)

    def _store_process_identity(info: Dict[str, Any], slot: int) -> None:
        if proc is None:
            return
        info["pids"][slot] = proc.pid
        create_times = list(info.get("pid_create_times", []) or [])
        while len(create_times) <= slot:
            create_times.append(None)
        create_times[slot] = process_create_time
        info["pid_create_times"] = create_times

    def _commit_terminal_result(updater: Callable[[Dict[str, Any]], None], *, finish_log: str = "") -> None:
        nonlocal terminal_recorded, status, progress
        # This independent atomic receipt survives contention on task_info.json
        # and lets another host finish the same attempt after this runner exits.
        result = {
            "run_index": int(run_index), "runner_id": runner_id,
            "attempt_id": str(attempt_id if attempt_id is not None else task_meta.get("_attempt_id", "") or ""),
            "status": status, "start_time": start_str, "finish_time": end_str,
            "pid": proc.pid if proc is not None else None,
            "pid_create_time": process_create_time,
            "duration_seconds": duration_seconds, "exit_code": exit_code,
        }
        if diagnostics.kinds:
            result["metric_warnings"] = sorted(diagnostics.kinds.copy())
        try:
            write_run_result(task_dir, result)
            terminal_recorded = True
        except (OSError, ValueError) as exc:
            logger.warning("Could not save recovery result for %s: %s", name, exc)
        if finish_log:
            try:
                _append_owned_run_log(finish_log, clean_boundary=True)
            except Exception as exc:
                logger.warning("Could not append finish log for %s: %s", name, exc)
        for retry in range(3):
            try:
                updated = update_task_metadata(task_dir, updater)
                if (
                    updated.get("run_index") == run_index
                    and task_attempt_matches(updated, attempt_id)
                    and updated.get("status") in {"completed", "failed", "cancelled"}
                ):
                    status = updated["status"]
                    progress = updated.get("progress", 0.0)
                    if terminal_recorded:
                        compact_run_result(task_dir, result)
                terminal_recorded = True
                return
            except OSError as exc:
                if retry == 2:
                    if not terminal_recorded:
                        raise
                    logger.warning("Final metadata for %s awaits result recovery: %s", name, exc)
                else:
                    time.sleep(0.05 * (retry + 1))

    def _terminate_and_wait_for_started_process(reason: str) -> tuple[bool, bool]:
        """Do not publish a terminal state while the owned child is alive."""

        nonlocal heartbeat_thread, reader_thread
        terminated = _terminate_started_process(
            proc,
            expected_create_time=process_create_time,
            task_name=name,
            run_index=run_index,
        )
        survived = bool(not terminated and proc is not None and proc.poll() is None)
        if not survived:
            return terminated, False

        def _mark_surviving(info: Dict[str, Any]) -> None:
            if not _owns_current_run(info):
                return
            slot = ensure_run_slot(info, run_index)
            info["status"] = "running"
            info["progress"] = 0.0
            info["run_statuses"][slot] = "running"
            if start_str and not info["start_times"][slot]:
                info["start_times"][slot] = start_str
            _store_process_identity(info, slot)
            _set_runner_lease(
                info,
                runner_id=runner_id,
                runner_host=runner_host,
                lease_seconds=lease_seconds,
            )

        try:
            update_task_metadata(task_dir, _mark_surviving)
        except Exception as state_exc:
            logger.warning("Could not persist surviving process identity for %s: %s", name, state_exc)

        if runner_id and heartbeat_thread is None:
            heartbeat_thread = threading.Thread(target=_heartbeat_loop, daemon=True)
            heartbeat_thread.start()

        if reader_thread is None or not reader_thread.is_alive():
            def _drain_output() -> None:
                stream = getattr(proc, "stdout", None)
                read_chunk = getattr(stream, "read1", None) or getattr(stream, "read", None)
                try:
                    while callable(read_chunk) and read_chunk(65536):
                        pass
                except Exception:
                    pass

            reader_thread = threading.Thread(target=_drain_output, daemon=True)
            reader_thread.start()

        logger.warning(
            "Child process for %s run #%d survived %s; waiting for its real exit",
            name,
            run_index,
            reason,
        )
        try:
            proc.wait()
        except Exception as wait_exc:
            logger.warning("Could not wait directly for surviving process %s: %s", name, wait_exc)
        while proc.poll() is None:
            time.sleep(0.1)
        return False, True

    def _finish_stopped_run(
        summary: Dict[str, Any],
        *,
        process_started: bool,
        process_terminated: bool,
    ) -> Dict[str, Any]:
        nonlocal end_str, progress, status
        status = "cancelled"
        progress = 0.0
        end_str = get_now_str()
        _capture_process_metrics()

        def _mark_stopped(info: Dict[str, Any]) -> None:
            if not _owns_current_run(info):
                return
            slot = ensure_run_slot(info, run_index)
            info["status"] = status
            info["progress"] = progress
            info["run_statuses"][slot] = status
            if start_str and not info["start_times"][slot]:
                info["start_times"][slot] = start_str
            info["finish_times"][slot] = end_str
            _store_process_identity(info, slot)
            _store_process_metrics(info, slot)
            _clear_runner_lease(info, runner_id)
            info.pop("_pending_stop_summary", None)

        _commit_terminal_result(_mark_stopped)

        detail_lines = [f"reason={summary.get('reason', 'stopped')}"]
        detail_lines.extend(list(summary.get("detail_lines", []) or []))
        detail_lines.extend(
            [
                f"process_started={process_started}",
                f"process_terminated={process_terminated}",
                f"command={command!r}",
                f"workdir={workdir!r}",
                f"log={log_path}",
            ]
        )
        _append_error_summary(
            task_dir,
            run_index=run_index,
            title=f"Run #{run_index} {summary.get('event', 'stopped')} at {end_str}",
            detail_lines=detail_lines,
            expected_attempt_id=attempt_id,
        )
        logger.info("Task %s stopped before normal execution  status=%s", name, status)
        return {"status": status, "progress": progress}

    def _tee_output(process: Any) -> None:
        nonlocal source_output_flush
        try:
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            # Apply the terminal log contract even when PTY startup fell
            # back to a hidden pipe (for example, without a Windows console).
            output_filter = (
                _SgrOutputFilter()
                if task_kind == TASK_KIND_SHELL and command_mode == "shell"
                else None
            )
            current_log_path = mirrored_log.path if mirrored_log else _get_log_path(task_dir, run_index)
            with (
                tempfile.SpooledTemporaryFile(
                    max_size=_SOURCE_OUTPUT_SPOOL_MAX_BYTES,
                    mode="w+b",
                    dir=os.path.dirname(current_log_path) if spool_dirs is not None else None,
                ) as pending,
                open(current_log_path, "ab") as handle,
            ):
                def _append_output(text: str) -> None:
                    diagnostics.feed(text)
                    encoded = text.encode("utf-8")
                    if encoded:
                        handle.write(encoded)
                    handle.flush()
                    if mirrored_log is not None:
                        mirrored_log.notify()
                        return
                    normalized = normalize_log_newlines(text)
                    if normalized:
                        log_emitter.emit(
                            name,
                            normalized,
                            offset=handle.tell(),
                            byte_length=len(encoded),
                            log_file_name=os.path.basename(log_path),
                            task_dir=task_dir,
                        )

                def _flush_pending() -> None:
                    if pending.tell() == 0:
                        return
                    pending.seek(0)
                    while header := pending.read(8):
                        size = int.from_bytes(header, "big")
                        _append_output(pending.read(size).decode("utf-8"))
                    pending.seek(0)
                    pending.truncate()

                def _queue_or_append(text: str) -> None:
                    if not text:
                        return
                    with output_lock:
                        if output_detached.is_set():
                            return
                        if mirrored_log is not None or source_state_ready.is_set():
                            _flush_pending()
                            _append_output(text)
                            return
                        encoded = text.encode("utf-8")
                        pending.write(len(encoded).to_bytes(8, "big"))
                        pending.write(encoded)

                def _flush_when_source_ready() -> None:
                    if not source_state_ready.is_set():
                        return
                    with output_lock:
                        if output_detached.is_set():
                            return
                        _flush_pending()

                try:
                    with source_output_flush_lock:
                        source_output_flush = _flush_when_source_ready
                        _flush_when_source_ready()
                    for chunk in iter(lambda: process.stdout.read1(4096), b""):
                        if not chunk:
                            break
                        if output_filter is not None:
                            chunk = output_filter.feed(chunk)
                        _queue_or_append(decoder.decode(chunk))
                    if output_filter is not None:
                        _queue_or_append(decoder.decode(output_filter.finish()))
                    _queue_or_append(decoder.decode(b"", final=True))
                    if mirrored_log is None:
                        source_state_ready.wait()
                        _flush_when_source_ready()
                finally:
                    with source_output_flush_lock:
                        if source_output_flush is _flush_when_source_ready:
                            source_output_flush = None
        except Exception as exc:
            with output_lock:
                if output_detached.is_set():
                    logger.debug("Detached output drain stopped for %s: %s", name, exc)
                    return
                output_capture_errors.append(exc)
            logger.error("Task output capture failed for %s: %s", name, exc)
            try:
                for _chunk in iter(lambda: process.stdout.read1(4096), b""):
                    pass
            except Exception as drain_exc:
                output_capture_errors.append(drain_exc)
                logger.error("Task output drain failed for %s: %s", name, drain_exc)
                _terminate_started_process(
                    process,
                    expected_create_time=process_create_time,
                    task_name=name,
                    run_index=run_index,
                )

    try:
        stop_summary = _read_pending_stop_summary(task_dir, run_index, expected_attempt_id=attempt_id)
        if stop_summary:
            return _finish_stopped_run(
                stop_summary,
                process_started=False,
                process_terminated=False,
            )

        execution_config_file = config_file
        if task_kind == TASK_KIND_CONFIG:
            from pyruns.utils.config_utils import load_config_text

            payload_text, frozen_payload = materialize_config_run_input(task_dir, config_file, config)
            cleanup_paths.append(frozen_payload)
            execution_config_file = os.path.relpath(frozen_payload, task_dir)
            captured_config = load_config_text(payload_text)
            if not isinstance(captured_config, DictConfig):
                raise RuntimeError("Task configuration must be a mapping")
            config = captured_config
        python_runtime = _resolve_python_runtime(task_dir, env_vars)
        command, workdir, command_cleanup_paths = _build_command(
            meta_cmd,
            script_path,
            meta_workdir,
            config,
            task_kind=task_kind,
            task_dir=task_dir,
            config_file=execution_config_file or (
                SHELL_CONFIG_FILENAME if task_kind == TASK_KIND_SHELL else CONFIG_FILENAME
            ),
            python_runtime=python_runtime,
            shell_executable=shell_executable,
        )
        cleanup_paths.extend(command_cleanup_paths)
        logger.debug("Built command: %s  workdir=%s  python_runtime=%s", command, workdir, python_runtime)

        if not command:
            raise NotImplementedError("No command to run (simulation mode not implemented)")

        spool_dirs = nfs_log_spool_directories(log_path, workspace_dir)
        if spool_dirs:
            mirrored_log = _open_log_mirror(spool_dirs, task_dir, name, run_index, attempt_id, _emit_mirrored_log)

        wsl_env_keys: set[str] = set()
        env = _prepare_env(
            env_vars,
            task_dir=task_dir,
            task_kind=task_kind,
            config_file=execution_config_file or CONFIG_FILENAME,
            python_runtime=python_runtime,
            wsl_env_keys=wsl_env_keys,
            nfs_workspace=spool_dirs is not None,
        )
        env[ENV_KEY_RUN_INDEX] = str(run_index)
        env[ENV_KEY_METRIC_TASK_DIR] = os.path.abspath(task_dir)
        env.pop(ENV_KEY_METRIC_SPOOL, None)
        wsl_env_keys.add(ENV_KEY_RUN_INDEX)
        if attempt_id:
            env[ENV_KEY_RUN_ATTEMPT_ID] = attempt_id
            wsl_env_keys.add(ENV_KEY_RUN_ATTEMPT_ID)
        else:
            env.pop(ENV_KEY_RUN_ATTEMPT_ID, None)
        _augment_wsl_env(command, env, wsl_env_keys)

        if workdir and not os.path.isdir(workdir):
            if str(meta_workdir or "").strip():
                raise RuntimeError(f"Stored working directory is unavailable: {meta_workdir}")
            fallback = task_dir if task_kind == TASK_KIND_SHELL else (os.path.dirname(script_path) if script_path else os.getcwd())
            logger.warning(
                "Workdir '%s' is invalid, falling back to '%s'",
                workdir,
                fallback,
            )
            workdir = fallback

        if isinstance(command, str):
            command = shlex.split(command, posix=not _is_windows())

        stop_summary = _read_pending_stop_summary(task_dir, run_index, expected_attempt_id=attempt_id)
        if stop_summary:
            return _finish_stopped_run(
                stop_summary,
                process_started=False,
                process_terminated=False,
            )

        if runner_id and not _owns_current_run(load_task_metadata(task_dir)):
            logger.info(
                "Skip launching %s run #%d because task ownership changed",
                name,
                run_index,
            )
            return {
                "status": "failed",
                "progress": 0.0,
                "error": "task ownership changed before process launch",
            }

        if task_kind == TASK_KIND_CONFIG:
            save_run_input(
                task_dir, run_index,
                {
                    "captured_at": get_now_str(),
                    "task_kind": task_kind,
                    "payload_file": config_file,
                    "payload_text": payload_text,
                    "script": script_path,
                    "command": meta_cmd if meta_cmd else None,
                    "workdir": os.path.abspath(workdir or os.getcwd()),
                    "shell_executable": None,
                    "environment": normalize_environment(env_vars or {}),
                    "launch_argv": command,
                },
                runner_id=runner_id,
                expected_attempt_id=attempt_id,
            )
        if mirrored_log is not None and attempt_id:
            spool_dir = os.path.dirname(mirrored_log.path)
            try:
                metric_spool_dir = tempfile.mkdtemp(prefix="pyruns-metrics-", dir=spool_dir)
            except OSError as exc:
                logger.warning("Could not create a per-run local metric directory: %s", exc)
            env[ENV_KEY_METRIC_SPOOL] = json.dumps(
                [metric_spool_dir or spool_dir, os.path.abspath(task_dir), run_index, attempt_id],
            )
        try:
            proc = _spawn_captured_process(
                command,
                workdir=workdir,
                env=env,
                preserve_terminal_output=(
                    task_kind == TASK_KIND_SHELL and command_mode == "shell"
                ),
            )
        except FileNotFoundError:
            if task_kind != TASK_KIND_SHELL or command_mode != "argv":
                raise
            command, _shell_workdir, shell_cleanup_paths = _build_shell_command(
                task_dir,
                execution_config_file or SHELL_CONFIG_FILENAME,
                shell_executable=shell_executable,
            )
            command = _apply_python_runtime_to_shell_command(command, python_runtime)
            cleanup_paths.extend(shell_cleanup_paths)
            _augment_wsl_env(
                command,
                env,
                wsl_env_keys,
            )
            logger.debug(
                "Direct argv launch failed; retrying through workspace shell: %s",
                command,
            )
            proc = _spawn_captured_process(
                command,
                workdir=workdir,
                env=env,
            )
        process_started_at = time.monotonic()
        process_started_epoch = time.time()
        process_create_time = get_process_create_time(proc.pid)
        launch_command = (
            subprocess.list2cmdline([str(part) for part in command])
            if _is_windows()
            else shlex.join(str(part) for part in command)
        )

        start_str = get_now_str()
        start_log = _lifecycle_banner("start", name, start_str)
        start_payload = start_log + _gpu_assignment_log(env, run_index=run_index)

        def write_start_banner() -> None:
            try:
                if mirrored_log is not None:
                    _append_owned_run_log(start_payload)
                    return
                path = _get_log_path(task_dir, run_index)
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(start_payload)
                log_emitter.emit(
                    name, start_payload.replace("\n", "\r\n"), offset=os.path.getsize(path),
                    byte_length=_text_log_write_size(start_payload),
                    log_file_name=os.path.basename(path), task_dir=task_dir,
                )
            except (OSError, ValueError) as exc:
                # The process is already alive. Let stdout capture proceed even
                # if this diagnostic line could not be saved.
                logger.warning("Could not write start banner for %s: %s", name, exc)

        if mirrored_log is not None:
            # Drain stdout before reading or writing any more shared metadata.
            write_start_banner()
            reader_thread = threading.Thread(target=_tee_output, args=(proc,), daemon=True)
            reader_thread.start()

        stop_summary = _read_pending_stop_summary(task_dir, run_index, expected_attempt_id=attempt_id)
        if stop_summary:
            process_terminated, _survived = _terminate_and_wait_for_started_process("stop request")
            return _finish_stopped_run(
                stop_summary,
                process_started=True,
                process_terminated=process_terminated,
            )

        if mirrored_log is None:
            write_start_banner()

        started_state_applied = False

        def _mark_started(info: Dict[str, Any]) -> None:
            nonlocal started_state_applied
            started_state_applied = False
            if not _owns_current_run(info):
                return
            slot = ensure_run_slot(info, run_index)
            info["status"] = "running"
            info["progress"] = 0.0
            info["run_statuses"][slot] = "running"
            info["start_times"][slot] = start_str
            info["launch_command"] = launch_command
            info["launch_workdir"] = os.path.abspath(workdir or os.getcwd())
            info["launch_started_at"] = process_started_epoch
            info["launch_run_index"] = int(run_index)
            _store_process_identity(info, slot)
            _set_runner_lease(
                info,
                runner_id=runner_id,
                runner_host=runner_host,
                lease_seconds=lease_seconds,
            )
            started_state_applied = True

        try:
            update_task_metadata(task_dir, _mark_started)
        except (OSError, ValueError) as exc:
            # The process is already running. A filesystem failure does not
            # authorize termination, and the heartbeat can still publish its PID.
            logger.warning("Could not publish process identity for %s: %s", name, exc)
            started_state_applied = False
        else:
            if runner_id and not started_state_applied:
                child_process_terminated, _survived = _terminate_and_wait_for_started_process(
                    "task ownership change"
                )
                logger.info(
                    "Stopped %s run #%d because task ownership changed after process launch",
                    name,
                    run_index,
                )
                return {
                    "status": "failed",
                    "progress": 0.0,
                    "error": "task ownership changed after process launch",
                    "child_process_terminated": child_process_terminated,
                }

        capture_source = threading.Thread(
            target=_collect_source_state_async,
            args=(command,),
            daemon=True,
        )
        source_state_thread = capture_source
        capture_source.start()

        if runner_id:
            heartbeat_thread = threading.Thread(target=_heartbeat_loop, daemon=True)
            heartbeat_thread.start()

        if reader_thread is None:
            reader_thread = threading.Thread(target=_tee_output, args=(proc,), daemon=True)
            reader_thread.start()
        ret = proc.wait()
        exit_code = int(ret)
        _capture_process_metrics()
        end_str = get_now_str()
        reader_thread.join(timeout=0.25)
        close_output = getattr(proc, "close_output", None)
        if callable(close_output):
            close_output()
            output_closed = True
        _join_source_state()
        reader_thread.join(timeout=_OUTPUT_READER_DRAIN_TIMEOUT_SEC)
        if reader_thread.is_alive():
            # Descendants may keep stdout open after the tracked process exits.
            # Stop task-log writes at a bounded, atomic point but keep draining.
            if not output_lock.acquire(timeout=_OUTPUT_READER_DRAIN_TIMEOUT_SEC):
                output_capture_errors.append(
                    RuntimeError("output writer did not reach a safe detach point")
                )
            else:
                try:
                    if not output_capture_errors:
                        output_detached.set()
                finally:
                    output_lock.release()
        if output_capture_errors:
            detail = "; ".join(
                f"{type(error).__name__}: {error}"
                for error in output_capture_errors
            )
            raise RuntimeError(f"Task output capture failed: {detail}") from output_capture_errors[0]
        _finish_metrics()
        stop_summary = _read_pending_stop_summary(task_dir, run_index, expected_attempt_id=attempt_id)
        if stop_summary:
            status = "cancelled"
            progress = 0.0
        else:
            status = "completed" if ret == 0 else "failed"
            progress = 1.0 if ret == 0 else 0.0

        finish_log = (
            _lifecycle_banner("finish", name, end_str)
            + f"[PYRUNS] Exit code: {exit_code}\n"
            + f"[PYRUNS] Duration: {duration_seconds:.3f}s\n"
        )
        measured_status, measured_progress, observed_stop = status, progress, stop_summary

        def _mark_finished(info: Dict[str, Any]) -> None:
            nonlocal progress, status, stop_summary
            status, progress, stop_summary = measured_status, measured_progress, observed_stop
            if not _owns_current_run(info):
                return
            raw_stop_summary = info.get("_pending_stop_summary")
            if isinstance(raw_stop_summary, dict):
                try:
                    raw_run_index = int(raw_stop_summary.get("run_index", 0) or 0)
                except (TypeError, ValueError):
                    raw_run_index = 0
                if raw_run_index == int(run_index):
                    stop_summary = dict(raw_stop_summary)
                    info.pop("_pending_stop_summary", None)
                    status = "cancelled"
                    progress = 0.0
            if info.get("cancel_requested_at"):
                status = "cancelled"
                progress = 0.0
            elif status == "completed" and str(info.get("status", "") or "").lower() in {
                "failed",
                "cancelled",
            }:
                status = str(info.get("status", "") or "").lower()
                progress = 0.0
            slot = ensure_run_slot(info, run_index)
            info["status"] = status
            info["progress"] = progress
            info["run_statuses"][slot] = status
            if start_str and not info["start_times"][slot]:
                info["start_times"][slot] = start_str
            info["finish_times"][slot] = end_str
            _store_process_identity(info, slot)
            _store_process_metrics(info, slot)
            if RECORDS_KEY not in info:
                info[RECORDS_KEY] = []
            if TRACKS_KEY not in info:
                info[TRACKS_KEY] = []
            _clear_runner_lease(info, runner_id)

        _commit_terminal_result(_mark_finished, finish_log=finish_log)

        if status == "cancelled":
            final_status_payload = "[PYRUNS] Final status: cancelled\n"
            _append_owned_run_log(final_status_payload)

        if stop_summary:
            detail_lines = [f"reason={stop_summary.get('reason', 'stopped')}"]
            detail_lines.extend(list(stop_summary.get("detail_lines", []) or []))
            detail_lines.extend(
                [
                    f"exit_code={ret}",
                    f"command={command!r}",
                    f"workdir={workdir!r}",
                    f"log={log_path}",
                ]
            )
            _append_error_summary(
                task_dir,
                run_index=run_index,
                title=f"Run #{run_index} {stop_summary.get('event', 'stopped')} at {end_str}",
                detail_lines=detail_lines,
                expected_attempt_id=attempt_id,
            )
        elif status == "failed":
            log_tail = _read_log_tail_text(mirrored_log.path if mirrored_log else log_path)
            failure_reason = "cuda_out_of_memory" if _detect_cuda_oom_text(log_tail) else f"exit_code {ret}"
            detail_lines = [
                f"reason={failure_reason}",
                *_gpu_failure_detail_lines(env),
                f"command={command!r}",
                f"workdir={workdir!r}",
                f"log={log_path}",
            ]
            _append_error_summary(
                task_dir,
                run_index=run_index,
                title=f"Run #{run_index} failed at {end_str}",
                detail_lines=detail_lines,
                expected_attempt_id=attempt_id,
            )

        logger.info("Task %s finished  status=%s", name, status)
        return {
            "status": status,
            "progress": progress,
            "duration_seconds": duration_seconds,
            "exit_code": exit_code,
        }

    except Exception as exc:
        if terminal_recorded:
            logger.warning("Task %s finished with status %s; post-run reporting failed: %s", name, status, exc)
            return {
                "status": status, "progress": progress,
                "duration_seconds": duration_seconds, "exit_code": exit_code,
            }
        traceback_text = traceback.format_exc()
        end_str = get_now_str()
        child_process_terminated, child_process_survived = _terminate_and_wait_for_started_process(
            "internal-error termination"
        )
        close_output = getattr(proc, "close_output", None) if proc is not None else None
        if callable(close_output):
            try:
                close_output()
                output_closed = True
            except Exception as close_exc:
                logger.debug("Failed to close captured output for %s: %s", name, close_exc)
        _capture_process_metrics()
        _join_source_state()
        if reader_thread is not None:
            reader_thread.join(timeout=5)

        status = "failed"
        progress = 0.0

        def _mark_error(info: Dict[str, Any]) -> None:
            nonlocal status
            if not _owns_current_run(info):
                return
            if info.get("cancel_requested_at"):
                status = "cancelled"
            slot = ensure_run_slot(info, run_index)
            info["status"] = status
            info["progress"] = 0.0
            info["run_statuses"][slot] = status
            if start_str and not info["start_times"][slot]:
                info["start_times"][slot] = start_str
            if end_str:
                info["finish_times"][slot] = end_str
            _store_process_identity(info, slot)
            _store_process_metrics(info, slot)
            _clear_runner_lease(info, runner_id)

        _commit_terminal_result(_mark_error)

        detail_lines = [
            f"exception={type(exc).__name__}: {exc}",
            *_gpu_failure_detail_lines(env_vars or {}),
            f"command={command!r}",
            f"workdir={workdir!r}",
            f"task_dir={task_dir!r}",
            f"child_process_terminated={child_process_terminated}",
            f"child_process_survived_termination={child_process_survived}",
        ]
        _append_error_summary(
            task_dir,
            run_index=run_index,
            title=f"Internal error during run #{run_index} at {end_str}",
            detail_lines=detail_lines,
            traceback_text=traceback_text,
            expected_attempt_id=attempt_id,
        )

        block = (
            f"\n[PYRUNS] {'-' * 20} ERROR {'-' * 20}\n"
            f"{traceback_text.rstrip()}\n"
            f"[PYRUNS] {'-' * 47}\n"
        )
        try:
            _append_owned_run_log(block, clean_boundary=True)
        except OSError as log_exc:
            logger.error("Failed to write run log for %s: %s", name, log_exc)
        logger.error("%s", block)
        return {
            "status": status,
            "progress": 0.0,
            "duration_seconds": duration_seconds,
            "exit_code": exit_code,
            "error": str(exc),
        }
    finally:
        if proc is not None and not output_closed:
            close_output = getattr(proc, "close_output", None)
            if callable(close_output):
                try:
                    close_output()
                except Exception as close_exc:
                    logger.debug("Failed to close captured output for %s: %s", name, close_exc)
        _join_source_state()
        heartbeat_stop.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=1)
        _finish_metrics()
        if mirrored_log is not None:
            if reader_thread is not None and reader_thread.is_alive():
                reader_thread.join(timeout=_OUTPUT_READER_DRAIN_TIMEOUT_SEC)
                with output_lock:
                    output_detached.set()
            mirrored_log.finish()
        for cleanup_path in cleanup_paths:
            try:
                if cleanup_path and os.path.exists(cleanup_path):
                    os.remove(cleanup_path)
            except OSError:
                logger.debug("Failed to remove temporary shell wrapper: %s", cleanup_path)

