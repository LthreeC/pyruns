"""
Workspace settings loader/saver for Pyruns.

Settings are persisted to ``_pyruns_settings.yaml`` under the workspace root.
"""

import json
import math
import os
import re
import secrets
import socket
import tempfile
import threading
import time
from collections.abc import Mapping
from typing import Any, Dict
from weakref import WeakValueDictionary

import yaml
from omegaconf import DictConfig, ListConfig, OmegaConf

from pyruns.utils.process_utils import get_process_create_time
from pyruns.utils.info_io import validate_workspace_file
from pyruns.utils.file_io import read_bounded_bytes, regular_file_opener
from pyruns.utils.lock_owner import mark_json_lock_released, parse_json_lock_owner
from pyruns.utils.native_lock import LOCK_PROTOCOL, NativeFileGuard, compatible_lock_protocol

from pyruns._config import (
    SETTINGS_FILENAME,
    ROOT_DIR,
    DEFAULT_ROOT_NAME,
    DEFAULT_UI_PORT,
    DEFAULT_HEADER_REFRESH_INTERVAL,
    DEFAULT_MONITOR_CHUNK_SIZE,
    DEFAULT_MONITOR_LINE_HEIGHT,
    DEFAULT_MONITOR_SCROLLBACK,
    DEFAULT_MONITOR_SIDEBAR_WIDTH_PCT,
    DEFAULT_GPU_MIN_FREE_MEMORY_GB,
    DEFAULT_SHELL_MODE,
    MAX_CONFIG_FILE_BYTES,
)
from pyruns.utils.config_utils import load_config_text, to_container


SETTINGS_DEFAULTS: Dict[str, Any] = {
    "task_storage": "shared",
    # Server
    "ui_port": DEFAULT_UI_PORT,
    # Header
    "header_refresh_interval": DEFAULT_HEADER_REFRESH_INTERVAL,
    # Monitor
    "monitor_chunk_size": DEFAULT_MONITOR_CHUNK_SIZE,
    "monitor_scrollback": DEFAULT_MONITOR_SCROLLBACK,
    "monitor_line_height": DEFAULT_MONITOR_LINE_HEIGHT,
    "monitor_sidebar_width_pct": DEFAULT_MONITOR_SIDEBAR_WIDTH_PCT,
    # Logging
    "log_enabled": False,
    "log_level": "INFO",
    # Shell
    "shell_mode": DEFAULT_SHELL_MODE,
    "shell_executable": "",
    # Runtime
    "python_executable": "",
    "conda_env": "",
    "conda_executable": "conda",
    "global_env": {},
    # GPU scheduler
    "gpu_scheduler_enabled": False,
    "gpu_scheduler_task_mode": "single",
    "gpu_scheduler_selection_mode": "auto",
    "gpu_scheduler_gpus_per_task": 1,
    "gpu_scheduler_device_ids": [],
    "gpu_scheduler_min_free_memory_gb": DEFAULT_GPU_MIN_FREE_MEMORY_GB,
    "gpu_scheduler_min_idle_pct": 70,
    "gpu_scheduler_stable_seconds": 15,
    "gpu_scheduler_max_wait_seconds": 172800,
    "gpu_scheduler_respect_cuda_visible_devices": True,
    "gpu_scheduler_require_same_gpu_model": False,
}


SETTINGS_TEMPLATE = f"""\
# Pyruns Workspace Settings
# Auto-generated on first launch. Edit freely.
# Delete this file to reset all values to defaults.

# New task folders: shared (tasks/) or local (tasks-<host>-<device>/)
task_storage: shared

# Server
ui_port: {SETTINGS_DEFAULTS.get("ui_port")}                    # preferred start port; busy ports auto-increment

# Header
header_refresh_interval: {SETTINGS_DEFAULTS.get("header_refresh_interval")}

# Monitor
monitor_chunk_size: {SETTINGS_DEFAULTS.get("monitor_chunk_size")}            # bytes per chunk
monitor_scrollback: {SETTINGS_DEFAULTS.get("monitor_scrollback")}           # retained terminal rows and expanded history
monitor_line_height: {SETTINGS_DEFAULTS.get("monitor_line_height")}         # terminal row height multiplier (1.0 = normal)
monitor_sidebar_width_pct: {SETTINGS_DEFAULTS.get("monitor_sidebar_width_pct")}     # monitor sidebar width (% of page)

# Logging
log_enabled: {SETTINGS_DEFAULTS.get("log_enabled")}
log_level: {SETTINGS_DEFAULTS.get("log_level")}                    # DEBUG | INFO | WARNING | ERROR | CRITICAL

# Shell
shell_mode: {SETTINGS_DEFAULTS.get("shell_mode")}                  # follow | custom
shell_executable: {SETTINGS_DEFAULTS.get("shell_executable")}

# Runtime
python_executable: {SETTINGS_DEFAULTS.get("python_executable")}             # absolute Python path; empty = pyruns server Python
conda_env: {SETTINGS_DEFAULTS.get("conda_env")}                     # conda env name; applies to Python and shell tasks
conda_executable: {SETTINGS_DEFAULTS.get("conda_executable")}           # conda executable used by conda_env
# Web tasks inherit the server process environment, then apply global_env and task Env in order.
# A script can reassign inherited values for its child processes.
global_env: {{}}

# GPU scheduler
gpu_scheduler_enabled: {SETTINGS_DEFAULTS.get("gpu_scheduler_enabled")}             # false = run normally; true = wait for eligible local GPUs
gpu_scheduler_task_mode: {SETTINGS_DEFAULTS.get("gpu_scheduler_task_mode")}          # single | multi
gpu_scheduler_selection_mode: {SETTINGS_DEFAULTS.get("gpu_scheduler_selection_mode")} # auto | specified
gpu_scheduler_gpus_per_task: {SETTINGS_DEFAULTS.get("gpu_scheduler_gpus_per_task")}  # used when task_mode is multi
gpu_scheduler_device_ids: []             # auto mode: pool; specified mode: exact GPU IDs
gpu_scheduler_min_free_memory_gb: {SETTINGS_DEFAULTS.get("gpu_scheduler_min_free_memory_gb")} # UI/runtime default; eligible when free memory is at least this many GiB
gpu_scheduler_min_idle_pct: {SETTINGS_DEFAULTS.get("gpu_scheduler_min_idle_pct")}     # minimum GPU idle percent (100 - utilization)
gpu_scheduler_stable_seconds: {SETTINGS_DEFAULTS.get("gpu_scheduler_stable_seconds")}         # limits must stay eligible for this long
gpu_scheduler_max_wait_seconds: {SETTINGS_DEFAULTS.get("gpu_scheduler_max_wait_seconds")}     # default 48h
gpu_scheduler_respect_cuda_visible_devices: {SETTINGS_DEFAULTS.get("gpu_scheduler_respect_cuda_visible_devices")}
gpu_scheduler_require_same_gpu_model: {SETTINGS_DEFAULTS.get("gpu_scheduler_require_same_gpu_model")}

"""


_cached: Dict[str, Any] = {}
# The active with-contexts retain their locks; old workspace paths can retire.
_SETTINGS_FILE_LOCKS: WeakValueDictionary[str, threading.RLock] = WeakValueDictionary()
_SETTINGS_FILE_LOCKS_GUARD = threading.Lock()
_SETTINGS_LOCK_TIMEOUT_SEC = 5.0
_SETTINGS_LOCK_POLL_SEC = 0.05
_SETTINGS_LOCK_OWNER_HOST = socket.gethostname().lower()
_SETTINGS_LOCK_RELEASE_ATTEMPTS = 15
_SETTINGS_LOCK_RELEASE_RETRY_DELAY_SEC = 0.02


def _thread_lock_for(path: str) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(path))
    with _SETTINGS_FILE_LOCKS_GUARD:
        lock = _SETTINGS_FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SETTINGS_FILE_LOCKS[key] = lock
        return lock


def _settings_lock_snapshot(
    path: str, *, raise_error: bool = False,
) -> tuple[tuple[int, int, int, int], bytes] | None:
    try:
        with open(path, "rb") as handle:
            info = os.fstat(handle.fileno())
            content = handle.read(4096)
    except OSError:
        if raise_error:
            raise
        return None
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size), content


def _settings_lock_owner_bytes() -> bytes:
    owner = {
        "pid": os.getpid(),
        "process_create_time": get_process_create_time(os.getpid()),
        "host": _SETTINGS_LOCK_OWNER_HOST,
        "token": secrets.token_hex(16),
        "lock_protocol": LOCK_PROTOCOL,
    }
    return json.dumps(owner, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _settings_lock_owner(content: bytes) -> Dict[str, Any] | None:
    return parse_json_lock_owner(content)


def _settings_lock_is_stale(
    snapshot: tuple[tuple[int, int, int, int], bytes],
    *,
    native_guard: bool = False,
) -> bool:
    # Only a guard from the same locking domain proves the previous writer
    # has stopped. Windows and WSL can lock the same inode independently.
    owner = _settings_lock_owner(snapshot[1])
    return bool(native_guard and owner and compatible_lock_protocol(
        str(owner.get("lock_protocol", "")), str(owner.get("host", "")),
    ))


def _quarantine_settings_lock(
    lock_path: str,
    expected: tuple[tuple[int, int, int, int], bytes],
) -> bool:
    if _settings_lock_snapshot(lock_path) != expected:
        return False
    quarantine_path = (
        f"{lock_path}.stale-{os.getpid()}-{threading.get_ident()}-{secrets.token_hex(8)}"
    )
    try:
        os.replace(lock_path, quarantine_path)
    except FileNotFoundError:
        return True
    except OSError:
        return False

    if _settings_lock_snapshot(quarantine_path) != expected:
        try:
            if not os.path.exists(lock_path):
                os.replace(quarantine_path, lock_path)
        except OSError:
            pass
        return False
    try:
        os.remove(quarantine_path)
    except FileNotFoundError:
        pass
    except OSError:
        try:
            if not os.path.exists(lock_path):
                os.replace(quarantine_path, lock_path)
        except OSError:
            pass
        return False
    return True


def _remove_stale_settings_lock(lock_path: str, *, native_guard: bool = False) -> bool:
    snapshot = _settings_lock_snapshot(lock_path)
    return bool(
        snapshot is not None
        and _settings_lock_is_stale(snapshot, native_guard=native_guard)
        and _quarantine_settings_lock(lock_path, snapshot)
    )


def _release_settings_lock(lock_path: str, owner: bytes) -> None:
    """Retry sharing errors without treating an unreadable lock as absent."""
    for attempt in range(_SETTINGS_LOCK_RELEASE_ATTEMPTS):
        try:
            snapshot = _settings_lock_snapshot(lock_path, raise_error=True)
            if snapshot is None or snapshot[1] != owner:
                return
            if _quarantine_settings_lock(lock_path, snapshot):
                return
            if _settings_lock_snapshot(lock_path, raise_error=True) == snapshot:
                os.remove(lock_path)
            return
        except PermissionError:
            if attempt < _SETTINGS_LOCK_RELEASE_ATTEMPTS - 1:
                time.sleep(_SETTINGS_LOCK_RELEASE_RETRY_DELAY_SEC * (attempt + 1))
        except OSError:
            return


def _close_settings_lock(fd: int, lock_path: str, owner: bytes, guard: NativeFileGuard) -> None:
    try:
        try:
            owner = mark_json_lock_released(fd, owner)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            _release_settings_lock(lock_path, owner)
    finally:
        guard.close()


def _open_settings_lock(
    path: str,
    timeout_sec: float = _SETTINGS_LOCK_TIMEOUT_SEC,
) -> tuple[int, str, bytes, NativeFileGuard]:
    lock_path = f"{path}.lock"
    lock_dir = os.path.dirname(path) or "."
    validate_workspace_file(lock_path, lock_dir, label="Settings lock file")
    deadline = time.monotonic() + max(0.0, timeout_sec)
    guard = NativeFileGuard(f"{lock_path}.guard", lock_dir, label="Settings lock guard", timeout_sec=timeout_sec)
    guard.acquire()
    try:
        return _create_settings_lock(lock_path, lock_dir, deadline, guard)
    except BaseException:
        guard.close()
        raise


def _create_settings_lock(
    lock_path: str, lock_dir: str, deadline: float, guard: NativeFileGuard,
) -> tuple[int, str, bytes, NativeFileGuard]:
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError as exc:
            validate_workspace_file(lock_path, lock_dir, label="Settings lock file")
            if _remove_stale_settings_lock(lock_path, native_guard=True):
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Settings are locked by another process: {lock_path}. "
                    "An older or different runtime may own this lock. Let it finish; "
                    "for an abandoned lock, recover from its original runtime or remove "
                    "only this .lock file after confirming all writers have stopped. Keep the .guard file."
                ) from exc
            time.sleep(min(_SETTINGS_LOCK_POLL_SEC, max(0.0, deadline - time.monotonic())))
            continue

        try:
            owner = _settings_lock_owner_bytes()
            written = os.write(fd, owner)
            if written != len(owner):
                raise OSError("Could not write the complete settings lock owner")
            os.fsync(fd)
            return fd, lock_path, owner, guard
        except BaseException:
            identity = None
            try:
                info = os.fstat(fd)
                identity = info.st_dev, info.st_ino
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
            snapshot = _settings_lock_snapshot(lock_path)
            if snapshot is not None and snapshot[0][:2] == identity:
                _quarantine_settings_lock(lock_path, snapshot)
            raise


def _write_settings_lock(fd: int, text: str) -> None:
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


def _atomic_create_text_file(path: str, text: str) -> bool:
    """Publish a complete new file without replacing an existing target."""

    directory = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.",
        suffix=".tmp",
        dir=directory,
        text=True,
    )
    try:
        _write_settings_lock(fd, text)
        try:
            os.link(tmp_path, path)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _parse_settings_mapping(
    text: str,
    path: str,
    *,
    allow_empty_sequence: bool = False,
) -> Dict[str, Any]:
    if not text.strip():
        raise ValueError(f"Settings file is empty: {path}")
    try:
        config = load_config_text(text)
        data = to_container(config, resolve=False)
    except (ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"Could not parse settings file '{path}': {exc}") from exc
    if data is None:
        raise ValueError(f"Settings file is empty: {path}")
    if allow_empty_sequence and data == []:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"Settings file root must be a mapping: {path}")
    if "gpu_scheduler_min_idle_pct" not in data and "gpu_scheduler_compute_used_pct" in data:
        try:
            used = float(data["gpu_scheduler_compute_used_pct"])
        except (TypeError, ValueError):
            used = 30.0
        if math.isfinite(used):
            data["gpu_scheduler_min_idle_pct"] = min(100.0, max(0.0, 100.0 - used))
    return data


def _read_settings_text(path: str) -> str:
    """Read a bounded UTF-8 settings document for every settings operation."""

    try:
        with open(path, "rb", opener=regular_file_opener) as handle:
            raw = read_bounded_bytes(handle, MAX_CONFIG_FILE_BYTES + 1)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(f"Could not read settings file '{path}': {exc}") from exc
    if len(raw) > MAX_CONFIG_FILE_BYTES:
        raise ValueError(
            f"Could not read settings file '{path}': file is too large "
            f"(max {MAX_CONFIG_FILE_BYTES} bytes)"
        )
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Could not read settings file '{path}': {exc}") from exc


def setting_numbers_are_finite(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, Mapping) or isinstance(value, DictConfig):
        return all(
            setting_numbers_are_finite(item_key) and setting_numbers_are_finite(item_value)
            for item_key, item_value in value.items()
        )
    if isinstance(value, (list, tuple, ListConfig)):
        return all(setting_numbers_are_finite(item) for item in value)
    return True


def _settings_path(root_dir: str = ROOT_DIR) -> str:
    """Resolve settings path.

    If ``root_dir`` is ``.../_pyruns_/<script_name>``, settings live in
    ``.../_pyruns_/_pyruns_settings.yaml``.
    """
    parent = os.path.dirname(os.path.abspath(root_dir))
    if os.path.basename(parent) == DEFAULT_ROOT_NAME:
        return os.path.join(parent, SETTINGS_FILENAME)
    return os.path.join(root_dir, SETTINGS_FILENAME)


def ensure_settings_file(root_dir: str = ROOT_DIR) -> str:
    """Create settings file with defaults if it does not exist."""
    path = _settings_path(root_dir)
    validate_workspace_file(
        path,
        os.path.dirname(path) or ".",
        label="Settings file",
    )
    if os.path.lexists(path):
        return path
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    validate_workspace_file(
        path,
        os.path.dirname(path) or ".",
        label="Settings file",
    )
    _atomic_create_text_file(path, SETTINGS_TEMPLATE)
    validate_workspace_file(
        path,
        os.path.dirname(path) or ".",
        label="Settings file",
    )
    return path


def read_settings(root_dir: str) -> Dict[str, Any]:
    """Read a workspace's settings without changing the active process settings."""
    path = _settings_path(root_dir)
    merged = dict(SETTINGS_DEFAULTS)
    validate_workspace_file(
        path,
        os.path.dirname(path) or ".",
        label="Settings file",
    )

    try:
        text = _read_settings_text(path)
    except FileNotFoundError:
        return merged
    data = _parse_settings_mapping(text, path)
    merged.update(
        (key, value)
        for key, value in data.items()
        if key in SETTINGS_DEFAULTS and setting_numbers_are_finite(value)
    )

    return merged


def cache_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    global _cached
    _cached = settings
    return settings


def load_settings(root_dir: str = ROOT_DIR) -> Dict[str, Any]:
    """Load and cache settings from disk with defaults merged in."""
    return cache_settings(read_settings(root_dir))


def reload_settings(root_dir: str = ROOT_DIR) -> Dict[str, Any]:
    """Force reload settings from disk."""
    return load_settings(root_dir)


def get(key: str, default: Any = None) -> Any:
    """Get one setting value from cache (lazy-loading if needed)."""
    if not _cached:
        load_settings(ROOT_DIR)

    if not _cached:
        return SETTINGS_DEFAULTS.get(key, default)
    return _cached.get(key, SETTINGS_DEFAULTS.get(key, default))


def save_setting(key: str, value: Any) -> None:
    """Persist a single setting for current ROOT_DIR."""
    save_setting_for_root(ROOT_DIR, key, value)


def _yaml_scalar_to_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, list):
        if not value:
            return "[]"
        return "\n" + OmegaConf.to_yaml(OmegaConf.create(value), resolve=False).rstrip("\n")
    if isinstance(value, dict):
        if not value:
            return "{}"
        return "\n" + OmegaConf.to_yaml(OmegaConf.create(value), resolve=False).rstrip("\n")
    if isinstance(value, str):
        rendered = OmegaConf.to_yaml(
            OmegaConf.create({"value": value}),
            resolve=False,
        ).split("value:", 1)[1].strip()
        return rendered
    return str(value)


def _setting_block_pattern(key: str) -> re.Pattern[str]:
    """Match one top-level setting and its indented YAML value."""

    return re.compile(
        rf"^{re.escape(key)}\s*:.*(?:\n[ \t]+(?:-[ \t]+.*|[^:\n]+:.*))*",
        re.MULTILINE,
    )


def _render_settings_mapping(values: Dict[str, Any], edited_text: str, path: str) -> str:
    """Keep a text edit only when it preserves the intended YAML mapping."""

    if edited_text:
        try:
            if _same_setting(_parse_settings_mapping(edited_text, path), values):
                return edited_text
        except ValueError:
            pass
    return OmegaConf.to_yaml(OmegaConf.create(values), resolve=False)


def _read_settings_document(path: str) -> tuple[str, Dict[str, Any]]:
    try:
        text = _read_settings_text(path)
    except FileNotFoundError:
        return "", {}
    return text, _parse_settings_mapping(text, path, allow_empty_sequence=True)


def _same_setting(left: Any, right: Any) -> bool:
    # YAML distinguishes booleans, integers and floats, including inside lists.
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_setting(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_setting(a, b) for a, b in zip(left, right, strict=True))
    return left == right


def _replace_settings(
    path: str, text: str, loaded: Dict[str, Any], updates: Dict[str, Any], remove: str | None,
) -> None:
    known = {key: value for key, value in loaded.items() if key in SETTINGS_DEFAULTS}
    edited = ""
    if known and len(known) == len(loaded):
        if remove is not None:
            if not isinstance(SETTINGS_DEFAULTS[remove], (dict, list)):
                edited = _setting_block_pattern(remove).sub("", text)
                edited = re.sub(r"\n{3,}", "\n\n", edited).lstrip("\n")
        elif not any(isinstance(value, (dict, list)) for value in updates.values()):
            edited = text
            for key, value in updates.items():
                line = f"{key}: {_yaml_scalar_to_text(value)}"
                pattern = _setting_block_pattern(key)
                if pattern.search(edited):
                    edited = pattern.sub(lambda _, line=line: line, edited)
                else:
                    separator = "" if edited.endswith("\n") else "\n"
                    edited = f"{edited}{separator}{line}\n"
    if remove is not None:
        known.pop(remove)
    known.update(updates)
    rendered = _render_settings_mapping(known, edited, path)
    fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=os.path.dirname(path) or ".")
    try:
        _write_settings_lock(fd, rendered)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def settings_write_lock(root_dir: str) -> threading.RLock:
    """Serialize local writers to the same project settings, including UI cache publication."""
    return _thread_lock_for(_settings_path(root_dir))


def _edit_settings(
    root_dir: str, updates: Dict[str, Any], *, remove: str | None = None, update_cache: bool = True,
) -> None:
    path = _settings_path(root_dir)
    directory = os.path.dirname(path) or "."
    validate_workspace_file(path, directory, label="Settings file")
    for key in (updates if remove is None else (remove,)):
        if key not in SETTINGS_DEFAULTS:
            raise KeyError(f"Unknown setting: {key}")
    for key, value in updates.items():
        if not setting_numbers_are_finite(value):
            raise ValueError(f"Setting {key} must contain only finite numbers")

    def needs_write(values: Dict[str, Any]) -> bool:
        if remove is not None:
            return remove in values
        return any(key not in values or not _same_setting(values[key], value) for key, value in updates.items())

    with settings_write_lock(root_dir):
        _, observed = _read_settings_document(path)
        if needs_write(observed):
            if not os.path.isdir(directory):
                os.makedirs(directory, exist_ok=True)
            validate_workspace_file(path, directory, label="Settings file")
            lock = _open_settings_lock(path)
            try:
                # Another process may have committed a different key (or this edit).
                text, current = _read_settings_document(path)
                if needs_write(current):
                    _replace_settings(path, text, current, updates, remove)
            finally:
                _close_settings_lock(*lock)
        if update_cache:
            _cached.update(updates)
            if remove is not None:
                _cached[remove] = SETTINGS_DEFAULTS[remove]


def save_settings_for_root(root_dir: str, values: Dict[str, Any], *, update_cache: bool = True) -> None:
    """Merge explicit overrides, writing only when their stored values change."""
    if values:
        _edit_settings(root_dir, dict(values), update_cache=update_cache)


def save_setting_for_root(root_dir: str, key: str, value: Any) -> None:
    save_settings_for_root(root_dir, {key: value})


def unset_setting_for_root(root_dir: str, key: str) -> None:
    """Remove one saved override so the built-in default becomes effective."""
    _edit_settings(root_dir, {}, remove=key)
