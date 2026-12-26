"""Task-level I/O helpers shared by core, UI, and public APIs."""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import socket
import stat
import tempfile
import threading
import time
from concurrent.futures import CancelledError
from functools import lru_cache
from typing import Any, Callable, Dict, Optional

from pyruns._config import (
    DEFAULT_ROOT_NAME,
    ERROR_LOG_FILENAME,
    MAX_TASK_NOTES_CHARS,
    QUEUE_LOG_FILENAME,
    RUN_LOGS_DIR,
    SCRIPT_INFO_FILENAME,
    STAGED_TASK_PREFIX,
    TASKS_DIR,
    TASK_INFO_FILENAME,
)
from pyruns.utils.file_io import read_bounded_bytes, regular_file_opener
from pyruns.utils.file_boundary import validate_open_file
from pyruns.utils.revision_file import RevisionFile
from pyruns.utils.runner_device import local_runner_device

_TASK_WRITE_TIMEOUT_SEC = 10.0
_REPLACE_RETRY_COUNT = 15
_REPLACE_RETRY_DELAY_SEC = 0.02
_READ_RETRY_COUNT = 5
_READ_RETRY_DELAY_SEC = 0.02
_LOCK_OWNER_HOST = socket.gethostname().lower()
NAMESPACE_OPERATION_KEY = "_namespace_operation"
_GET_FINAL_PATH = getattr(os.path, "_getfinalpathname", None)
MAX_TASK_INFO_BYTES = 16 * 1024 * 1024
MAX_SCRIPT_INFO_BYTES = 1024 * 1024
MAX_RUN_HISTORY_SLOTS = 1_000
_RUN_HISTORY_KEYS = (
    "start_times",
    "finish_times",
    "pids",
    "pid_create_times",
    "run_statuses",
    "run_attempt_ids",
    "durations",
    "exit_codes",
    "source_states",
    "run_environments",
    "records",
    "tracks",
)
_TASK_STATUSES = frozenset({
    "pending",
    "queued",
    "running",
    "completed",
    "failed",
    "cancelled",
})


def normalize_task_status(value: Any) -> Any:
    """Canonicalize known lifecycle states without hiding malformed values."""
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TASK_STATUSES:
            return normalized
    return value


def namespace_operation_is_live(operation: Any, *, local_host: str = _LOCK_OWNER_HOST) -> bool:
    """Check a move owner only in its PID domain; otherwise honor its lease."""
    if not isinstance(operation, dict):
        return False
    try:
        lease_live = float(operation.get("expires_at", 0.0) or 0.0) > time.time()
    except (TypeError, ValueError, OverflowError):
        lease_live = False
    host = str(operation.get("host", "") or "").lower()
    if host != local_host or not operation.get("runner_device") or operation["runner_device"] != local_runner_device():
        # Legacy markers and Windows/WSL peers cannot safely use local PID
        # probes, even if they report the same hostname.
        return lease_live

    from pyruns.utils.process_utils import (
        _PROCESS_CREATE_TIME_TOLERANCE_SEC, get_process_create_time, is_pid_running,
    )

    try:
        pid = int(operation.get("pid", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    if pid <= 0:
        return False
    expected_create_time = operation.get("pid_create_time")
    actual_create_time = get_process_create_time(pid)
    if expected_create_time is not None and actual_create_time is not None:
        try:
            matches = abs(actual_create_time - float(expected_create_time)) <= _PROCESS_CREATE_TIME_TOLERANCE_SEC
        except (TypeError, ValueError, OverflowError):
            matches = False
        if not matches:
            return False
    # A slow move must remain protected while its known local owner is alive.
    # An unavailable create_time does not prove PID reuse. Failed liveness
    # probes can also mean denied access, so retain the lease in that case.
    return is_pid_running(pid) or lease_live


def guard_task_metric_write(
    info: Dict[str, Any], *, run_index: int | None = None, expected_attempt_id: str = "",
) -> None:
    """Reject SDK writes if the task directory or run changed."""
    operation = info.get(NAMESPACE_OPERATION_KEY)
    if isinstance(operation, dict) and namespace_operation_is_live(operation):
        kind = str(operation.get("kind", "move") or "move")
        raise RuntimeError(f"task directory is being prepared for {kind}")
    if expected_attempt_id and (run_index is None or read_run_attempt_id(info, run_index) != expected_attempt_id):
        raise RuntimeError("task run identity changed; SDK data belongs to a different execution")


_metric_producer = threading.local()


def next_metric_position() -> tuple[str, int]:
    """Give each direct writer an ordered receipt, including after fork."""
    from uuid import uuid4

    pid = os.getpid()
    if getattr(_metric_producer, "pid", None) != pid:
        _metric_producer.pid = pid
        _metric_producer.writer = uuid4().hex
        _metric_producer.position = 0
    _metric_producer.position += 1
    return _metric_producer.writer, _metric_producer.position


def metric_position_applied(info: dict, receipt: tuple[str, int]) -> bool:
    writer, position = receipt
    positions = info.get("_metric_positions", info.get("_record_note_positions", {}))
    return position <= positions.get(writer, 0)


def remember_metric_position(info: dict, receipt: tuple[str, int]) -> None:
    writer, position = receipt
    positions = info.setdefault("_metric_positions", info.pop("_record_note_positions", {}))
    positions[writer] = position


RECORD_NOTES_START = "_record_notes_start"


def append_record_note(info: dict, run: int, text: str) -> None:
    notes = info.get("notes") or ""
    entry = ("\n\n" if notes else "") + f"[Run #{run}]\n" + text
    if len(notes) + len(entry) <= MAX_TASK_NOTES_CHARS:
        # The suffix from this offset contains only appends since the last manual edit.
        info.setdefault(RECORD_NOTES_START, len(notes))
        info["notes"] = notes + entry
    else:
        from pyruns import _warn_metric_write_failure

        _warn_metric_write_failure("record(text)", ValueError(f"Notes exceed {MAX_TASK_NOTES_CHARS} characters"))


def _replace_with_retry(src: str, dst: str, move: Callable[[str, str], None] | None = None) -> None:
    replace = move or os.replace
    for attempt in range(_REPLACE_RETRY_COUNT):
        try:
            replace(src, dst)
            return
        except PermissionError:
            if attempt >= _REPLACE_RETRY_COUNT - 1:
                raise
            time.sleep(_REPLACE_RETRY_DELAY_SEC * (attempt + 1))


def _workspace_abspath(path: str) -> str:
    """Preserve literal names in explicitly extended Windows paths."""
    if os.name == "nt":
        value = os.fspath(path)
        if value[:4].replace("/", "\\") == "\\\\?\\":
            return os.path.normpath(value)
    return os.path.abspath(path)


if os.name != "nt":
    _workspace_abspath: Callable[[str], str] = os.path.abspath


def _realpath_anchor(resolved: str) -> str:
    """Remove a Windows prefix only if the plain name still denotes this anchor."""
    if _GET_FINAL_PATH is None or not resolved.startswith("\\\\?\\"):
        return resolved
    plain = "\\\\" + resolved[8:] if resolved[:8].upper() == "\\\\?\\UNC\\" else resolved[4:]
    try:
        if os.path.normcase(_GET_FINAL_PATH(plain)) == os.path.normcase(resolved):
            return plain
    except (OSError, ValueError):
        pass
    return resolved


def _path_is_within(path: str, root: str, *, _resolved_paths: dict[str, str | None] | None = None) -> bool:
    try:
        absolute = _workspace_abspath(path)
        absolute_root = _workspace_abspath(root)
        anchor = _resolved_paths.get(absolute_root) if _resolved_paths is not None else None
        native_paths = False
        if _GET_FINAL_PATH is not None and (anchor is None or anchor.startswith("\\\\?\\")):
            try:
                # Compare existing Windows paths in their native form. realpath
                # otherwise opens each again just to remove the extended prefix.
                # Frozen native anchors can be compared without reopening them.
                resolved_path = _GET_FINAL_PATH(absolute)
                resolved_root = anchor if anchor is not None else _GET_FINAL_PATH(absolute_root)
                native_paths = True
            except (OSError, ValueError):
                # Missing paths need realpath's non-strict naming rules.
                pass
        if not native_paths:
            # Candidates are always fresh. Preserve a frozen anchor even when
            # its ordinary DOS spelling now resolves to a different location.
            resolved_path = os.path.realpath(absolute)
            if anchor is None:
                resolved_root = os.path.realpath(absolute_root)
            elif _GET_FINAL_PATH is None or absolute_root.startswith("\\\\?\\"):
                resolved_root = anchor
            else:
                resolved_root = _realpath_anchor(anchor)
        common = os.path.commonpath([resolved_path, resolved_root])
    except (OSError, ValueError):
        return False
    if os.path.normcase(common) != os.path.normcase(resolved_root):
        return False
    if _resolved_paths is not None:
        for key, resolved in ((absolute_root, resolved_root), (absolute, resolved_path)):
            if key in _resolved_paths and _resolved_paths[key] is None:
                _resolved_paths[key] = resolved
    return True


def _path_is_link_or_reparse(path: str) -> bool:
    """Return whether *path* itself is a symlink, junction, or reparse point."""

    try:
        info = os.lstat(path)
    except OSError:
        return False
    return _stat_is_link_or_reparse(info)


def _stat_is_link_or_reparse(info: os.stat_result | None) -> bool:
    if info is None:
        return False
    attributes = int(getattr(info, "st_file_attributes", 0) or 0)
    reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    return stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag)


def validate_workspace_file(
    path: str,
    workspace_dir: str,
    *,
    label: str,
    _resolved_paths: dict[str, str | None] | None = None,
) -> None:
    """Reject a workspace file that aliases another path or is not a file."""

    absolute = _workspace_abspath(path)
    root = _workspace_abspath(workspace_dir)
    validate_workspace_directory(root)
    try:
        info = os.lstat(absolute)
    except (OSError, ValueError):
        info = None
    if _stat_is_link_or_reparse(info):
        raise ValueError(f"{label} must not be a symlink, junction, or reparse point: {path}")
    if not _path_is_within(absolute, root, _resolved_paths=_resolved_paths):
        raise ValueError(f"{label} resolves outside its workspace boundary: {path}")
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{label} must be a regular file: {path}")


def validate_workspace_directory(workspace_dir: str) -> None:
    """Reject a managed workspace directory redirected through link metadata."""

    absolute = _workspace_abspath(workspace_dir)
    info = _validate_managed_ancestor_chain(absolute)
    if info is None:
        try:
            info = os.lstat(absolute)
        except (OSError, ValueError):
            return
    if _stat_is_link_or_reparse(info):
        raise ValueError(
            "Workspace directory must not be a symlink, junction, "
            f"or reparse point: {workspace_dir}"
        )
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Workspace path must be a directory: {workspace_dir}")


def validate_tasks_root(tasks_dir: str) -> None:
    """Reject a tasks root that can redirect task I/O through a link/reparse point."""

    absolute = _workspace_abspath(tasks_dir)
    try:
        info = os.lstat(absolute)
    except (OSError, ValueError):
        info = None
    if _stat_is_link_or_reparse(info):
        raise ValueError(
            f"Tasks directory must not be a symlink, junction, or reparse point: {tasks_dir}"
        )
    validate_workspace_directory(os.path.dirname(absolute))


def ensure_workspace_tasks_dir(workspace: str) -> str:
    """Open the tasks directory, creating it on first use."""
    tasks_dir = os.path.join(workspace, TASKS_DIR)
    validate_tasks_root(tasks_dir)
    if not os.path.isdir(tasks_dir):
        os.makedirs(tasks_dir, exist_ok=True)
        validate_tasks_root(tasks_dir)
    return tasks_dir


@lru_cache(maxsize=1024)
def _managed_ancestor_paths(absolute: str) -> tuple[str, ...]:
    """Cache only lexical paths; filesystem state must always be checked fresh."""

    ancestors = []
    current = absolute
    while True:
        ancestors.append(current)
        if os.path.normcase(os.path.basename(current)) == os.path.normcase(DEFAULT_ROOT_NAME):
            return tuple(reversed(ancestors))
        parent = os.path.dirname(current)
        if parent == current:
            return ()
        current = parent


def _validate_managed_ancestor_chain(absolute: str) -> os.stat_result | None:
    """Recheck an absolute normalized path and return its fresh leaf metadata."""

    info = None
    for current in _managed_ancestor_paths(absolute):
        try:
            info = os.lstat(current)
        except OSError:
            info = None
        if _stat_is_link_or_reparse(info):
            raise ValueError(
                "Managed workspace path must not contain a symlink, junction, "
                f"or reparse point: {current}"
            )
    return info


def validate_task_directory(task_dir: str, *, _resolved_paths: dict[str, str | None] | None = None) -> None:
    """Reject task paths that can alias another directory through reparse metadata."""

    absolute = _workspace_abspath(task_dir)
    validate_tasks_root(os.path.dirname(absolute))
    try:
        info = os.lstat(absolute)
    except FileNotFoundError:
        return
    if not _path_is_within(absolute, os.path.dirname(absolute), _resolved_paths=_resolved_paths):
        raise ValueError(f"Task directory resolves outside the tasks directory: {task_dir}")
    if _stat_is_link_or_reparse(info):
        raise ValueError(
            f"Task directory must not be a symlink, junction, or reparse point: {task_dir}"
        )


def _task_log_directory(task_dir: str, *, create: bool, _resolved_paths: dict[str, str | None] | None = None) -> str:
    validate_task_directory(task_dir, _resolved_paths=_resolved_paths)
    absolute_task = _workspace_abspath(task_dir)
    log_dir = os.path.join(absolute_task, RUN_LOGS_DIR)
    if os.path.lexists(log_dir):
        if _path_is_link_or_reparse(log_dir):
            raise ValueError(
                "Run logs directory must not be a symlink, junction, "
                f"or reparse point: {log_dir}"
            )
        if not os.path.isdir(log_dir):
            raise ValueError(f"Run logs path must be a directory: {log_dir}")
    elif create:
        os.makedirs(log_dir, exist_ok=True)

    if os.path.lexists(log_dir) and (
        _path_is_link_or_reparse(log_dir)
        or not _path_is_within(log_dir, absolute_task, _resolved_paths=_resolved_paths)
    ):
        raise ValueError(f"Run logs directory resolves outside the task boundary: {log_dir}")
    return log_dir


def _task_log_path(task_dir: str, filename: str, *, create_directory: bool) -> str:
    """Resolve one task log path without following managed links."""

    if not filename or os.path.basename(filename) != filename or filename in {os.curdir, os.pardir}:
        raise ValueError(f"Log filename must be one path component: {filename}")

    log_dir = _task_log_directory(task_dir, create=create_directory)

    log_path = os.path.join(log_dir, filename)
    exists = os.path.lexists(log_path)
    if exists and _path_is_link_or_reparse(log_path):
        raise ValueError(
            "Log file must not be a symlink, junction, "
            f"or reparse point: {log_path}"
        )
    if not _path_is_within(log_path, log_dir):
        raise ValueError(f"Log path resolves outside the run logs directory: {log_path}")
    if exists:
        if not os.path.isfile(log_path):
            raise ValueError(f"Log path must be a regular file: {log_path}")
    return log_path


def validate_task_log_path(task_dir: str, filename: str) -> str:
    """Return a safe task log path without creating its directory."""

    return _task_log_path(task_dir, filename, create_directory=False)


def is_standard_log_name(filename: str) -> bool:
    return filename in {QUEUE_LOG_FILENAME, ERROR_LOG_FILENAME} or re.fullmatch(r"run[0-9]+\.log", filename) is not None


def stat_task_log(task_dir: str, filename: str) -> os.stat_result:
    """Sample a named log without following managed links. No file is opened."""
    if not is_standard_log_name(filename):
        # Older workspaces can contain other run*.log names. Keep the same
        # native path checks as a full read for these non-standard components.
        return os.stat(validate_task_log_path(task_dir, filename))
    absolute = _workspace_abspath(task_dir)
    tasks_dir = os.path.dirname(absolute)
    workspace = os.path.dirname(tasks_dir)
    log_dir = os.path.join(absolute, RUN_LOGS_DIR)
    ancestors = _managed_ancestor_paths(workspace) or (workspace,)
    for directory in (*ancestors, tasks_dir, absolute, log_dir):
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or _stat_is_link_or_reparse(info):
            raise ValueError(f"Invalid managed log directory: {directory}")
    path = os.path.join(log_dir, filename)
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or _stat_is_link_or_reparse(info):
        raise ValueError(f"Invalid managed log file: {path}")
    return info


def stat_task_run_log(task_dir: str, run_index: int) -> os.stat_result | None:
    """Best-effort metadata for the Monitor activity indicator."""
    try:
        return stat_task_log(task_dir, f"run{run_index}.log")
    except (OSError, ValueError):
        return None


def prepare_task_log_path(task_dir: str, filename: str) -> str:
    """Return a safe writable task log path, creating its directory when needed."""

    return _task_log_path(task_dir, filename, create_directory=True)


def _validate_contained_path(
    path: str,
    root: str,
    *,
    label: str,
    _resolved_paths: dict[str, str | None] | None = None,
) -> None:
    if os.path.lexists(path) and not _path_is_within(path, root, _resolved_paths=_resolved_paths):
        raise ValueError(f"{label} resolves outside its workspace boundary: {path}")


def _load_json_object(
    path: str, *, max_bytes: int, label: str, _boundary: str | None = None,
) -> Dict[str, Any]:
    with open(path, "rb", opener=regular_file_opener) as handle:
        if _boundary is not None:
            validate_open_file(handle, path, _boundary)
        raw = read_bounded_bytes(handle, max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"{label} is too large (max {max_bytes} bytes): {path}")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{label} root must be a JSON object: {path}")
    return data


def _normalize_task_metadata(info: Dict[str, Any]) -> Dict[str, Any]:
    if info.get("env") is not None and not isinstance(info["env"], dict):
        raise ValueError("Invalid task environment: expected an object")
    info.pop("id", None)
    for key in ("metric_warnings", "checkpoints", "_track_clocks"):
        if key in info and not isinstance(info[key], dict):
            info.pop(key)
    if info.get("metric_warnings"):
        from pyruns.utils.metric_values import warning_kinds

        info["metric_warnings"] = {
            run: warnings for run, raw in info["metric_warnings"].items() if (warnings := warning_kinds(raw))
        }
    if "status" in info:
        info["status"] = normalize_task_status(info["status"])
    normalize_run_history(info)
    return info


def _task_revision(info_path: str) -> RevisionFile:
    return RevisionFile(info_path, MAX_TASK_INFO_BYTES)


def load_task_metadata(
    task_dir: str,
    raise_error: bool = False,
    *,
    _resolved_paths: dict[str, str | None] | None = None,
) -> Dict[str, Any]:
    """Load task control data without materializing externally stored curves."""
    info_path = os.path.join(task_dir, TASK_INFO_FILENAME)
    try:
        resolved_paths: dict[str, str | None] = {} if _resolved_paths is None else _resolved_paths
        resolved_paths.setdefault(_workspace_abspath(task_dir), None)
        validate_task_directory(task_dir, _resolved_paths=resolved_paths)
        for attempt in range(_READ_RETRY_COUNT):
            try:
                _validate_contained_path(
                    info_path, task_dir, label=TASK_INFO_FILENAME, _resolved_paths=resolved_paths,
                )
                draft = _task_revision(info_path).read_pending()
                if draft is not None:
                    info = json.loads(draft.decode("utf-8"))
                    if not isinstance(info, dict):
                        raise ValueError(f"{TASK_INFO_FILENAME} root must be a JSON object: {info_path}")
                else:
                    info = _load_json_object(
                        info_path,
                        max_bytes=MAX_TASK_INFO_BYTES,
                        label=TASK_INFO_FILENAME,
                        _boundary=resolved_paths[_workspace_abspath(task_dir)],
                    )
                return _normalize_task_metadata(info)
            except FileNotFoundError:
                if raise_error:
                    raise
                return {}
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                if attempt >= _READ_RETRY_COUNT - 1:
                    raise
                time.sleep(_READ_RETRY_DELAY_SEC * (attempt + 1))
    except Exception:
        if raise_error:
            raise
        return {}
    return {}


def load_task_info(task_dir: str, raise_error: bool = False) -> Dict[str, Any]:
    """Load complete task info, including legacy and external track histories."""
    from pyruns.utils.track_store import TRACK_STORE_KEY, MissingTrackGeneration, read_tracks

    info = load_task_metadata(task_dir, raise_error=raise_error)
    if TRACK_STORE_KEY not in info:
        return info
    try:
        attempt = 0
        while True:
            try:
                if TRACK_STORE_KEY in info:
                    info["tracks"] = read_tracks(task_dir, info[TRACK_STORE_KEY], slots=run_slot_count(info))
                return info
            except MissingTrackGeneration:
                # Replacement commits the new generation before switching JSON.
                # A pruned pointer is retried only when metadata actually changed.
                attempt += 1
                latest = load_task_metadata(task_dir, raise_error=True)
                if attempt >= _READ_RETRY_COUNT or latest.get(TRACK_STORE_KEY) == info.get(TRACK_STORE_KEY):
                    raise
                info = latest
    except Exception:
        if raise_error:
            raise
        return {}


def _save_full_task_info_unlocked(info_path: str, task_dir: str, payload: Dict[str, Any]) -> None:
    """Commit a prepared curve generation before switching the atomic pointer."""
    from pyruns.utils.track_store import (
        TRACK_STORE_KEY, new_descriptor, prepare_generation, prune_generations, should_externalize, snapshot_with_times,
    )

    if TRACK_STORE_KEY not in payload and not should_externalize(payload.get("tracks", [])):
        _write_task_info_unlocked(info_path, task_dir, payload)
        return
    descriptor = new_descriptor(payload["tracks"])
    stored = {**payload, "tracks": [{} for _ in payload["tracks"]], TRACK_STORE_KEY: descriptor}
    snapshot = snapshot_with_times(payload["tracks"], stored)
    _serialize_task_info(info_path, stored)
    prepare_generation(task_dir, snapshot, descriptor)
    _write_task_info_unlocked(info_path, task_dir, stored)
    payload[TRACK_STORE_KEY] = descriptor
    try:
        prune_generations(task_dir, descriptor)
    except Exception as exc:
        # Cleanup is not part of the commit. Reporting a committed update as
        # failed could make an SDK retry it and duplicate a metric point.
        logging.getLogger(__name__).debug("Could not prune old track generations: %s", exc)


def _prepare_task_info(info: Dict[str, Any]) -> Dict[str, Any]:
    payload = copy.deepcopy(info)
    payload.pop("id", None)
    normalize_run_history(payload)
    return payload


def save_staged_task_info(task_dir: str, info: Dict[str, Any]) -> None:
    """Save metadata in an unpublished directory owned by its creator."""
    if not os.path.basename(task_dir).startswith(STAGED_TASK_PREFIX):
        raise ValueError("Expected an unpublished task staging directory")
    validate_task_directory(task_dir)
    _save_full_task_info_unlocked(
        os.path.join(task_dir, TASK_INFO_FILENAME), task_dir, _prepare_task_info(info),
    )


def save_task_info(task_dir: str, info: Dict[str, Any]) -> None:
    """Save task_info.json atomically after normalizing run-slot fields."""
    validate_task_directory(task_dir)
    os.makedirs(task_dir, exist_ok=True)
    payload = _prepare_task_info(info)
    def replace(current: Dict[str, Any]) -> None:
        current.clear()
        current.update(payload)

    update_task_info(task_dir, replace, _allow_create=True)


def existing_workspace_script(run_root: str, saved_path: str) -> str:
    """Resolve a saved script after a project is mounted at another path."""
    if not saved_path or os.path.isfile(saved_path):
        return saved_path
    basename = os.path.basename(saved_path.replace("\\", "/"))
    candidate = os.path.join(os.path.dirname(os.path.dirname(run_root)), basename)
    return candidate if os.path.isfile(candidate) else ""


def load_script_info(run_root: str, *, raise_error: bool = False) -> Dict[str, Any]:
    """Load script_info.json from the run root directory."""
    script_info_path = os.path.join(run_root, SCRIPT_INFO_FILENAME)
    try:
        validate_workspace_file(
            script_info_path,
            run_root,
            label=SCRIPT_INFO_FILENAME,
        )
        return _load_json_object(
            script_info_path,
            max_bytes=MAX_SCRIPT_INFO_BYTES,
            label=SCRIPT_INFO_FILENAME,
        )
    except FileNotFoundError:
        return {}
    except Exception as exc:
        if raise_error:
            raise ValueError(f"Could not read {script_info_path}: {exc}") from exc
        return {}


def save_script_info(run_root: str, info: Dict[str, Any]) -> None:
    """Save script_info.json atomically to the run root directory."""
    validate_workspace_directory(run_root)
    os.makedirs(run_root, exist_ok=True)
    validate_workspace_directory(run_root)
    script_info_path = os.path.join(run_root, SCRIPT_INFO_FILENAME)
    validate_workspace_file(
        script_info_path,
        run_root,
        label=SCRIPT_INFO_FILENAME,
    )
    serialized = json.dumps(info, indent=2, ensure_ascii=False, allow_nan=False)
    if len(serialized.encode("utf-8")) > MAX_SCRIPT_INFO_BYTES:
        raise ValueError(
            f"{SCRIPT_INFO_FILENAME} is too large (max {MAX_SCRIPT_INFO_BYTES} bytes): {script_info_path}"
        )
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{SCRIPT_INFO_FILENAME}.",
        suffix=".tmp",
        dir=run_root,
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(serialized)
            f.flush()
            os.fsync(f.fileno())
        validate_workspace_file(
            script_info_path,
            run_root,
            label=SCRIPT_INFO_FILENAME,
        )
        _replace_with_retry(tmp_path, script_info_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def extract_metrics(info: Dict[str, Any]) -> list:
    """Safely extract record rows from task info."""
    return info.get("records", [])


def load_record_data(task_dir: str) -> list:
    """Load record entries from task_info.json."""
    info = load_task_metadata(task_dir)
    return extract_metrics(info)


def update_task_info(
    task_dir: str,
    updater: Callable[[Dict[str, Any]], None],
    *,
    timeout_sec: float = _TASK_WRITE_TIMEOUT_SEC,
    include_tracks: bool = True,
    _allow_create: bool = False,
    _external_track_run: int | None = None,
) -> Dict[str, Any]:
    """Commit only if the input revision is current, reapplying on conflict."""
    from pyruns.utils.track_store import (
        TRACK_STORE_KEY, discard_generation, new_descriptor, prepare_generation, read_tracks, should_externalize,
        snapshot_with_times, valid_times,
    )

    validate_task_directory(task_dir)
    info_path = os.path.join(task_dir, TASK_INFO_FILENAME)
    _validate_contained_path(info_path, task_dir, label=TASK_INFO_FILENAME)
    result: Dict[str, Any] = {}
    retired: dict[str, Any] | None = None
    prepared: list[dict[str, Any]] = []

    def change(raw: bytes | None) -> bytes | None:
        nonlocal result, retired
        if raw is None and not _allow_create:
            raise FileNotFoundError(info_path)
        try:
            info = json.loads(raw.decode("utf-8")) if raw is not None else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            if not _allow_create:
                raise
            info = {}
        if _allow_create and not isinstance(info, dict):
            info = {}
        elif not isinstance(info, dict):
            raise ValueError(f"{TASK_INFO_FILENAME} root must be a JSON object: {info_path}")
        if not _allow_create:
            _normalize_task_metadata(info)
        old_descriptor = copy.deepcopy(info.get(TRACK_STORE_KEY))
        original_tracks = None
        clocks = {}
        if include_tracks and old_descriptor is not None and not _allow_create:
            info["tracks"] = read_tracks(task_dir, old_descriptor, slots=run_slot_count(info), clocks=clocks)
            original_tracks = copy.deepcopy(info["tracks"])
        elif include_tracks and old_descriptor is None and info.get("_track_clocks"):
            original_tracks = copy.deepcopy(info.get("tracks", []))
            clocks = info["_track_clocks"]
        updater(info)
        info.pop("id", None)
        normalize_run_history(info)
        if include_tracks and _allow_create and old_descriptor is not None and info.get(TRACK_STORE_KEY) == old_descriptor:
            # A complete load/save round trip carries the generation pointer, not
            # the (potentially large) external timeline. Read it only on full saves.
            original_tracks = read_tracks(task_dir, old_descriptor, slots=run_slot_count(info), clocks=clocks)
        if clocks and original_tracks is not None:
            # Replacing even a same-length series invalidates its observation times.
            kept = {}
            for i, (before, after) in enumerate(zip(original_tracks, info["tracks"], strict=False), 1):
                times = {k: v for k, v in valid_times(before, clocks.get(str(i))).items() if after.get(k) == before[k]}
                if times:
                    kept[str(i)] = times
            if kept:
                info["_track_clocks"] = kept
            else:
                info.pop("_track_clocks", None)
        result = info
        retired = None
        stored = info
        if old_descriptor is not None and not include_tracks:
            if any(info["tracks"]):
                raise ValueError("Use a full task update when replacing externally stored tracks")
        elif old_descriptor is not None and info["tracks"] == original_tracks:
            info.pop("_track_clocks", None)
            stored = {**info, "tracks": [{} for _ in info["tracks"]]}
        elif old_descriptor is not None or _external_track_run is not None or should_externalize(info["tracks"]):
            descriptor = new_descriptor(info["tracks"])
            if _external_track_run is not None:
                descriptor["max_run_index"] = max(descriptor["max_run_index"], _external_track_run)
            stored = {**info, "tracks": [{} for _ in info["tracks"]], TRACK_STORE_KEY: descriptor}
            snapshot = snapshot_with_times(info["tracks"], stored)
            info.pop("_track_clocks", None)
            _serialize_task_info(info_path, stored)
            prepare_generation(task_dir, snapshot, descriptor)
            prepared.append(descriptor)
            result[TRACK_STORE_KEY] = descriptor
            if not include_tracks:
                result["tracks"] = stored["tracks"]
            retired = old_descriptor
        text = _serialize_task_info(info_path, stored)
        if raw is not None and b"\r\n" in raw:
            text = text.replace("\n", "\r\n")
        return text.encode("utf-8")

    _task_revision(info_path).edit(change, timeout=timeout_sec)
    for descriptor in [*prepared, *([retired] if retired is not None else [])]:
        if descriptor != result.get(TRACK_STORE_KEY):
            try:
                discard_generation(task_dir, descriptor)
            except Exception as exc:
                logging.getLogger(__name__).debug("Could not prune old track generation: %s", exc)
    return result


def update_task_metadata(
    task_dir: str,
    updater: Callable[[Dict[str, Any]], None],
    *,
    timeout_sec: float = _TASK_WRITE_TIMEOUT_SEC,
) -> Dict[str, Any]:
    """Update control fields while preserving an external curve generation."""
    return update_task_info(task_dir, updater, timeout_sec=timeout_sec, include_tracks=False)


def append_task_track(
    task_dir: str, data: Dict[str, Any], *, run_index: int | None = None, expected_attempt_id: str = "",
    receipt: tuple[str, int] | None = None,
    titles: dict[str, str] | None = None,
) -> None:
    """Persist one SDK track update without rewriting a large history."""
    from pyruns.utils.track_store import encode_values

    append_task_track_payloads(
        task_dir, (encode_values(data),), run_index=run_index, expected_attempt_id=expected_attempt_id, receipt=receipt,
        titles=titles,
    )


def append_task_track_payloads(
    task_dir: str,
    payloads: tuple[str, ...],
    *,
    run_index: int | None = None,
    expected_attempt_id: str = "",
    operation_ids: tuple[str, ...] | None = None,
    receipt: tuple[str, int] | None = None,
    titles: dict[str, str] | None = None,
) -> None:
    """Append to the current history, allowing the initial migration to race safely."""
    from pyruns.utils.track_store import (
        MAX_TRACK_TITLES, TRACK_STORE_KEY, MissingTrackGeneration, append_columns, append_points,
    )

    if not payloads:
        return
    if operation_ids is not None and (
        run_index is None or run_index < 1 or not expected_attempt_id or len(operation_ids) != len(payloads)
    ):
        raise ValueError("Replayed metrics require a run identity and an operation ID for every point")
    for attempt in range(_READ_RETRY_COUNT):
        info = load_task_metadata(task_dir, raise_error=True)
        guard_task_metric_write(info, run_index=run_index, expected_attempt_id=expected_attempt_id)
        if receipt is not None and metric_position_applied(info, receipt):
            return  # Already included inline, possibly in a snapshot now held in SQLite.
        target = run_index if run_index is not None else max(1, run_slot_count(info))
        descriptor = info.get(TRACK_STORE_KEY)
        # Titles travel with the batch. A repeated title must not turn each
        # SQLite append into a shared task_info.json rewrite.
        known = info.get("track_titles", {}).get(str(target), {}) if titles else {}
        new_titles = titles and len(known) < MAX_TRACK_TITLES and not titles.keys() <= known.keys()
        if new_titles or descriptor is None or target > min(run_slot_count(info), int(descriptor.get("max_run_index", 0))):
            def change(current: Dict[str, Any]) -> None:
                nonlocal target, descriptor
                guard_task_metric_write(current, run_index=run_index, expected_attempt_id=expected_attempt_id)
                if receipt is not None and metric_position_applied(current, receipt):
                    descriptor = None  # This metadata revision already includes the entire batch.
                    return
                target = run_index if run_index is not None else max(1, run_slot_count(current))
                slot = ensure_run_slot(current, target)
                if titles:
                    labels = current.setdefault("track_titles", {}).setdefault(str(target), {})
                    for key, title in titles.items():
                        if len(labels) < MAX_TRACK_TITLES:
                            labels.setdefault(key, title)
                descriptor = current.get(TRACK_STORE_KEY)
                if descriptor is not None:
                    descriptor["max_run_index"] = max(slot + 1, int(descriptor.get("max_run_index", 0)))
                    return
                if operation_ids is not None:
                    # Keep imported point IDs in the track database from the
                    # first append, so replay after a crash cannot duplicate them.
                    return
                from pyruns.utils.track_store import valid_times

                clocks = current.setdefault("_track_clocks", {})
                times = clocks[str(target)] = valid_times(current["tracks"][slot], clocks.get(str(target)))
                for payload in payloads:
                    append_columns(current["tracks"][slot], json.loads(payload), times)
                if not times:
                    clocks.pop(str(target))
                if not clocks:
                    current.pop("_track_clocks")
                if receipt is not None:
                    remember_metric_position(current, receipt)

            if operation_ids is None:
                update_task_metadata(task_dir, change)
            else:
                updated = update_task_info(task_dir, change, include_tracks=False, _external_track_run=run_index)
                descriptor = updated[TRACK_STORE_KEY]
        if descriptor is None:
            return  # Appended inline, or included in the first external snapshot.
        point_ids = operation_ids
        if receipt is not None:
            writer, position = receipt
            point_ids = tuple(f"{writer}:{position}:{index}" for index in range(len(payloads)))
        try:
            append_points(task_dir, descriptor, target, payloads, operation_ids=point_ids)
            return
        except MissingTrackGeneration:
            if attempt == _READ_RETRY_COUNT - 1:
                raise


def run_slot_count(meta: Dict[str, Any]) -> int:
    """Return the aligned run-slot count for *meta*."""
    lengths = []
    for key in _RUN_HISTORY_KEYS:
        values = meta.get(key, []) or []
        if not isinstance(values, (list, tuple)):
            raise ValueError(f"Invalid run history field '{key}': expected an array")
        lengths.append(len(values))
    try:
        run_index = int(meta.get("run_index", meta.get("_run_index", 0)) or 0)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Invalid run history index") from exc
    if run_index < 0:
        raise ValueError("Invalid run history index: must not be negative")
    total = max([run_index, *lengths], default=0)
    if total > MAX_RUN_HISTORY_SLOTS:
        raise ValueError(
            f"Invalid run history: {total} slots exceeds the limit of {MAX_RUN_HISTORY_SLOTS}"
        )
    return total


def ensure_run_slot(meta: Dict[str, Any], run_index: int) -> int:
    """Pad run arrays so that *run_index* exists and return the zero-based slot."""
    target = max(int(run_index or 0), 1)
    if target > MAX_RUN_HISTORY_SLOTS:
        raise ValueError(
            f"Invalid run history: {target} slots exceeds the limit of {MAX_RUN_HISTORY_SLOTS}"
        )
    meta["start_times"] = list(meta.get("start_times", []) or [])
    meta["finish_times"] = list(meta.get("finish_times", []) or [])
    meta["pids"] = list(meta.get("pids", []) or [])
    meta["pid_create_times"] = list(meta.get("pid_create_times", []) or [])
    meta["run_statuses"] = list(meta.get("run_statuses", []) or [])
    meta["run_attempt_ids"] = list(meta.get("run_attempt_ids", []) or [])
    meta["durations"] = list(meta.get("durations", []) or [])
    meta["exit_codes"] = list(meta.get("exit_codes", []) or [])
    meta["source_states"] = list(meta.get("source_states", []) or [])
    meta["run_environments"] = list(meta.get("run_environments", []) or [])
    meta["records"] = list(meta.get("records", []) or [])
    meta["tracks"] = list(meta.get("tracks", []) or [])

    while len(meta["start_times"]) < target:
        meta["start_times"].append("")
    while len(meta["finish_times"]) < target:
        meta["finish_times"].append("")
    while len(meta["pids"]) < target:
        meta["pids"].append(None)
    while len(meta["pid_create_times"]) < target:
        meta["pid_create_times"].append(None)
    while len(meta["run_statuses"]) < target:
        meta["run_statuses"].append("")
    while len(meta["run_attempt_ids"]) < target:
        meta["run_attempt_ids"].append("")
    while len(meta["durations"]) < target:
        meta["durations"].append(None)
    while len(meta["exit_codes"]) < target:
        meta["exit_codes"].append(None)
    while len(meta["source_states"]) < target:
        meta["source_states"].append("")
    while len(meta["run_environments"]) < target:
        meta["run_environments"].append(None)
    while len(meta["records"]) < target:
        meta["records"].append({})
    while len(meta["tracks"]) < target:
        meta["tracks"].append({})

    meta["run_index"] = max(int(meta.get("run_index", 0) or 0), target)
    meta.pop("_run_index", None)
    return target - 1


def get_log_entries(task_dir: str, *, cancelled: threading.Event | None = None) -> dict[str, tuple[str, os.stat_result]]:
    """Enumerate safe direct log files, reusing scandir metadata for search."""
    if cancelled is not None and cancelled.is_set():
        raise CancelledError()
    opts: dict[str, tuple[str, os.stat_result]] = {}
    absolute_task = _workspace_abspath(task_dir)
    # Retain only these three directory anchors, for this enumeration alone.
    # A redirected parent must not change the boundary of later file checks.
    resolved_paths: dict[str, str | None] = dict.fromkeys((
        os.path.dirname(absolute_task), absolute_task, os.path.join(absolute_task, RUN_LOGS_DIR),
    ))
    try:
        run_dir = _task_log_directory(task_dir, create=False, _resolved_paths=resolved_paths)
    except ValueError:
        return opts
    if os.path.isdir(run_dir):
        with os.scandir(run_dir) as entries:
            for entry in entries:
                if cancelled is not None and cancelled.is_set():
                    raise CancelledError()
                name = entry.name
                if name not in {QUEUE_LOG_FILENAME, ERROR_LOG_FILENAME} and not (
                    name.startswith("run") and name.endswith(".log")
                ):
                    continue
                try:
                    # Windows DirEntry.stat omits device/inode values needed
                    # for cache invalidation and the log-context identity.
                    info = os.lstat(entry.path) if os.name == "nt" else entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                # Direct directory entries cannot escape this anchor unless
                # they are links/reparse points. Avoid a realpath per file.
                if stat.S_ISREG(info.st_mode) and not _stat_is_link_or_reparse(info):
                    opts[name] = (entry.path, info)

        # Discard earlier entries too if their parent was redirected while
        # later files were being enumerated.
        try:
            if opts:
                anchor = resolved_paths[run_dir]
                current = (
                    _GET_FINAL_PATH(run_dir)
                    if _GET_FINAL_PATH is not None and anchor is not None and anchor.startswith("\\\\?\\")
                    else os.path.realpath(run_dir)
                )
                if current != anchor:
                    return {}
        except (OSError, ValueError):
            return {}

    def order(name):
        if name == QUEUE_LOG_FILENAME:
            return (0, 0, name)
        if name == ERROR_LOG_FILENAME:
            return (2, 0, name)
        return (1, int("".join(filter(str.isdecimal, name)) or "0"), name)

    return {name: opts[name] for name in sorted(opts, key=order)}


def get_log_options(task_dir: str) -> Dict[str, str]:
    """Return ``{display_name: file_path}`` for all available log files."""
    return {name: path for name, (path, _) in get_log_entries(task_dir).items()}


def log_directory_revision(task_dir: str) -> str:
    """Identify changes to log directory entries, independently of file contents."""
    try:
        directory = _task_log_directory(task_dir, create=False)
        info = os.lstat(directory)
    except (OSError, ValueError):
        return ""
    if not info.st_ino or not stat.S_ISDIR(info.st_mode) or _stat_is_link_or_reparse(info):
        return ""
    return f"{info.st_dev:x}:{info.st_ino:x}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def resolve_log_path(
    task_dir: str, log_file_name: Optional[str] = None, *, options: Dict[str, str] | None = None,
) -> Optional[str]:
    """Resolve which log file to display for a task."""
    opts = get_log_options(task_dir) if options is None else options
    if log_file_name:
        return opts.get(log_file_name)
    if len(opts) == 1:
        # The only validated log is the default for every task status.
        return next(iter(opts.values()))
    if opts:
        info = load_task_metadata(task_dir) or {}
        status = str(info.get("status", "") or "").lower()
        if status == "queued" and QUEUE_LOG_FILENAME in opts:
            return opts[QUEUE_LOG_FILENAME]

        latest_run = run_slot_count(info)
        expected_name = f"run{latest_run}.log" if latest_run > 0 else ""
        if expected_name and expected_name in opts:
            return opts[expected_name]
        if status == "failed" and ERROR_LOG_FILENAME in opts:
            return opts[ERROR_LOG_FILENAME]

        run_logs = {
            name: path
            for name, path in opts.items()
            if name.startswith("run") and name.endswith(".log")
        }
        candidates = run_logs or {
            name: path for name, path in opts.items() if name != QUEUE_LOG_FILENAME
        } or opts
        cached = [(f, p, os.path.getmtime(p)) for f, p in candidates.items()]
        cached.sort(key=lambda x: x[2], reverse=True)
        return cached[0][1]
    return None


_INVALID_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_NAME_RE = re.compile(
    r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$",
    re.IGNORECASE,
)


def _validate_task_folder_name(name: str) -> Optional[str]:
    if not name or not name.strip():
        return "Task name cannot be empty"
    raw_name = name
    if raw_name != raw_name.strip():
        return "Task name cannot start or end with whitespace"
    name = raw_name
    if len(name) > 200:
        return "Task name is too long (max 200 characters)"
    if "@" in name:
        return "Task name cannot contain '@'; it is reserved for TASK@RUN references"
    bad = _INVALID_CHARS_RE.findall(name)
    if bad:
        return f"Task name contains invalid characters: {''.join(set(bad))}"
    if name.startswith("."):
        return "Task name cannot start with '.'"
    if raw_name.endswith("."):
        return "Task name cannot end with '.'"
    if name.startswith("-"):
        return "Task name cannot start with '-'; it can be confused with an option"
    if _WINDOWS_RESERVED_NAME_RE.fullmatch(name):
        return f"Task name '{name}' is reserved on Windows"

    return None


def validate_task_name(name: str, root_dir: Optional[str] = None) -> Optional[str]:
    """Validate whether a new task name can be used as a folder name."""
    error = _validate_task_folder_name(name)
    if error:
        return error
    name = name.strip()

    if root_dir and os.path.exists(os.path.join(root_dir, name)):
        return f"Task name '{name}' already exists in the current workspace"
    return None


def normalize_run_history(meta: Dict[str, Any]) -> int:
    """Align run-slot arrays without discarding failed or incomplete runs."""
    total = run_slot_count(meta)

    starts = list(meta.get("start_times", []) or [])
    finishes = list(meta.get("finish_times", []) or [])
    pids = list(meta.get("pids", []) or [])
    pid_create_times = list(meta.get("pid_create_times", []) or [])
    run_statuses = list(meta.get("run_statuses", []) or [])
    run_attempt_ids = list(meta.get("run_attempt_ids", []) or [])
    durations = list(meta.get("durations", []) or [])
    exit_codes = list(meta.get("exit_codes", []) or [])
    source_states = list(meta.get("source_states", []) or [])
    run_environments = list(meta.get("run_environments", []) or [])
    records = list(meta.get("records", []) or [])
    tracks = list(meta.get("tracks", []) or [])

    while len(starts) < total:
        starts.append("")
    while len(finishes) < total:
        finishes.append("")
    while len(pids) < total:
        pids.append(None)
    while len(pid_create_times) < total:
        pid_create_times.append(None)
    while len(run_statuses) < total:
        run_statuses.append("")
    while len(run_attempt_ids) < total:
        run_attempt_ids.append("")
    while len(durations) < total:
        durations.append(None)
    while len(exit_codes) < total:
        exit_codes.append(None)
    while len(source_states) < total:
        source_states.append("")
    while len(run_environments) < total:
        run_environments.append(None)
    while len(records) < total:
        records.append({})
    while len(tracks) < total:
        tracks.append({})

    meta["start_times"] = starts[:total]
    meta["finish_times"] = finishes[:total]
    meta["pids"] = pids[:total]
    meta["pid_create_times"] = pid_create_times[:total]
    meta["run_statuses"] = run_statuses[:total]
    meta["run_attempt_ids"] = run_attempt_ids[:total]
    meta["durations"] = durations[:total]
    meta["exit_codes"] = exit_codes[:total]
    meta["source_states"] = source_states[:total]
    meta["run_environments"] = run_environments[:total]
    meta["records"] = records[:total]
    meta["tracks"] = tracks[:total]
    meta["run_index"] = total
    meta.pop("_run_index", None)
    return total


def read_run_attempt_id(meta: Dict[str, Any], run_index: int) -> str:
    """Return the immutable admission token stored for one realized run."""
    values = meta.get("run_attempt_ids", []) or []
    if isinstance(values, (list, tuple)) and 0 < run_index <= len(values):
        return str(values[run_index - 1] or "")
    return ""


def task_attempt_matches(
    meta: Dict[str, Any], expected_attempt_id: str | None, *, run_index: int | None = None,
) -> bool:
    """Compare an admission token; callers without one retain legacy behavior."""
    if expected_attempt_id is None:
        return True
    actual = read_run_attempt_id(meta, run_index) if run_index is not None else str(meta.get("_attempt_id", "") or "")
    return actual == expected_attempt_id


def run_history_status(meta: Dict[str, Any], run_index: int) -> str | None:
    """Resolve one run's state without assigning a new queue state to old history."""
    total = run_slot_count(meta)
    if not 1 <= run_index <= total:
        return None
    statuses = meta.get("run_statuses", []) or []
    recorded = str(statuses[run_index - 1] or "").strip().lower() if run_index <= len(statuses) else ""
    if recorded in {"completed", "failed", "cancelled"}:
        return recorded
    codes = meta.get("exit_codes", []) or []
    code = codes[run_index - 1] if run_index <= len(codes) else None
    if code is not None and code != "":
        try:
            value = int(code)
        except (TypeError, ValueError, OverflowError):
            return "failed"
        return "completed" if value == 0 else "cancelled" if value == 130 else "failed"
    status = str(meta.get("status", "") or "").strip().lower()
    if run_index == total and status in {"pending", "running", "completed", "failed", "cancelled"}:
        return status
    return None


def _serialize_task_info(info_path: str, payload: Dict[str, Any]) -> str:
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False)
    if len(serialized.encode("utf-8")) > MAX_TASK_INFO_BYTES:
        raise ValueError(
            f"{TASK_INFO_FILENAME} is too large (max {MAX_TASK_INFO_BYTES} bytes): {info_path}"
        )
    return serialized


def _write_task_info_unlocked(info_path: str, task_dir: str, payload: Dict[str, Any]) -> None:
    """Write task metadata in staging or publish an independent run receipt."""
    serialized = _serialize_task_info(info_path, payload)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{TASK_INFO_FILENAME}.",
        suffix=".tmp",
        dir=task_dir,
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(serialized)
            f.flush()
            os.fsync(f.fileno())
        _replace_with_retry(tmp_path, info_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
