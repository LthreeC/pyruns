"""Pyruns - lightweight Python experiment management."""

from __future__ import annotations

import os
import sys
import tempfile
import time
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from threading import Lock
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, NamedTuple, Optional, cast, overload

from ._config import (
    ARTIFACTS_DIR,
    CONFIG_DEFAULT_FILENAME,
    ENV_KEY_CONFIG,
    ENV_KEY_METRIC_SPOOL,
    ENV_KEY_METRIC_TASK_DIR,
    ENV_KEY_RUN_ATTEMPT_ID,
    ENV_KEY_RUN_INDEX,
    MAX_TASK_NOTES_CHARS,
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


def _warn_metric_value(operation: str, key: str, kind: str) -> None:
    """Report gaps separately from failed writes, once per kind and operation."""
    with _metric_warning_lock:
        tag = (operation, kind)
        if tag in _metric_warning_keys:
            return
        _metric_warning_keys.add(tag)
    try:
        print(
            f"[pyruns] warning: {operation}() {kind} value for {key[:80]!r} saved as null. "
            "Use finite Python or NumPy scalars. Other fields were kept.",
            file=sys.stderr,
        )
    except Exception:
        pass


class _MetricRun(NamedTuple):
    """Keep queued observations bound to the run that produced them."""

    task_dir: str
    run_index: int | None
    attempt_id: str
    spool: str | None


@overload
def _write_metrics(
    operation: str,
    run: _MetricRun,
    *,
    track_payloads: tuple[str, ...],
    titles: dict[str, str] | None = None,
) -> None: ...


@overload
def _write_metrics(
    operation: str,
    run: _MetricRun,
    apply_update: Callable[[Dict[str, Any], int], bool],
) -> None: ...


@overload
def _write_metrics(
    operation: str,
    run: _MetricRun,
    *,
    track_data: Dict[str, Any],
    titles: dict[str, str] | None = None,
) -> None: ...


def _write_metrics(
    operation: str,
    run: _MetricRun,
    apply_update: Callable[[Dict[str, Any], int], bool] | None = None,
    *,
    track_data: Dict[str, Any] | None = None,
    track_payloads: tuple[str, ...] | None = None,
    titles: dict[str, str] | None = None,
) -> None:
    """Persist metrics with bounded I/O retries and best-effort diagnostics."""
    task_dir, run_index, attempt_id, _ = run
    max_attempts = 5
    receipt = None
    for attempt in range(1, max_attempts + 1):
        try:
            from .utils.info_io import next_metric_position

            if receipt is None:
                receipt = next_metric_position()
            if track_data is not None:
                from .utils.info_io import append_task_track

                append_task_track(
                    task_dir, track_data, run_index=run_index, expected_attempt_id=attempt_id, receipt=receipt,
                    titles=titles,
                )
                return

            if track_payloads is not None:
                from .utils.info_io import append_task_track_payloads

                append_task_track_payloads(
                    task_dir, track_payloads, run_index=run_index, expected_attempt_id=attempt_id, receipt=receipt,
                    titles=titles,
                )
                return

            assert apply_update is not None, "record updates require a callback"

            def _apply(
                info: Dict[str, Any], run_index: int | None = run_index, attempt_id: str = attempt_id,
                receipt: tuple[str, int] = receipt,
            ) -> None:
                from .utils.info_io import guard_task_metric_write, metric_position_applied, remember_metric_position

                guard_task_metric_write(info, run_index=run_index, expected_attempt_id=attempt_id)
                if metric_position_applied(info, receipt):
                    return
                target = run_index if run_index is not None else max(1, _lazy_export("run_slot_count")(info))
                slot = _lazy_export("ensure_run_slot")(info, target)
                if apply_update(info, slot):
                    remember_metric_position(info, receipt)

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
    run: _MetricRun,
    *,
    record_data: Dict[str, Any] | None = None,
    note: str | None = None,
    track_data: Dict[str, Any] | None = None,
    track_payloads: tuple[str, ...] = (),
    titles: dict[str, str] | None = None,
) -> bool:
    """Return whether this managed run handles metrics on node-local storage."""
    if not run.spool:
        return False
    import json

    try:
        from .utils.metric_spool import stage_metric_event
        from .utils.track_store import encode_values

        directory, spool_task_dir, run_index, attempt_id = json.loads(run.spool)
        if (
            os.path.abspath(run.task_dir) != spool_task_dir
            or run.run_index != run_index
            or run.attempt_id != attempt_id
        ):
            return False
        if track_data is not None:
            track_payloads = (encode_values(track_data),)
        stage_metric_event(
            directory, spool_task_dir, run_index, attempt_id, record=record_data, tracks=track_payloads, note=note,
            titles=titles,
        )
    except Exception as error:
        _warn_metric_write_failure(operation, error)
    return True


def _metric_run() -> _MetricRun | None:
    task_dir = get_task_dir()
    if not task_dir:
        return None
    return _MetricRun(
        task_dir, _get_env_run_index(), os.environ.get(ENV_KEY_RUN_ATTEMPT_ID, "").strip(),
        os.environ.get(ENV_KEY_METRIC_SPOOL),
    )


def _drain_tracks() -> bool:
    if "pyruns.utils.track_writer" not in sys.modules:
        return True
    try:
        from .utils.track_writer import flush_pending

        return flush_pending()
    except Exception as error:
        _warn_metric_write_failure("track", error)
        return False


def record(data: Any = None, *values: Any, **kwargs: Any) -> None:
    """Record notes and summary fields from Python code running in a Pyruns task.

    Example Python file (example.py):

        import pyruns as pyr
        pyr.record("Validation finished.")
        pyr.record({"split": "validation"}, accuracy=0.91)
        correct, total = 3, 4
        pyr.record("Correct:", correct, "of", total, accuracy=correct / total)

    Like print(), message arguments are converted with str() and separated by
    spaces. Each call with a nonempty message appends one [Run #N] paragraph
    to Script records in Notes. The last call writes "Correct: 3 of 4". Keyword fields
    and a single positional dictionary update this run's summary. The example
    leaves accuracy=0.75 and split="validation".
    Edit My notes separately. Saving or clearing them preserves script records.

    Save a model yourself, then pass checkpoint=path, step=step and
    score=score together to link the path to these values. The file is
    neither copied nor opened. See selected_run.checkpoints and Manager >
    Results. In distributed jobs only global rank 0 records by default.
    Set PYRUNS_METRIC_RANKS=all to give each rank separate fields.

    Outside a Pyruns task, record() returns without saving. For a curve,
    call pyr.track(step=step, loss=loss) in your loop.
    """
    run = _metric_run()
    if not run:
        return

    from .utils.metric_values import link_checkpoint, metric_fields, rank_prefix

    prefix = rank_prefix()
    if prefix is None:
        return
    note = None
    update_data = kwargs
    if isinstance(data, dict) and not values:
        update_data = {**data, **kwargs}
    elif data is not None or values:
        try:
            parts = []
            remaining = MAX_TASK_NOTES_CHARS
            for value in (data, *values):
                part = str(value)
                remaining -= len(part) + (1 if parts else 0)
                if remaining < 0:
                    raise ValueError(f"Notes exceed {MAX_TASK_NOTES_CHARS} characters")
                parts.append(part)
            note = " ".join(parts) or None
        except Exception as error:
            _warn_metric_write_failure("record(text)", error)
    if not update_data and note is None:
        return
    if prefix and note:
        note = f"[{prefix[:-1]}] {note}"
    try:
        update_data = metric_fields(update_data, "record", prefix)
    except Exception as error:
        _warn_metric_write_failure("record", error)
        if not note:
            return
        update_data = {}
    _drain_tracks()
    if _stage_run_metrics("record", run, record_data=update_data, note=note):
        return

    def _apply_record(info: Dict[str, Any], slot: int) -> bool:
        fields = info[RECORDS_KEY][slot]
        checkpoint = any(key.split("/")[-1] == "checkpoint" for key in update_data)
        if note is None and not checkpoint and update_data.keys() <= fields.keys():
            import json

            # Compare the stored representation: Python considers True, 1 and 1.0 equal.
            previous = {key: fields[key] for key in update_data}
            if json.dumps(previous) == json.dumps(update_data, allow_nan=False):
                return False
        fields.update(update_data)
        link_checkpoint(info, slot + 1, update_data)
        if note is not None:
            from .utils.info_io import append_record_note

            append_record_note(info, slot + 1, note)
        return True

    _write_metrics("record", run, _apply_record)


def _save_track_batch(
    run: _MetricRun, payloads: tuple[str, ...], *, titles: dict[str, str] | None = None,
) -> None:
    if not _stage_run_metrics("track", run, track_payloads=payloads, titles=titles):
        _write_metrics("track", run, track_payloads=payloads, titles=titles)


def track(
    key: str | dict[str, Any] | Iterable[dict[str, Any]] | None = None, value: Any = None, *,
    title: str | dict[str, str] | None = None, **kwargs: Any,
) -> None:
    """Append one observation or import a batch of observations into the current run.

    Call once per step: track(step=1, loss=0.4, acc=0.8). For dynamic keys,
    use track("loss", 0.4, step=1) or track({"train/loss": 0.4}, step=1).
    Each key appends independently, even when a step repeats. Pair sparse
    metrics with their own steps, e.g. track(val_step=2, val_loss=0.3).
    Managed runs batch these calls automatically.

    For existing data use track(rows), where rows is a list or iterator
    of dictionaries, one per step. Only title= may follow. Invalid batch
    structures are skipped. Limit each batch to 1,024 rows and 16 MiB.
    Python and NumPy scalars work. NaN and infinity leave gaps. Use a
    distinct key for each phase, e.g. {"A/step": 1, "A/loss": 0.2}.
    Distributed jobs record global rank 0 by default. Set
    PYRUNS_METRIC_RANKS=all to prefix each rank's keys with rankN/.

    Use title="Training loss" or title={"loss": "Loss", "acc": "Accuracy"}.
    The first title per key sets its default chart name for this run.
    Read selected_run.track and selected_run.track_titles with
    `pyr show TASK@1 --json`. Outside a Pyruns task nothing is saved.
    """
    run = _metric_run()
    if not run:
        return

    try:
        from .utils.metric_values import metric_fields, rank_prefix

        prefix = rank_prefix()
        if prefix is None:
            return
        if prefix and isinstance(title, dict):
            title = {prefix + k: v for k, v in title.items() if isinstance(k, str)}
        update_data = kwargs
        if isinstance(key, dict):
            if value is not None or any(not isinstance(name, str) for name in key):
                raise TypeError("track expects one dictionary with string metric names")
            update_data = {**cast(dict[str, Any], key), **kwargs}
        elif key is not None and not isinstance(key, str):
            from .utils.track_store import encode_batch

            if value is not None or kwargs or (title is not None and not isinstance(title, (str, dict))):
                raise TypeError("Pass a batch on its own, with an optional title")
            payloads, titles = encode_batch(key, title=title, prefix=prefix)
            if not payloads:
                return
            if not _drain_tracks():
                raise RuntimeError("skipping batch while older points await storage")
            _save_track_batch(run, payloads, titles=titles)
            return
        elif value is not None:
            update_data = {key if key is not None else "value": value, **kwargs}
        if title is not None and not isinstance(title, (str, dict)):
            update_data["title"] = title  # A numeric metric named title remains a series.
        if not update_data:
            return
        update_data = metric_fields(update_data, "track", prefix)
        titles = None
        if isinstance(title, (str, dict)):
            from .utils.track_store import chart_titles

            titles = chart_titles(update_data, title)
        if run.attempt_id and run.run_index:
            from .utils.track_writer import enqueue

            enqueue(run, update_data, titles=titles)
        elif not _stage_run_metrics("track", run, track_data=update_data, titles=titles):
            # Older launchers cannot identify the run safely after this call returns.
            _write_metrics("track", run, track_data=update_data, titles=titles)
    except Exception as error:
        _warn_metric_write_failure("track", error)


def get_task_dir() -> Optional[str]:
    """Return the shell or configuration task directory, or None outside Pyruns."""
    task_dir = os.environ.get(ENV_KEY_METRIC_TASK_DIR)
    if task_dir:
        return task_dir
    # Older configuration runners provide only the payload path.
    pyr_config = os.environ.get(ENV_KEY_CONFIG)
    return os.path.dirname(pyr_config) if pyr_config else None


def get_run_index() -> Optional[int]:
    """Return the current run index, or ``None`` outside pyruns."""
    task_dir = get_task_dir()
    if not task_dir:
        return None
    env_run_index = _get_env_run_index()
    if env_run_index is not None:
        return env_run_index
    from .utils.info_io import load_task_metadata

    info = load_task_metadata(task_dir, raise_error=True)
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
