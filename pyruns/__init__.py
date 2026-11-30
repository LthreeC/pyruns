"""Pyruns - lightweight Python experiment management."""

from __future__ import annotations

import os
import sys
import tempfile
import time
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from threading import Lock
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, Optional, overload

from ._config import (
    ARTIFACTS_DIR,
    CONFIG_DEFAULT_FILENAME,
    ENV_KEY_CONFIG,
    ENV_KEY_METRIC_SPOOL,
    ENV_KEY_RUN_ATTEMPT_ID,
    ENV_KEY_RUN_INDEX,
    RECORDS_KEY,
    ROOT_DIR,
    TRACKS_KEY,
)

__all__ = [
    "ARTIFACTS_DIR",
    "CONFIG_DEFAULT_FILENAME",
    "ConfigManager",
    "ENV_KEY_CONFIG",
    "ENV_KEY_RUN_INDEX",
    "RECORDS_KEY",
    "ROOT_DIR",
    "TRACKS_KEY",
    "__version__",
    "artifact_dir",
    "ensure_config_default",
    "ensure_run_slot",
    "get_artifact_dir",
    "get_run_index",
    "get_task_dir",
    "load",
    "load_task_info",
    "read",
    "record",
    "run_slot_count",
    "track",
    "track_many",
    "update_task_info",
]

if TYPE_CHECKING:
    from .core.config_manager import ConfigManager

try:
    __version__ = version("pyruns")
except PackageNotFoundError:
    __version__ = "0.0.0-dev"


_LAZY_EXPORTS = {
    "ConfigManager": (".core.config_manager", "ConfigManager"),
    "ensure_run_slot": (".utils.info_io", "ensure_run_slot"),
    "load_task_info": (".utils.info_io", "load_task_info"),
    "run_slot_count": (".utils.info_io", "run_slot_count"),
    "update_task_info": (".utils.info_io", "update_task_info"),
}

_global_config_manager_: Optional["ConfigManager"] = None
_config_manager_lock = Lock()
_metric_warning_keys: set[tuple[str, str]] = set()
_metric_warning_lock = Lock()


def _warn_metric_write_failure(
    operation: str,
    error: Exception,
    *,
    attempts: Optional[int] = None,
) -> None:
    """Warn once per metric operation and failure type without breaking a run."""
    warning_key = (operation, type(error).__name__)
    with _metric_warning_lock:
        if warning_key in _metric_warning_keys:
            return
        _metric_warning_keys.add(warning_key)

    retry_detail = f" after {attempts} attempts" if attempts is not None else ""
    try:
        print(
            f"[pyruns] warning: {operation}() could not save metrics{retry_detail} "
            f"({type(error).__name__}: {error}); the experiment will continue.",
            file=sys.stderr,
        )
    except Exception:
        # Metrics and their diagnostics must never terminate the user experiment.
        pass


@overload
def _write_metrics(
    operation: str,
    task_dir: str,
    *,
    track_payloads: tuple[str, ...],
) -> None: ...


@overload
def _write_metrics(
    operation: str,
    task_dir: str,
    apply_update: Callable[[Dict[str, Any], int], None],
) -> None: ...


@overload
def _write_metrics(
    operation: str,
    task_dir: str,
    *,
    track_data: Dict[str, Any],
) -> None: ...


def _write_metrics(
    operation: str,
    task_dir: str,
    apply_update: Callable[[Dict[str, Any], int], None] | None = None,
    *,
    track_data: Dict[str, Any] | None = None,
    track_payloads: tuple[str, ...] | None = None,
) -> None:
    """Persist metrics with bounded I/O retries and best-effort diagnostics."""
    max_attempts = 5
    for attempt in range(1, max_attempts + 1):
        try:
            run_index = _get_env_run_index()
            attempt_id = str(os.environ.get(ENV_KEY_RUN_ATTEMPT_ID, "") or "").strip()
            if track_data is not None:
                from .utils.info_io import append_task_track

                append_task_track(task_dir, track_data, run_index=run_index, expected_attempt_id=attempt_id)
                return

            if track_payloads is not None:
                from .utils.info_io import append_task_track_payloads

                append_task_track_payloads(task_dir, track_payloads, run_index=run_index, expected_attempt_id=attempt_id)
                return

            assert apply_update is not None, "record updates require a callback"

            def _apply(
                info: Dict[str, Any], run_index: int | None = run_index, attempt_id: str = attempt_id,
            ) -> None:
                from .utils.info_io import guard_task_metric_write

                guard_task_metric_write(info, run_index=run_index, expected_attempt_id=attempt_id)
                target = run_index if run_index is not None else max(1, _lazy_export("run_slot_count")(info))
                slot = _lazy_export("ensure_run_slot")(info, target)
                apply_update(info, slot)

            _lazy_export("update_task_info")(task_dir, _apply, include_tracks=False)
            return
        except (IOError, OSError) as error:
            if attempt == max_attempts:
                _warn_metric_write_failure(
                    operation,
                    error,
                    attempts=max_attempts,
                )
                return
            time.sleep(0.05)
        except Exception as error:
            _warn_metric_write_failure(operation, error)
            return


def __getattr__(name: str) -> Any:
    """Load compatibility exports only when callers request them."""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    module_name, attribute = target
    value = getattr(import_module(module_name, __name__), attribute)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


def _lazy_export(name: str) -> Any:
    """Resolve a lazy export while honoring callers that monkeypatch it."""
    try:
        return globals()[name]
    except KeyError:
        return __getattr__(name)


def _get_config_manager() -> "ConfigManager":
    global _global_config_manager_
    if _global_config_manager_ is None:
        with _config_manager_lock:
            if _global_config_manager_ is None:
                manager_type = _lazy_export("ConfigManager")
                _global_config_manager_ = manager_type()
    return _global_config_manager_


def _get_default_config_path() -> str:
    script_path = sys.argv[0] if sys.argv else ""
    if script_path and os.path.isfile(script_path):
        script_base = os.path.splitext(os.path.basename(script_path))[0]
        return os.path.join(ROOT_DIR, script_base, CONFIG_DEFAULT_FILENAME)
    raise FileNotFoundError(
        f"Default config path cannot be determined because script path is invalid: {script_path}"
    )


def read(file_path: str | None = None):
    """Read a config file into the global config manager."""
    config_manager = _get_config_manager()
    pyr_config = os.environ.get(ENV_KEY_CONFIG)
    if pyr_config:
        return config_manager.read(pyr_config)

    if not file_path:
        file_path = _get_default_config_path()

    if not os.path.exists(file_path) and not os.environ.get(ENV_KEY_CONFIG):
        from ._config import DEFAULT_ROOT_NAME

        script_name = os.path.basename(sys.argv[0]) if sys.argv else "script.py"
        script_base = os.path.splitext(script_name)[0]
        print(
            f"\n\033[93m[pyruns] Config not found: {file_path}\033[0m\n"
            f"You can either:\n"
            f"  1. Manually create the config file at {DEFAULT_ROOT_NAME}/{script_base}/{CONFIG_DEFAULT_FILENAME}\n"
            f"  2. Or import one with: `pyr init {script_name} --config your_config.yaml`\n"
        )

    return config_manager.read(file_path)


def load():
    """Return the loaded config, auto-reading it when needed."""
    config_manager = _get_config_manager()
    if config_manager._root is None:
        pyr_config = os.environ.get(ENV_KEY_CONFIG)
        if pyr_config:
            config_manager.read(pyr_config)
        else:
            default_path = _get_default_config_path()
            if os.path.exists(default_path):
                config_manager.read(default_path)
            else:
                from ._config import DEFAULT_ROOT_NAME

                script_name = os.path.basename(sys.argv[0]) if sys.argv else "script.py"
                script_base = os.path.splitext(script_name)[0]
                print(
                    f"\n\033[93m[pyruns] Config not found: {default_path}\033[0m\n"
                    f"You can either:\n"
                    f"  1. Manually create the config file at {DEFAULT_ROOT_NAME}/{script_base}/{CONFIG_DEFAULT_FILENAME}\n"
                    f"  2. Or import one with: `pyr init {script_name} --config your_config.yaml`\n"
                )

    return config_manager.load()


def ensure_config_default(root_dir: str | None = None):
    """Create ``config_default.yaml`` with defaults if it doesn't exist."""
    if root_dir is None:
        root_dir = ROOT_DIR
    path = os.path.join(root_dir, CONFIG_DEFAULT_FILENAME)
    from .utils.info_io import _path_is_link_or_reparse, validate_workspace_directory

    validate_workspace_directory(root_dir)
    os.makedirs(root_dir, exist_ok=True)
    validate_workspace_directory(root_dir)
    if os.path.lexists(path):
        if _path_is_link_or_reparse(path) or not os.path.isfile(path):
            raise ValueError(
                f"{CONFIG_DEFAULT_FILENAME} must be a regular file, not a link or directory: {path}"
            )
        return path

    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{CONFIG_DEFAULT_FILENAME}.",
        suffix=".tmp",
        dir=root_dir,
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("# task config here")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp_path, path)
        except FileExistsError:
            pass
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

    if os.path.lexists(path):
        if _path_is_link_or_reparse(path) or not os.path.isfile(path):
            raise ValueError(
                f"{CONFIG_DEFAULT_FILENAME} must be a regular file, not a link or directory: {path}"
            )
        return path
    raise OSError(f"Could not create {CONFIG_DEFAULT_FILENAME}: {path}")


def _get_env_run_index() -> Optional[int]:
    raw = str(os.environ.get(ENV_KEY_RUN_INDEX, "") or "").strip()
    if not raw:
        return None
    try:
        run_index = int(raw)
    except ValueError:
        return None
    return run_index if run_index > 0 else None


def _stage_run_metrics(
    operation: str,
    config_path: str,
    *,
    record_data: Dict[str, Any] | None = None,
    track_data: Dict[str, Any] | None = None,
    track_payloads: tuple[str, ...] = (),
) -> bool:
    """Return whether this managed run handles metrics on node-local storage."""
    address = os.environ.get(ENV_KEY_METRIC_SPOOL)
    if not address:
        return False
    import json

    try:
        from .utils.metric_spool import stage_metric_event
        from .utils.track_store import encode_values

        directory, task_dir, run_index, attempt_id = json.loads(address)
        if (
            os.path.abspath(os.path.dirname(config_path)) != task_dir
            or _get_env_run_index() != run_index
            or os.environ.get(ENV_KEY_RUN_ATTEMPT_ID) != attempt_id
        ):
            return False
        if track_data is not None:
            track_payloads = (encode_values(track_data),)
        stage_metric_event(
            directory, task_dir, run_index, attempt_id, record=record_data, tracks=track_payloads,
        )
    except Exception as error:
        _warn_metric_write_failure(operation, error)
    return True


def record(data: Optional[Dict[str, Any]] = None, **kwargs) -> None:
    """Append or merge record data into the current task's ``records`` slot."""
    if data is not None and not isinstance(data, dict):
        raise TypeError("record expects a dict or keyword arguments")

    pyr_config = os.environ.get(ENV_KEY_CONFIG)
    if not pyr_config:
        return

    update_data: Dict[str, Any] = {}
    if data:
        update_data.update(data)
    update_data.update(kwargs)
    if not update_data:
        return
    if _stage_run_metrics("record", pyr_config, record_data=update_data):
        return

    def _apply_record(info: Dict[str, Any], slot: int) -> None:
        info[RECORDS_KEY][slot].update(update_data)

    _write_metrics("record", os.path.dirname(pyr_config), _apply_record)


def track(key: Optional[str] = None, value: Any = None, **kwargs) -> None:
    """Append time-series track data into the current task's ``tracks`` slot."""
    pyr_config = os.environ.get(ENV_KEY_CONFIG)
    if not pyr_config:
        return

    update_data = {}
    if key is not None and value is not None:
        update_data[key] = value
    update_data.update(kwargs)
    if not update_data:
        return
    if _stage_run_metrics("track", pyr_config, track_data=update_data):
        return

    _write_metrics("track", os.path.dirname(pyr_config), track_data=update_data)


def track_many(points: Iterable[Dict[str, Any]]) -> None:
    """Append up to 1,024 points, persisting the complete batch before returning."""
    pyr_config = os.environ.get(ENV_KEY_CONFIG)
    if not pyr_config:
        return
    try:
        from .utils.track_store import encode_batch

        payloads = encode_batch(points)
    except Exception as error:
        _warn_metric_write_failure("track_many", error)
        return
    if payloads and not _stage_run_metrics("track_many", pyr_config, track_payloads=payloads):
        _write_metrics("track_many", os.path.dirname(pyr_config), track_payloads=payloads)


def get_task_dir() -> Optional[str]:
    """Return the current task directory, or ``None`` outside pyruns."""
    pyr_config = os.environ.get(ENV_KEY_CONFIG)
    if not pyr_config:
        return None
    return os.path.dirname(pyr_config)


def get_run_index() -> Optional[int]:
    """Return the current run index, or ``None`` outside pyruns."""
    pyr_config = os.environ.get(ENV_KEY_CONFIG)
    if not pyr_config:
        return None
    env_run_index = _get_env_run_index()
    if env_run_index is not None:
        return env_run_index
    from .utils.info_io import load_task_metadata

    info = load_task_metadata(os.path.dirname(pyr_config), raise_error=True)
    return _lazy_export("run_slot_count")(info)


def get_artifact_dir() -> str:
    """Return the current run's artifact directory, creating it when needed."""
    task_dir = get_task_dir()
    base_dir = task_dir if task_dir else os.getcwd()

    attempt_id = str(os.environ.get(ENV_KEY_RUN_ATTEMPT_ID, "") or "").strip() if task_dir else ""
    from .utils.info_io import (
        guard_task_metric_write, load_task_metadata,
        validate_task_directory, validate_workspace_directory,
    )

    if task_dir and attempt_id:
        guard_task_metric_write(
            load_task_metadata(task_dir, raise_error=True),
            run_index=_get_env_run_index(), expected_attempt_id=attempt_id,
        )
    run_index = get_run_index() or _get_env_run_index() or 1
    artifacts_root = os.path.join(base_dir, ARTIFACTS_DIR)
    artifact_dir = os.path.join(artifacts_root, f"run{run_index}")
    if task_dir:
        validate_task_directory(task_dir)
        validate_workspace_directory(artifacts_root)
        validate_workspace_directory(artifact_dir)
    os.makedirs(artifact_dir, exist_ok=True)
    if task_dir:
        validate_task_directory(task_dir)
        validate_workspace_directory(artifacts_root)
        validate_workspace_directory(artifact_dir)
    return artifact_dir


def artifact_dir() -> str:
    """Return the current run's artifact directory, creating it when needed."""
    return get_artifact_dir()
