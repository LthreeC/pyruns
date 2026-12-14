"""Durable worker results that can be replayed by any shared-workspace reader."""

from __future__ import annotations

import copy
import hashlib
import logging
import os
from functools import lru_cache
from typing import Any, Callable

from pyruns._config import TASK_INFO_FILENAME
from pyruns.utils.info_io import (
    MAX_TASK_INFO_BYTES,
    _load_json_object,
    _task_revision,
    _write_task_info_unlocked,
    ensure_run_slot,
    run_slot_count,
    task_attempt_matches,
    update_task_metadata,
    validate_task_directory,
    validate_workspace_file,
)


def _result_path(task_dir: str, run_index: int, runner_id: str, attempt_id: str) -> str:
    identity = "\0".join((str(run_index), runner_id, attempt_id))
    token = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return os.path.join(task_dir, f".run-result-{token}.json")


def write_run_result(task_dir: str, result: dict[str, Any]) -> None:
    """Save the observed exit before attempting to update task metadata."""
    validate_task_directory(task_dir)
    path = _result_path(task_dir, result["run_index"], result["runner_id"], result["attempt_id"])
    validate_workspace_file(path, task_dir, label="Run result")
    _write_task_info_unlocked(path, task_dir, result)


def _last_result_path(task_dir: str) -> str:
    directory = _task_revision(os.path.join(task_dir, TASK_INFO_FILENAME)).directory
    return os.path.join(directory, "last-result.json")


def _read_result(task_dir: str, path: str) -> dict[str, Any]:
    validate_task_directory(task_dir)
    validate_workspace_file(path, os.path.dirname(path), label="Run result")
    result = _load_json_object(
        path, max_bytes=16 * 1024, label="Run result", _boundary=os.path.realpath(task_dir),
    )
    if (
        result.get("status") not in ("completed", "failed", "cancelled")
        or not isinstance(result.get("finish_time"), str) or not result["finish_time"]
    ):
        raise ValueError(f"Invalid run result: {path}")
    return result


@lru_cache(maxsize=256)
def _read_last_result(task_dir: str, path: str, signature: tuple[int, ...]) -> dict[str, Any]:
    # Reruns poll the same immutable previous exit until the next atomic replacement.
    return _read_result(task_dir, path)


def compact_run_result(task_dir: str, result: dict[str, Any]) -> None:
    """Keep one cached exit for readers that still see a running snapshot.

    Only retire this attempt's receipt once the ordinary JSON itself contains
    the exit. A committed but uninstalled revision is not visible to Git peers.
    """
    index = result["run_index"]
    try:
        validate_task_directory(task_dir)
        path = _result_path(task_dir, index, result["runner_id"], result["attempt_id"])
        validate_workspace_file(path, task_dir, label="Run result")
        saved = _load_json_object(
            os.path.join(task_dir, TASK_INFO_FILENAME), max_bytes=MAX_TASK_INFO_BYTES,
            label=TASK_INFO_FILENAME, _boundary=os.path.realpath(task_dir),
        )
        if (
            saved.get("run_index") == index
            and task_attempt_matches(saved, result["attempt_id"])
            and saved.get("status") in {"completed", "failed", "cancelled"}
            and saved["finish_times"][index - 1] == result["finish_time"]
            and saved["exit_codes"][index - 1] == result["exit_code"]
        ):
            latest = _last_result_path(task_dir)
            validate_workspace_file(latest, os.path.dirname(latest), label="Last run result")
            if saved["status"] != result["status"]:
                # A cancellation may have arrived after the worker observed exit.
                write_run_result(task_dir, {**result, "status": saved["status"]})
            os.replace(path, latest)
    except Exception as exc:
        logging.getLogger(__name__).debug("Keeping run receipt for %s: %s", task_dir, exc)


def recover_run_result(
    task_dir: str, info: dict[str, Any], *, timeout_sec: float = 1.0, read_only: bool | Callable[[], bool] = False,
) -> tuple[dict[str, Any], bool]:
    """Replay only the current running attempt, rechecking identity before publication."""
    if info.get("status") != "running":
        return info, False
    run_index = run_slot_count(info)
    runner_id = str(info.get("runner_id", "") or "")
    attempt_id = str(info.get("_attempt_id", "") or "")
    identity = run_index, runner_id, attempt_id
    task_dir = os.path.abspath(task_dir)
    pending = _result_path(task_dir, *identity)
    # Check the pending name first. If the worker moves it between stat and
    # open, this same read can still find the completed receipt.
    for path in (pending, _last_result_path(task_dir)):
        try:
            stat = os.lstat(path)
            if path == pending:
                result = _read_result(task_dir, path)
            else:
                signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                result = _read_last_result(task_dir, path, signature)
            break
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            if path == pending:
                raise
            return info, False  # A broken optional cache must not block a new run.
    else:
        return info, False
    if (result.get("run_index"), result.get("runner_id"), result.get("attempt_id")) != identity:
        if path != pending:
            return info, False
        raise ValueError(f"Invalid run result: {path}")
    recovered = False

    def apply(current: dict[str, Any]) -> None:
        nonlocal recovered
        recovered = False
        if (
            current.get("status") != "running" or run_slot_count(current) != run_index
            or str(current.get("runner_id", "") or "") != runner_id
            or not task_attempt_matches(current, attempt_id)
        ):
            return
        slot = ensure_run_slot(current, run_index)
        status = result["status"]
        summary = current.get("_pending_stop_summary")
        if current.get("cancel_requested_at") or (
            isinstance(summary, dict) and summary.get("run_index") == run_index
        ):
            status = "cancelled"
        current["status"] = status
        current["progress"] = 1.0 if status == "completed" else 0.0
        current["run_statuses"][slot] = status
        current["finish_times"][slot] = result["finish_time"]
        if result.get("metric_warnings"):
            from pyruns.utils.metric_values import save_warnings

            save_warnings(current, slot + 1, result["metric_warnings"])
        if not current["start_times"][slot]:
            current["start_times"][slot] = result.get("start_time", "")
        for field, key in (
            ("pids", "pid"), ("pid_create_times", "pid_create_time"),
            ("durations", "duration_seconds"), ("exit_codes", "exit_code"),
        ):
            if result.get(key) is not None:
                current[field][slot] = result[key]
        for key in (
            "runner_id", "runner_host", "runner_device", "lease_until", "lease_heartbeat", "_pending_stop_summary",
            "_scheduled_env", "_gpu_assignment", "_gpu_wait_override",
        ):
            current.pop(key, None)
        recovered = True

    snapshot_only = read_only() if callable(read_only) else read_only
    if snapshot_only:
        updated = copy.deepcopy(info)
        apply(updated)
    else:
        updated = update_task_metadata(task_dir, apply, timeout_sec=timeout_sec)
        if recovered and path == pending:
            compact_run_result(task_dir, result)
    return updated, recovered
