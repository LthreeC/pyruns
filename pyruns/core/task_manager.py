"""Task registry, disk sync, and background scheduling for Pyruns."""

from __future__ import annotations

import atexit
import copy
import dataclasses
import hashlib
import json
import math
import os
import platform
import re
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Collection, Dict, List, Literal, Mapping, Optional, overload

from omegaconf import OmegaConf
from psutil import pid_exists

from pyruns._config import (
    DEFAULT_RUNNER_HEARTBEAT_SECONDS,
    DEFAULT_RUNNER_LEASE_SECONDS,
    ENV_KEY_RUN_ATTEMPT_ID,
    ENV_KEY_RUN_INDEX,
    ERROR_LOG_FILENAME,
    MAX_TASK_NOTES_CHARS,
    QUEUE_LOG_FILENAME,
    TASK_KIND_CONFIG,
    TASK_KIND_SHELL,
    TASK_INFO_FILENAME,
    TASKS_DIR,
    TRASH_DIR,
)
from pyruns.core.executor import _cli_terminal_runtime_enabled, _load_workspace_global_env, run_task_worker
from pyruns.core.gpu_scheduler import (
    CUDA_VISIBLE_DEVICES,
    GpuAssignment,
    GpuDecision,
    GpuResourceScheduler,
    GpuSchedulerConfig,
    format_gpu_queue_block,
    format_gpu_rule,
)
from pyruns.utils import get_logger, get_now_str
from pyruns.utils.file_io import map_disk_reads
from pyruns.utils.gpu_wait import parse_gpu_wait_rule
from pyruns.utils.info_io import (
    MAX_RUN_HISTORY_SLOTS,
    RECORD_NOTES_START,
    NAMESPACE_OPERATION_KEY as _NAMESPACE_OPERATION_KEY,
    _workspace_abspath,
    ensure_run_slot,
    load_task_info,
    load_task_metadata,
    normalize_task_status,
    namespace_operation_is_live,
    prepare_task_log_path,
    read_run_attempt_id,
    run_slot_count,
    task_attempt_matches,
    update_task_metadata,
    validate_task_directory,
    validate_workspace_file,
    validate_task_name,
    validate_tasks_root,
    validate_workspace_directory,
)
from pyruns.utils.run_result import recover_run_result
from pyruns.utils.revision_file import RevisionFile
from pyruns.utils.runner_device import local_runner_device, local_runner_host, record_runner_device, runner_location
from pyruns.utils.task_storage import (
    publish_task_directory,
    device_folder_host, discover_device_roots, git_tracks_task, task_source, task_storage_scope, visible_task_roots,
)
from pyruns.utils.process_utils import (
    get_process_create_time,
    is_pid_running,
    kill_process,
    process_create_times_match,
    process_environment_matches,
    process_identity_matches,
)
from pyruns.utils.settings import load_settings
from pyruns.utils.env_utils import normalize_environment
from pyruns.utils.events import event_sys
from pyruns.utils.config_utils import to_container
from pyruns.utils.search_query import SearchBudget, SearchQuery
from pyruns.utils.sort_utils import TASK_SORT_MODES, sort_tasks_for_manager, task_sort_key, task_status_matches
from pyruns.utils.task_files import (
    TaskPayloadSignature,
    TaskSearchResult,
    build_task_preview_and_search,
    build_task_search_result,
    filter_tasks_by_search_field,
    normalize_task_kind,
    read_task_payload_snapshot,
    read_task_payload_signature,
    resolve_task_config_file,
)

logger = get_logger(__name__)
_STOP_TASK_STATE_TIMEOUT_SEC = 1.0
stop_request_deadline: ContextVar[float] = ContextVar("stop_request_deadline", default=math.inf)
_ACTIVE_DELETE_SETTLE_TIMEOUT_SEC = 15.0
_REACTIVE_DISK_REFRESH_INTERVAL_SEC = 1.0
_TASK_PAGE_CACHE_SIZE = 8
_NAMESPACE_OPERATION_LEASE_SEC = 60.0
_VALID_TASK_STATUSES = {"pending", "queued", "running", "completed", "failed", "cancelled"}
_GPU_QUEUE_RUN_RE = re.compile(r"\bRun #(\d+)\b")
_GPU_WAIT_REASON_NORMALIZERS = (
    (re.compile(r"\bstabilizing\s+\d+(?:\.\d+)?/(\d+(?:\.\d+)?s)\b"), r"stabilizing /\1"),
    (re.compile(r"\bmemory\s+\d+(?:\.\d+)?%\s*(>\s*\d+(?:\.\d+)?%)"), r"memory \1"),
    (re.compile(r"\bfree\s+\d+(?:\.\d+)?\s+GiB\s*(<\s*\d+(?:\.\d+)?\s+GiB)"), r"free \1"),
    (re.compile(r"\bcompute\s+\d+(?:\.\d+)?%\s*(>\s*\d+(?:\.\d+)?%)"), r"compute \1"),
)


def active_task_run_index(info: Dict[str, Any]) -> int:
    """Return the run number represented by one active task snapshot."""

    status = normalize_task_status(info.get("status", ""))
    try:
        current = int(info.get("run_index", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        current = 0
    if status != "queued":
        return max(current, run_slot_count(info))

    queued = run_slot_count(info) + 1
    gpu_wait = info.get("gpu_wait")
    if isinstance(gpu_wait, dict):
        try:
            queued = max(queued, int(gpu_wait.get("run_index", 0) or 0))
        except (TypeError, ValueError, OverflowError):
            pass
    return queued


def _validate_task_status_for_strict_refresh(info: Dict[str, Any], task_name: str) -> None:
    """Reject metadata whose lifecycle state cannot prove whether a task is idle."""

    status = str(info.get("status", "") or "").strip().lower()
    if not status:
        raise ValueError(f"Task metadata status is missing for {task_name}")
    if status not in _VALID_TASK_STATUSES:
        raise ValueError(f"Task metadata status is invalid for {task_name}: {status!r}")


class TaskClaimConflict(RuntimeError):
    """Raised when another runner already owns a live task lease."""


@dataclasses.dataclass(frozen=True)
class _ObservedGpuRun:
    runner_id: str
    run_index: int
    attempt_id: str
    gpu_ids: tuple[int, ...]
    lease_until: float
    pid: int | None
    created_at: float | None
    runner_device: str


class TaskStateConflict(RuntimeError):
    """Raised when disk state changed before a local state transition landed."""


class TaskManager:
    """Central task registry, scheduler, and UI notification source."""

    def __init__(
        self,
        tasks_dir: str | None = None,
        lazy_scan: bool | None = True,
        runner_token: str | None = None,
        *,
        owns_task_lifecycle: bool = True,
        watch_task_changes: bool = False,
        reconcile_unowned_running: bool | None = None,
        include_other_devices: bool = False,
        read_only_refresh: bool = False,
    ):
        if tasks_dir is None:
            from pyruns._config import ROOT_DIR

            tasks_dir = os.path.join(ROOT_DIR, TASKS_DIR)

        validate_tasks_root(tasks_dir)
        self.tasks_dir = tasks_dir
        self._task_roots = visible_task_roots(tasks_dir)
        self._include_other_devices = include_other_devices
        self._remote_roots: tuple[str, ...] = ()
        self._scanned_paths: dict[str, str] = {}
        tasks_path = Path(tasks_dir).resolve()
        self._in_git_worktree = any((path / ".git").exists() for path in (tasks_path, *tasks_path.parents))
        self._legacy_queue_in_git = lru_cache(maxsize=1024)(git_tracks_task)
        self.tasks: List[Dict[str, Any]] = []
        self._tasks_by_name: Dict[str, Dict[str, Any]] = {}
        self._search_view_cache: dict[str, tuple[tuple, Mapping[str, Any]]] = {}
        self._task_page_cache: OrderedDict[tuple[str, str, frozenset[str] | None], list[Dict[str, Any]]] = OrderedDict()
        self._result_order: tuple[list[dict], str] | None = None
        self._task_page_populations: OrderedDict[
            frozenset[str] | None, tuple[list[Dict[str, Any]], Dict[str, int]]
        ] = OrderedDict()
        self._task_page_source = self.tasks
        self._task_page_source_size = 0
        self._lock = threading.Lock()
        self._observer_lock = threading.Lock()
        self._ui_refresh_lock = threading.Lock()
        self._ui_refresh_revision = 0
        self._last_ui_refresh_time: float | None = None
        self._last_payload_refresh_time: float | None = None
        self._last_active_refresh_time: float | None = None
        self._last_discovery_refresh_time: float | None = None
        self._dirty_ui_tasks: set[str] = set()
        self._executor_lock = threading.Lock()
        self._reorder_lock = threading.Lock()
        self._shutdown_lock = threading.RLock()
        self._shutdown_event = threading.Event()
        self._shutdown_cleanup_done = False
        self._shutdown_cleanup_in_progress = False
        self.owns_task_lifecycle = bool(owns_task_lifecycle)
        self.read_only_refresh = read_only_refresh
        self._publish_local_results = read_only_refresh and watch_task_changes
        self._pending_local_recoveries: dict[str, tuple[str, str, int, str]] = {}
        # Read-only observers normally leave lifecycle recovery to the owning
        # manager.  One-shot CLI readers can opt into the same local stale-run
        # check without starting a scheduler thread.  ``None`` keeps this
        # setting linked to ``owns_task_lifecycle`` for callers that adjust
        # ownership after construction; an explicit bool is an override.
        self.reconcile_unowned_running = (
            None
            if reconcile_unowned_running is None
            else bool(reconcile_unowned_running)
        )

        self._observers: List[Callable[[], None]] = []
        self._reactive_watchers = 0
        self._executor = None
        self._independent_executor = None
        self._executor_workers = 0
        self.runner_host = local_runner_host()
        token = str(runner_token or uuid.uuid4().hex[:8])
        self._submission_attempt_id = str(runner_token or "") or None
        self._gpu_queue_sequence = 0
        self._submission_worker_states: dict[tuple[str, int], tuple[str, bool]] = {}
        self.runner_id = f"{self.runner_host}:{os.getpid()}:{token}"
        self.lease_seconds = DEFAULT_RUNNER_LEASE_SECONDS
        self._last_queued_lease_heartbeat = 0.0
        self._atexit_callback = self.shutdown
        self._atexit_registered = False

        self.max_workers = 1
        self.is_processing = False
        self._running_ids: set[str] = set()
        self._batch_running_ids: set[str] = set()
        self._failed_claim_ids: set[str] = set()
        self._disk_scan_complete = False
        self.gpu_scheduler = GpuResourceScheduler()
        self._observed_gpu_runs: dict[str, _ObservedGpuRun] = {}

        logger.info("TaskManager initialised  root=%s", tasks_dir)
        if lazy_scan is None:
            pass
        elif lazy_scan:
            self.scan_disk_async()
        else:
            self.scan_disk()

        self._scheduler_thread: threading.Thread | None = None
        if self.owns_task_lifecycle or watch_task_changes:
            self._scheduler_thread = threading.Thread(target=self._scheduler_loop, daemon=True)
            self._scheduler_thread.start()
        if self.owns_task_lifecycle:
            atexit.register(self._atexit_callback)
            self._atexit_registered = True

    def on_change(self, callback: Callable[[], None]) -> None:
        """Register a callback used by reactive UI pages."""
        with self._observer_lock:
            if callback not in self._observers:
                self._observers.append(callback)

    def off_change(self, callback: Callable[[], None]) -> None:
        """Unregister a previously registered callback."""
        with self._observer_lock:
            if callback in self._observers:
                self._observers.remove(callback)

    def acquire_reactive_watch(self) -> None:
        """Request fast disk reconciliation while a live UI is connected."""
        with self._observer_lock:
            self._reactive_watchers += 1

    def release_reactive_watch(self) -> None:
        """Release one live UI disk-reconciliation request."""
        with self._observer_lock:
            self._reactive_watchers = max(0, self._reactive_watchers - 1)

    def has_reactive_watchers(self) -> bool:
        """Return whether any live UI currently needs near-real-time discovery."""
        with self._observer_lock:
            return self._reactive_watchers > 0

    def _mark_running_locked(self, task_name: str, *, counts_for_batch: bool) -> None:
        if not task_name:
            return
        task = self._tasks_by_name.get(task_name)
        if task is not None:
            task["_registry_revision"] = task.get("_registry_revision", 0) + 1
            self._invalidate_task_page_cache_locked()
        self._running_ids.add(task_name)
        if counts_for_batch:
            self._batch_running_ids.add(task_name)
        else:
            self._batch_running_ids.discard(task_name)

    def _clear_running_locked(self, task_name: str) -> None:
        if not task_name:
            return
        self._running_ids.discard(task_name)
        self._batch_running_ids.discard(task_name)

    def _clear_running_many_locked(self, task_names: set[str]) -> None:
        self._running_ids.difference_update(task_names)
        self._batch_running_ids.difference_update(task_names)

    def trigger_update(self) -> None:
        """Notify all current observers."""
        with self._observer_lock:
            callbacks = list(self._observers)

        for callback in callbacks:
            try:
                callback()
            except Exception as exc:
                logger.error("Observer callback error: %s", exc)

    @staticmethod
    def _serialized_gpu_wait(task: Dict[str, Any]) -> Dict[str, Any] | None:
        if str(task.get("status", "") or "").lower() != "queued":
            return None
        raw = task.get("gpu_wait")
        if not isinstance(raw, dict):
            return None
        wait = copy.deepcopy(raw)
        wait.pop("_serial_batch", None)
        wait.pop("_queue_position", None)
        if task_storage_scope(task.get("dir", "")) == "remote":
            return wait
        try:
            started_at = float(wait.get("started_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            started_at = 0.0
        if started_at > 0 and math.isfinite(started_at):
            now = time.time()
            waited = max(0.0, now - started_at)
            wait["waited_seconds"] = waited
            if wait.get("max_wait_seconds") == 0:
                wait["deadline_at"] = None
                wait["remaining_seconds"] = None
                return wait
            try:
                deadline = float(wait.get("deadline_at", 0.0) or 0.0)
            except (TypeError, ValueError):
                deadline = 0.0
            if deadline <= 0:
                try:
                    max_wait = float(wait.get("max_wait_seconds", 0.0) or 0.0)
                except (TypeError, ValueError):
                    max_wait = 0.0
                deadline = started_at + max(0.0, max_wait)
                wait["deadline_at"] = deadline
            wait["remaining_seconds"] = max(0.0, deadline - now)
        return wait

    _SUMMARY_API_FIELDS = (
        "task_identity",
        "dir",
        "name",
        "status",
        "created_at",
        "config_file",
        "progress",
        "env",
        "gpu_queue",
        "pinned",
        "task_order",
        "script",
        "task_kind",
        "command_mode",
        "cmd",
        "workdir",
        "shell_executable",
        "shell_kind",
        "start_times",
        "finish_times",
        "pids",
        "pid_create_times",
        "_attempt_id",
        "run_statuses",
        "metric_warnings",
        "durations",
        "exit_codes",
        "source_states",
        "run_environments",
        "notes",
        "notes_revision",
        "record_notes_start",
        "run_index",
        "queued_at",
        "runner_host",
        "runner_device",
        "lease_until",
        "lease_heartbeat",
        "cancel_requested_at",
        "gpu_wait",
        "preview_text",
        "search_text",
        "_load_error",
    )
    # Compact Monitor responses blank these fields after filtering. Skip them
    # before detaching summaries so polling never copies discarded run history.
    _COMPACT_SUMMARY_OMIT_FIELDS = frozenset({
        "env", "cmd", "start_times", "finish_times", "pids", "pid_create_times",
        "run_statuses", "durations", "exit_codes", "source_states", "run_environments", "metric_warnings",
        "notes", "notes_revision", "record_notes_start", "preview_text", "search_text",
    })

    @classmethod
    @overload
    def _snapshot_task_for_api(
        cls, task: None, *, summary: bool, compact: bool = False, include_tracks: bool = True,
    ) -> None: ...

    @classmethod
    @overload
    def _snapshot_task_for_api(
        cls, task: Dict[str, Any], *, summary: bool, compact: bool = False, include_tracks: bool = True,
    ) -> Dict[str, Any]: ...

    @classmethod
    def _snapshot_task_for_api(
        cls,
        task: Dict[str, Any] | None,
        *,
        summary: bool,
        compact: bool = False,
        include_tracks: bool = True,
    ) -> Dict[str, Any] | None:
        """Capture a stable detached task value while the manager lock is held."""
        if task is None:
            return None
        if not summary:
            if not include_tracks:
                task = {key: value for key, value in task.items() if key != "tracks"}
            return copy.deepcopy(task)
        snapshot = {
            key: copy.deepcopy(task[key])
            for key in cls._SUMMARY_API_FIELDS
            if key in task and not (compact and key in cls._COMPACT_SUMMARY_OMIT_FIELDS)
        }
        if compact and task.get("status") == "running":
            # Keep one run's identity for liveness checks after releasing the registry lock.
            snapshot["_current_process_identity"] = cls._current_process_identity(task)
        return snapshot

    @classmethod
    def _finalize_full_task_snapshot(
        cls, data: Dict[str, Any], *, include_tracks: bool = True,
    ) -> Dict[str, Any]:
        """Apply derived API fields to an already detached full-task snapshot."""
        if not include_tracks:
            data["tracks"] = []
        elif data.get("track_store"):
            from pyruns.utils.track_store import MissingTrackGeneration, read_tracks

            try:
                # Keep the captured generation and run slots while including new points.
                try:
                    data["tracks"] = read_tracks(str(data["dir"]), data["track_store"], slots=run_slot_count(data))
                except MissingTrackGeneration:
                    # A concurrent replacement can prune the captured generation.
                    # Reload its metadata too: new curves must not inherit old run slots.
                    task_identity = cls._task_identity_token(str(data["dir"]))
                    info = load_task_info(str(data["dir"]), raise_error=True)
                    info = cls._strip_queued_placeholder_run(info)
                    cls._apply_info_to_task_fields(data, info, task_identity=task_identity)
                    data["created_at"] = info.get("created_at")
            except Exception as exc:
                data["_load_error"] = "; ".join(
                    message for message in (data.get("_load_error"), f"Could not load tracks: {exc}") if message
                )
        data.pop("track_store", None)
        data.pop("_track_clocks", None)
        if data.get("checkpoints"):
            from pyruns.utils.metric_values import checkpoint_rows

            data["checkpoints"] = {
                run: links for run in data["checkpoints"] if (links := checkpoint_rows(data, run))
            }
        data["dir"] = str(data.get("dir", "")).replace("\\", "/")
        data["config"] = to_container(data.get("config", {}) or {}, resolve=False)
        data.pop("_gpu_wait_persisted_signature", None)
        data.pop("_gpu_wait_override", None)
        data.pop("_info_signature", None)
        data.pop("_payload_signature", None)
        data.pop("_config_file_explicit", None)
        data.pop("_registry_revision", None)
        data.pop("_terminal_write_pending", None)
        gpu_wait = TaskManager._serialized_gpu_wait(data)
        if gpu_wait is None:
            data.pop("gpu_wait", None)
        else:
            data["gpu_wait"] = gpu_wait
        lease_expired = cls._runner_lease_expired(data)
        data["runner_lease_expired"] = lease_expired
        data.update(cls._task_origin(data, lease_expired=lease_expired))
        data.pop("runner_device", None)
        return data

    @classmethod
    def _task_origin(cls, task: Dict[str, Any], *, lease_expired: bool | None) -> dict[str, str | bool]:
        task_dir = str(task.get("dir") or "")
        source = task_source(task_dir)
        storage = source if source in {"shared", "local"} else "remote"
        location = "remote" if storage == "remote" else runner_location(task)
        origin: dict[str, str | bool] = {
            "task_source": source,
            "task_storage": storage,
            "runner_location": location,
            "local_process_verified": False,
        }
        if storage == "remote":
            origin["display_name"] = os.path.basename(task_dir)
            origin["task_source_host"] = device_folder_host(source)
        if (
            task.get("status") == "running" and location != "remote"
            and (location == "unknown" or lease_expired is not False)
            and cls._local_run_process_is_alive(task, location)
        ):
            origin["local_process_verified"] = True
        return origin

    @classmethod
    def _local_run_process_is_alive(cls, task: Dict[str, Any], location: str) -> bool:
        attempt_id = str(task.get("_attempt_id") or "")
        if location != "local" and not attempt_id:
            return False
        identity = task.get("_current_process_identity")
        pid, created_at = identity if identity is not None else cls._current_process_identity(task)
        if not pid or cls._verified_run_process_time(task, pid, created_at) is None or not is_pid_running(pid):
            return False
        # A matching PID and timestamp alone cannot disambiguate a legacy
        # record copied from another machine with the same hostname.
        return location == "local" or process_environment_matches(pid, {
            ENV_KEY_RUN_ATTEMPT_ID: attempt_id,
            ENV_KEY_RUN_INDEX: str(task["run_index"]),
        })

    @staticmethod
    def _runner_lease_expired(task: Dict[str, Any]) -> bool | None:
        """Describe the recorded lease using server time, never infer task death."""
        if task.get("status") not in {"running", "queued"}:
            return None
        raw_deadline = task.get("lease_until")
        if raw_deadline is None:
            return None
        try:
            deadline = float(raw_deadline)
        except (TypeError, ValueError, OverflowError):
            return None
        # Keep the public status and scheduler ownership checks on the same
        # boundary.  ``_lease_active`` treats an equal deadline as inactive,
        # so the API must report it as expired too.  This avoids a transient
        # running/expired disagreement when a heartbeat and a reader observe
        # the lease at exactly the same timestamp.
        return deadline <= time.time() if math.isfinite(deadline) and deadline > 0 else None

    @staticmethod
    @overload
    def serialize_task(
        task: None, *, summary: bool = False, compact: bool = False, include_tracks: bool = True,
    ) -> None: ...

    @staticmethod
    @overload
    def serialize_task(
        task: Dict[str, Any], *, summary: bool = False, compact: bool = False, include_tracks: bool = True,
    ) -> Dict[str, Any]: ...

    @staticmethod
    def serialize_task(
        task: Dict[str, Any] | None, *, summary: bool = False, compact: bool = False,
        include_tracks: bool = True,
    ) -> Dict[str, Any] | None:
        """Return a detached task copy suitable for APIs and read-only consumers."""
        if task is None:
            return None
        if summary:
            lease_expired = TaskManager._runner_lease_expired(task)
            origin = TaskManager._task_origin(task, lease_expired=lease_expired)
            if compact:
                task = {key: value for key, value in task.items() if key not in TaskManager._COMPACT_SUMMARY_OMIT_FIELDS}
            return {
                "dir": str(task.get("dir", "")).replace("\\", "/"),
                "task_identity": task.get("task_identity"),
                "name": task.get("name", ""),
                "status": task.get("status", "pending"),
                "created_at": task.get("created_at"),
                "config": {},
                "config_text": "",
                "config_file": task.get("config_file", ""),
                "log": "",
                "progress": task.get("progress", 0.0),
                "env": dict(task.get("env", {}) or {}),
                "gpu_queue": task.get("gpu_queue"),
                "pinned": task.get("pinned", False),
                "task_order": task.get("task_order"),
                "script": task.get("script"),
                "task_kind": task.get("task_kind"),
                "command_mode": task.get("command_mode"),
                "cmd": copy.deepcopy(task.get("cmd")),
                "workdir": task.get("workdir"),
                "shell_executable": task.get("shell_executable"),
                "shell_kind": task.get("shell_kind"),
                "start_times": list(task.get("start_times", []) or []),
                "finish_times": list(task.get("finish_times", []) or []),
                "pids": list(task.get("pids", []) or []),
                "pid_create_times": list(task.get("pid_create_times", []) or []),
                "run_statuses": list(task.get("run_statuses", []) or []),
                "durations": list(task.get("durations", []) or []),
                "exit_codes": list(task.get("exit_codes", []) or []),
                "source_states": list(task.get("source_states", []) or []),
                "run_environments": copy.deepcopy(list(task.get("run_environments", []) or [])),
                "metric_warnings": copy.deepcopy(task.get("metric_warnings", {})),
                "records": [],
                "tracks": [],
                "notes": task.get("notes", ""),
                "notes_revision": task.get("notes_revision", ""),
                "record_notes_start": task.get("record_notes_start"),
                "run_index": task.get("run_index", 0),
                "queued_at": task.get("queued_at"),
                "runner_host": task.get("runner_host"),
                **origin,
                "lease_until": task.get("lease_until"),
                "lease_heartbeat": task.get("lease_heartbeat"),
                "cancel_requested_at": task.get("cancel_requested_at"),
                "runner_lease_expired": lease_expired,
                "gpu_wait": TaskManager._serialized_gpu_wait(task),
                "preview_text": task.get("preview_text", ""),
                "search_text": task.get("search_text", ""),
                "_load_error": task.get("_load_error"),
            }
        full_snapshot = TaskManager._snapshot_task_for_api(task, summary=False, include_tracks=include_tracks)
        full_snapshot["config"] = to_container(
            full_snapshot.get("config", {}) or {},
            resolve=False,
        )
        return TaskManager._finalize_full_task_snapshot(full_snapshot, include_tracks=include_tracks)

    def active_task_count(self, *, for_operation: Literal["upgrade", "restart"] | None = None) -> int:
        """Count cached active work without copying task payloads."""
        current_pid = str(os.getpid()) if for_operation == "restart" else ""
        with self._lock:
            count = 0
            for task in self.tasks:
                if not task:
                    continue
                status = normalize_task_status(task.get("status", ""))
                if status not in ("queued", "running") or task_storage_scope(task.get("dir", "")) == "remote":
                    continue
                location = runner_location(task, self.runner_host) if for_operation else None
                if location == "remote":
                    continue
                # A UI-only restart cannot stop an already-running task
                # owned by a separate local process. Queued work can still
                # be picked up by this manager when its previous lease ends.
                if for_operation == "restart" and status == "running" and location == "local":
                    owner, _, token = str(task.get("runner_id") or "").rpartition(":")
                    host, _, pid = owner.rpartition(":")
                    if (
                        host == self.runner_host and token and 0 < len(pid) <= 10
                        and pid.isascii() and pid.isdecimal() and pid[0] != "0" and pid != current_pid
                    ):
                        continue
                count += 1
            return count or int(bool(self.is_processing))

    def local_activity_counts(self) -> dict[str, int]:
        """Count recent activity from this execution device for the Home page."""
        counts = {"running": 0, "queued": 0}
        now = time.time()
        with self._lock:
            for task in self.tasks:
                if (not task or task.get("status") not in counts or not self._lease_active(task, now=now)
                        or task_storage_scope(task.get("dir", "")) == "remote"):
                    continue
                if runner_location(task, self.runner_host) == "local" or self._is_current_runner(task):
                    counts[task["status"]] += 1
        return counts

    def list_tasks(self, *, summary: bool = False) -> List[Dict[str, Any]]:
        """Return detached copies of the current task list."""
        with self._lock:
            snapshots = [
                self._snapshot_task_for_api(task, summary=summary)
                for task in self.tasks
            ]
        return [
            serialized
            for serialized in (
                self.serialize_task(snapshot, summary=True)
                if summary
                else self._finalize_full_task_snapshot(snapshot)
                for snapshot in snapshots
                if snapshot is not None
            )
            if serialized is not None
        ]

    def task_sources(self) -> list[dict[str, str]]:
        return [
            {"id": "shared", "host": ""},
            {"id": "local", "host": self.runner_host},
            *({"id": folder, "host": device_folder_host(folder)}
              for folder in map(os.path.basename, self._remote_roots)),
        ]

    def get_task(
        self, identifier: str, *, summary: bool = False, compact: bool = False, include_tracks: bool = True,
    ) -> Dict[str, Any] | None:
        """Return a detached task copy by name."""
        with self._lock:
            snapshot = self._snapshot_task_for_api(
                self._tasks_by_name.get(identifier),
                summary=summary, compact=compact, include_tracks=include_tracks,
            )
        if summary:
            return self.serialize_task(snapshot, summary=True, compact=compact)
        return self._finalize_full_task_snapshot(snapshot, include_tracks=include_tracks) if snapshot is not None else None

    def get_running_log_sources(self, task_names: list[str]) -> dict[str, tuple[str, int]]:
        """Look up current run logs without refreshing task metadata or probing PIDs."""
        with self._lock:
            return {
                name: (task["dir"], run_index)
                for name in task_names
                if (task := self._tasks_by_name.get(name)) is not None and task.get("status") == "running"
                and isinstance(run_index := task.get("run_index"), int) and run_index > 0
            }

    def get_task_summary_page(
        self,
        *,
        query: str = "",
        status: str = "All",
        offset: int = 0,
        limit: int = 50,
        sort_mode: str = "priority",
        search_field: str = "all",
    ) -> tuple[List[Dict[str, Any]], int, Dict[str, int]]:
        """Return a page of detached task summaries with workspace counts."""
        return self.get_task_page(
            query=query, status=status, offset=offset, limit=limit,
            sort_mode=sort_mode, search_field=search_field, summary=True,
        )

    def get_task_page(
        self,
        *,
        query: str = "",
        status: str = "All",
        offset: int = 0,
        limit: int = 50,
        sort_mode: str = "priority",
        search_field: str = "all",
        summary: bool = False,
        compact: bool = False,
        sources: set[str] | None = None,
        literal_name: tuple[SearchQuery, SearchBudget] | None = None,
    ) -> tuple[List[Dict[str, Any]], int, Dict[str, int]]:
        """Select a page under the lock, copying payloads only for its tasks."""
        safe_offset = max(0, int(offset))
        safe_limit = max(0, int(limit))
        with self._lock:
            ordered, status_counts = self._get_task_page_index_locked(
                sort_mode, status, query=query, search_field=search_field,
                sources=frozenset(sources) if sources is not None else None,
                include_payload=not summary or search_field in {"config", "script"},
            )
            matches: list[tuple[str, int]] = []
            if literal_name:
                # Only a literal substring on bounded names runs here. Reuse the
                # list index and leave notes, configs and regexes out of the lock.
                matcher, budget = literal_name
                needle, = matcher.needles
                total = 0
                selected = []
                for task in ordered:
                    if matcher.cancelled is not None and matcher.cancelled.is_set():
                        raise CancelledError()
                    name = str(task.get("display_name") or task["name"])
                    count = matcher.normalize(name).count(needle)
                    if not count:
                        continue
                    count = budget.take(count)
                    if total >= safe_offset and (not safe_limit or len(selected) < safe_limit):
                        selected.append(task)
                        matches.append((name, count))
                    total += 1
                    if budget.limit_hit:
                        break
            else:
                total = len(ordered)
                selected = (
                    ordered[safe_offset:safe_offset + safe_limit]
                    if safe_limit else ordered[safe_offset:]
                )
            snapshots = [
                self._snapshot_task_for_api(task, summary=summary, compact=compact)
                for task in selected
            ]
        items = [
            self.serialize_task(snapshot, summary=True, compact=compact)
            if summary else self._finalize_full_task_snapshot(snapshot)
            for snapshot in snapshots
        ]
        if literal_name:
            for item, (name, count) in zip(items, matches, strict=True):
                result = build_task_search_result(
                    {"name": name}, query, search_field="name", matcher=literal_name[0], max_count=count,
                )
                item["search_matches"] = result["matches"]
                item["search_match_count"] = result["match_count"]
        return items, total, status_counts

    def result_page(
        self, offset: int, limit: int, *, sources: set[str] | None, brief: bool,
    ) -> tuple[list[dict], int, str]:
        """Copy just the result fields. Never load config, logs, or track points."""
        fields = ("name", "status", "run_index", "metric_warnings", "_load_error")
        if not brief:
            fields += ("start_times", "finish_times", "run_statuses", "durations", "exit_codes",
                       "records", "checkpoints", "track_store")
        with self._lock:
            ordered, _ = self._get_task_page_index_locked(
                "name_asc", "All", sources=frozenset(sources) if sources is not None else None,
                include_payload=False,
            )
            # Offsets can silently shift after a pin or a same-size replacement.
            # Compute once per ordered index. Routine status updates keep the same token.
            if self._result_order is None or self._result_order[0] is not ordered:
                stamp = hash(tuple((t["name"], t.get("task_identity")) for t in ordered))
                self._result_order = ordered, str(stamp)
            # Manager updates replace these fields, never mutate nested record values.
            return [
                {key: task[key] for key in fields if key in task}
                for task in ordered[offset:offset + limit]
            ], len(ordered), self._result_order[1]

    def _invalidate_task_page_cache_locked(self) -> None:
        """Discard only derived list indexes; callers hold the registry lock."""
        self._task_page_cache.clear()
        self._result_order = None
        self._task_page_populations.clear()
        self._task_page_source = self.tasks
        self._task_page_source_size = len(self.tasks)

    def _get_task_page_index_locked(
        self, sort_mode: str, status: str,
        *, query: str = "", search_field: str = "all", include_payload: bool = True,
        sources: frozenset[str] | None = None,
    ) -> tuple[list[Dict[str, Any]], Dict[str, int]]:
        """Reuse bounded ordered views across pages and API payload formats."""
        if sort_mode not in TASK_SORT_MODES:
            raise ValueError(f"Unknown task sort mode: {sort_mode}")
        if self.tasks is not self._task_page_source or len(self.tasks) != self._task_page_source_size:
            self._invalidate_task_page_cache_locked()
        population = self._task_page_populations.get(sources)
        if population is None:
            tasks = self.tasks if sources is None else [
                task for task in self.tasks if task and task_source(task.get("dir", "")) in sources
            ]
            counts = dict.fromkeys(
                ("pending", "queued", "running", "completed", "failed", "cancelled"), 0,
            )
            for task in tasks:
                if task is not None:
                    task_status = str(
                        normalize_task_status(task.get("status", "pending")) or "pending"
                    ).strip().lower()
                    counts[task_status] = counts.get(task_status, 0) + 1
            population = tasks, counts
            self._task_page_populations[sources] = population
            if len(self._task_page_populations) > _TASK_PAGE_CACHE_SIZE:
                self._task_page_populations.popitem(last=False)
        self._task_page_populations.move_to_end(sources)
        tasks, counts = population
        status_text = str(status or "").strip()
        status_key = "All" if status_text.lower() == "all" else status_text.lower()
        key = (sort_mode, status_key, sources)
        ordered = self._task_page_cache.get(key)
        if ordered is None:
            all_key = (sort_mode, "All", sources)
            ordered = self._task_page_cache.get(all_key)
            if ordered is None:
                candidates = [
                    task for task in tasks
                    if task is not None and task_status_matches(
                        normalize_task_status(task.get("status", "pending")) or "pending", status_key,
                    )
                ]
                if query:
                    # A cold selective search should sort its matches only.
                    # Once a list index exists, searches reuse its order below.
                    matches = filter_tasks_by_search_field(
                        candidates, query, search_field=search_field, include_payload=include_payload,
                    )
                    return sort_tasks_for_manager(matches, sort_mode), dict(counts)
                # Likewise, the first active-only request need not sort a
                # workspace full of historical tasks before returning its page.
                ordered = sort_tasks_for_manager(candidates, sort_mode)
            elif status_key != "All":
                ordered = [
                    task for task in ordered
                    if task_status_matches(normalize_task_status(task.get("status", "pending")) or "pending", status_key)
                ]
            self._task_page_cache[key] = ordered
            while len(self._task_page_cache) > _TASK_PAGE_CACHE_SIZE:
                self._task_page_cache.popitem(last=False)
        self._task_page_cache.move_to_end(key)
        # Filtering stays live: configs may have dynamic resolvers, and
        # editable text/env fields do not invalidate the shared sort index.
        if query:
            ordered = filter_tasks_by_search_field(
                ordered, query, search_field=search_field, include_payload=include_payload,
            )
        return ordered, dict(counts)

    _SEARCH_VIEW_DEFAULTS = {
        "dir": "", "name": "", "status": "pending", "pinned": None,
        "task_order": None, "created_at": None, "notes": "", "search_text": "",
        "task_kind": None, "config_text": "",
    }
    _SEARCH_CONFIG_MISSING = object()

    def _get_task_search_view_locked(
        self,
        name: str,
        task: Dict[str, Any],
    ) -> Mapping[str, Any]:
        """Return one cached view while the registry lock is held."""
        scalars = tuple(
            task.get(key, default)
            for key, default in self._SEARCH_VIEW_DEFAULTS.items()
        )
        starts = tuple((task.get("start_times") or ())[-1:])
        finishes = tuple((task.get("finish_times") or ())[-1:])
        display_name = task.get("display_name")
        config = task.get("config", self._SEARCH_CONFIG_MISSING)
        env_items = tuple((task.get("env") or {}).items())
        # Equal numbers/bools can have different searchable text.
        value_types = tuple(map(type, scalars + starts + finishes)) + tuple(
            type(value) for pair in env_items for value in pair
        )
        identity = (
            task.get("_registry_revision", 0),
            task.get("_info_signature"),
            id(task) if task.get("_info_signature") is None else None,
        )
        signature = (
            scalars, display_name, starts, finishes, id(config), env_items, value_types,
            identity,
        )
        previous = self._search_view_cache.get(name)
        if previous is None or signature != previous[0]:
            view = MappingProxyType({
                **dict(zip(self._SEARCH_VIEW_DEFAULTS, scalars, strict=True)),
                "start_times": starts, "finish_times": finishes,
                "config": {} if config is self._SEARCH_CONFIG_MISSING else config,
                "env": MappingProxyType(dict(env_items)),
                **({"display_name": display_name} if display_name else {}),
            })
            previous = (signature, view)
            if not self._shutdown_event.is_set():
                self._search_view_cache[name] = previous
        return previous[1]

    def _get_task_search_view(self, name: str) -> Mapping[str, Any] | None:
        """Return one current search view without scanning other tasks."""
        with self._lock:
            task = self._tasks_by_name.get(name)
            if task is None:
                return None
            return self._get_task_search_view_locked(name, task)

    def _get_task_search_views(self) -> Dict[str, Mapping[str, Any]]:
        """Reuse unchanged metadata; each request owns its outer mapping.

        Compare source values under the registry lock, including in-place env
        edits and timestamp tails. Views freeze these containers, while config
        retains the reference semantics of get_task_search_snapshots().
        """
        with self._lock:
            return {
                str(task.get("name", "")): self._get_task_search_view_locked(name, task)
                for name, task in self._tasks_by_name.items()
            }

    def get_task_search_snapshots(self, task_names: List[str] | None = None) -> Dict[str, Dict[str, Any]]:
        """Capture search/sort metadata without copying every task's run history."""
        with self._lock:
            snapshots = [
                {
                    "dir": task.get("dir", ""),
                    "name": task.get("name", ""),
                    "status": task.get("status", "pending"),
                    **{key: task.get(key) for key in ("pinned", "task_order", "created_at")},
                    **{key: list((task.get(key) or [])[-1:]) for key in ("start_times", "finish_times")},
                    "notes": task.get("notes", ""),
                    "env": dict(task.get("env", {}) or {}),
                    "search_text": task.get("search_text", ""),
                    **({"display_name": task["display_name"]} if task.get("display_name") else {}),
                    "task_kind": task.get("task_kind"),
                    "config": task.get("config", {}),
                    "config_text": task.get("config_text", ""),
                }
                for name in (task_names if task_names is not None else self._tasks_by_name)
                if (task := self._tasks_by_name.get(name)) is not None
            ]
        return {str(task.get("name", "")): task for task in snapshots}

    def get_task_search_results(
        self,
        task_names: List[str],
        query: str,
        *,
        search_field: str = "all",
    ) -> Dict[str, TaskSearchResult]:
        """Return bounded contexts and counts for a page of in-memory tasks."""
        return {
            name: build_task_search_result(task, query, search_field=search_field)
            for name, task in self.get_task_search_snapshots(task_names).items()
        }

    def scan_disk_async(self) -> None:
        """Run a full disk scan in the background."""

        def _job() -> None:
            self.scan_disk()
            self.trigger_update()

        threading.Thread(target=_job, daemon=True).start()

    def scan_disk(self) -> None:
        """Fully rebuild the in-memory task list from disk."""
        self._legacy_queue_in_git.cache_clear()
        if not self.tasks_dir or not os.path.exists(self.tasks_dir):
            logger.warning("root_dir does not exist: %s", self.tasks_dir)
            with self._lock:
                self.tasks = []
                self._rebuild_indexes_locked()
                self.is_processing = False
                self._disk_scan_complete = True
            return

        with self._lock:
            known_tasks = {
                name: (task, task.get("_registry_revision", 0))
                for name, task in self._tasks_by_name.items()
            }
        scan_ok, subdirs = self._scan_task_dir_names()
        if not scan_ok:
            logger.debug("scan_disk skipped; could not list task directories under %s", self.tasks_dir)
            with self._lock:
                self._disk_scan_complete = True
            return

        new_tasks = self._load_task_dirs(subdirs)

        with self._lock:
            concurrent_change = (
                set(self._tasks_by_name) != set(known_tasks)
                or any(
                    self._tasks_by_name[name] is not task
                    or task.get("_registry_revision", 0) != revision
                    for name, (task, revision) in known_tasks.items()
                    if name in self._tasks_by_name
                )
            )
            if not concurrent_change:
                for task in new_tasks:
                    self._preserve_queue_dispatch_mode(task, self._tasks_by_name.get(task["name"]))
                self.tasks = new_tasks
                self._rebuild_indexes_locked()
                self._recompute_processing_flag_locked()
            unchanged_names = [
                name for name, (task, revision) in known_tasks.items()
                if self._tasks_by_name.get(name) is task
                and task.get("_registry_revision", 0) == revision
            ] if concurrent_change else []
            self._disk_scan_complete = True
        if concurrent_change:
            self.sync_task_dirs_from_disk()
            if unchanged_names:
                self.refresh_from_disk(task_ids=unchanged_names)
            logger.debug("scan_disk reconciled concurrent task changes")
            return
        logger.debug("scan_disk completed: %d tasks found", len(new_tasks))

    def _list_task_dir_names(self) -> list[str]:
        """Return task folder names ordered by directory mtime, newest first."""
        _ok, names = self._scan_task_dir_names()
        return names

    def task_directory(self, name: str) -> str:
        """Resolve an observable task, including folders created since the last scan."""
        if validate_task_name(name):
            raise ValueError("Invalid task name")
        if path := self._scanned_paths.get(name):
            return path
        if len(self._task_roots) > 1:
            local = os.path.join(self._task_roots[-1], name)
            if os.path.isdir(local):
                return local
        shared = os.path.join(self.tasks_dir, name)
        if not self._disk_scan_complete and name.endswith(")") and not os.path.isdir(shared):
            # Only a disambiguated label, e.g. "train (shared)", needs the
            # directory index on a cold lookup. Never load other task payloads.
            self._scan_task_dir_names()
            return self._scanned_paths.get(name, shared)
        return shared

    def _load_task_dirs(
        self,
        names: list[str],
        *,
        raise_on_error: bool = False,
    ) -> list[Dict[str, Any]]:
        """Load in disk order, using threads when samples indicate sustained I/O waits."""
        if not names:
            return []
        root = _workspace_abspath(self.tasks_dir)
        resolved_root: dict[str, str | None] = {root: None}
        try:
            validate_task_directory(root, _resolved_paths=resolved_root)
            boundary = resolved_root[root]
        except (OSError, ValueError):
            # Preserve per-task missing-file and strict error behavior.
            boundary = None

        def load(name: str) -> Dict[str, Any] | None:
            return self._load_task_dir(
                name, raise_on_error=raise_on_error, _tasks_root_boundary=boundary,
            )

        results = map_disk_reads(names, load)
        return [task for task in results if task is not None]

    def _scan_task_dir_names(
        self,
        *,
        raise_on_error: bool = False,
        local_paths: dict[str, str] | None = None,
    ) -> tuple[bool, list[str]]:
        """List tasks by mtime. A local_paths sink requests only schedulable roots."""
        if not self.tasks_dir:
            return True, []

        try:
            def inspect_entry(entry: os.DirEntry) -> tuple[str, int] | None:
                if not entry.is_dir(follow_symlinks=False):
                    return None
                try:
                    # ``validate_workspace_directory(entry.path)`` below
                    # rechecks the complete managed ancestor chain,
                    # including ``self.tasks_dir``.  Revalidating the root
                    # separately for every child performs two extra lstat
                    # calls per task, which is costly on NFS/SMB workspaces.
                    validate_workspace_directory(entry.path)
                except ValueError as exc:
                    logger.warning("Ignoring unsafe task directory %s: %s", entry.path, exc)
                    return None
                try:
                    mtime_ns = entry.stat().st_mtime_ns
                except OSError:
                    mtime_ns = 0
                return entry.name, mtime_ns

            entries = []
            remote_roots = discover_device_roots(self.tasks_dir) if self._include_other_devices and local_paths is None else ()
            for root in (*reversed(self._task_roots), *remote_roots):
                if root != self.tasks_dir and not os.path.lexists(root):
                    continue
                validate_tasks_root(root)
                with os.scandir(root) as it:
                    candidates = [entry for entry in it if not entry.name.startswith(".")]
                    for result in map_disk_reads(candidates, inspect_entry):
                        if result:
                            name, mtime = result
                            entries.append((name, mtime, root))
            # A Git pull can introduce a common task with the name of a local one.
            physical_names = {name for name, _, root in entries if root not in remote_roots}
            paths: dict[str, str] = {}
            ordered = []
            for name, mtime, root in entries:
                label = name
                if label in paths or root in remote_roots:
                    folder = os.path.basename(root)
                    origin = folder[6:] if root in remote_roots else "shared"
                    label = self._qualify_task_name(name, origin, paths, physical_names)
                paths[label] = os.path.join(root, name)
                ordered.append((label, mtime))
            if local_paths is None:
                self._scanned_paths = paths
                self._remote_roots = remote_roots
            else:
                local_paths.update(paths)
            ordered.sort(key=lambda x: x[1], reverse=True)
            return True, [name for name, _ in ordered]
        except (OSError, ValueError) as exc:
            if raise_on_error:
                raise
            logger.debug("Could not list task directories under %s: %s", self.tasks_dir, exc)
            return False, []

    @staticmethod
    def _qualify_task_name(
        name: str, origin: str, used: Collection[str], reserved: Collection[str] = (),
    ) -> str:
        stem = name[:min(180, 190 - len(origin))]
        suffix = 1
        label = f"{stem} ({origin})"
        while label in used or label in reserved:
            suffix += 1
            label = f"{stem} ({origin} {suffix})"
        return label

    def sync_task_dirs_from_disk(self, *, raise_on_error: bool = False) -> bool:
        """Discover task folders created or removed by another Pyruns process."""
        if not self.tasks_dir and raise_on_error:
            raise ValueError("Tasks directory is not configured")
        if not self.tasks_dir or (
            not raise_on_error and not os.path.exists(self.tasks_dir)
        ):
            with self._lock:
                had_tasks = bool(self.tasks)
                self.tasks = []
                self._running_ids.clear()
                self._batch_running_ids.clear()
                self._rebuild_indexes_locked()
                self._recompute_processing_flag_locked()
                self._disk_scan_complete = True
            return had_tasks

        with self._lock:
            known_tasks = {
                name: (task, task.get("_registry_revision", 0))
                for name, task in self._tasks_by_name.items()
            }
        previous_roots = self._remote_roots
        scan_ok, disk_names = self._scan_task_dir_names(
            raise_on_error=raise_on_error,
        )
        if not scan_ok:
            return False

        disk_name_set = set(disk_names)
        known_names = set(known_tasks)
        relocated = {
            name for name in disk_name_set & known_names
            if name in self._scanned_paths and not self._same_task_dir(known_tasks[name][0]["dir"], self._scanned_paths[name])
        }
        missing_names = (known_names - disk_name_set) | relocated
        new_names = [name for name in disk_names if name not in known_names or name in relocated]
        if not missing_names and not new_names:
            return previous_roots != self._remote_roots

        new_tasks = self._load_task_dirs(new_names, raise_on_error=raise_on_error)
        if raise_on_error:
            loaded_names = {
                str(task.get("name", "") or "")
                for task in new_tasks
            }
            missing_metadata = [
                name
                for name in new_names
                if validate_task_name(name) is None and name not in loaded_names
            ]
            if missing_metadata:
                raise FileNotFoundError(
                    "Could not load task metadata for " + ", ".join(missing_metadata)
                )

        changed = False
        with self._lock:
            missing_current_names = {
                name for name in missing_names
                if self._tasks_by_name.get(name) is known_tasks[name][0]
                and known_tasks[name][0].get("_registry_revision", 0) == known_tasks[name][1]
            }
            if missing_current_names:
                before_count = len(self.tasks)
                self.tasks = [
                    task
                    for task in self.tasks
                    if task and task.get("name") not in missing_current_names
                ]
                self._clear_running_many_locked(missing_current_names)
                changed = changed or len(self.tasks) != before_count
                self._rebuild_indexes_locked()

            current_names = set(self._tasks_by_name)
            for task in reversed(new_tasks):
                task_name = str(task.get("name", "") or "")
                if task_name and task_name not in current_names:
                    self.tasks.insert(0, task)
                    current_names.add(task_name)
                    changed = True

            if changed:
                disk_order = {name: index for index, name in enumerate(disk_names)}
                self.tasks.sort(
                    key=lambda task: disk_order.get(
                        str((task or {}).get("name", "") or ""),
                        len(disk_order),
                    )
                )
                self._rebuild_indexes_locked()
                self._recompute_processing_flag_locked()
                self._disk_scan_complete = True
        return changed

    @staticmethod
    def _lease_until_value(info: Dict[str, Any]) -> float:
        try:
            return float(info.get("lease_until", 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    @classmethod
    def _lease_active(cls, info: Dict[str, Any], *, now: float | None = None) -> bool:
        return cls._lease_until_value(info) > (time.time() if now is None else now)

    def _is_foreign_live_runner(self, info: Dict[str, Any], *, check_expired_local: bool = False) -> bool:
        """Honor another runner's lease or inspect a known local runner PID."""
        runner_id = str(info.get("runner_id", "") or "")
        if not runner_id or runner_id == self.runner_id:
            return False
        lease_active = self._lease_active(info)
        if not lease_active and not check_expired_local:
            return False
        pid = self._local_runner_pid(info)
        return self._pid_may_exist(pid) if pid is not None else lease_active

    def _local_runner_pid(self, info: Dict[str, Any]) -> int | None:
        if runner_location(info, self.runner_host) != "local":
            return None
        parts = str(info.get("runner_id") or "").rsplit(":", 2)
        if len(parts) != 3 or parts[0] != self.runner_host or not parts[2]:
            return None
        try:
            pid = int(parts[1])
        except ValueError:
            return None
        return pid if pid > 0 else None

    @staticmethod
    def _pid_may_exist(pid: int) -> bool:
        try:
            return pid_exists(pid)
        except (OSError, OverflowError, ValueError):
            return True

    def _is_current_runner(self, info: Dict[str, Any]) -> bool:
        return info.get("runner_id") == self.runner_id and runner_location(info, self.runner_host) != "remote"

    def _queue_owned_elsewhere(
        self, info: Dict[str, Any], task_dir: str | None = None, *, for_cancellation: bool = False,
    ) -> bool:
        if task_storage_scope(task_dir or info.get("dir", "")) == "remote":
            return True
        if self._is_current_runner(info):
            return False
        if not any(info.get(key) for key in ("runner_id", "runner_host", "runner_device")):
            if not self._in_git_worktree:
                return False
            # Keep untracked legacy queues runnable. Always recheck the index
            # before mutating disk, even when scheduling used a cached answer.
            if task_dir is not None:
                return git_tracks_task(task_dir)
            return not info.get("dir") or self._legacy_queue_in_git(info["dir"])
        if runner_location(info, self.runner_host) != "local":
            return True
        if for_cancellation and info.get("runner_id"):
            return self._is_foreign_live_runner(info)
        return self._lease_active(info)

    def _is_git_snapshot(self, info: Dict[str, Any], task_dir: str) -> bool:
        return task_storage_scope(task_dir) == "remote" or (
            self._in_git_worktree and not self._is_current_runner(info)
            and runner_location(info, self.runner_host) != "local"
            and git_tracks_task(task_dir)
        )

    def _should_kill_task_process(self, info: Dict[str, Any] | None) -> bool:
        """Only terminate processes this TaskManager explicitly claimed."""

        if not info:
            return False
        return self._is_current_runner(info)

    def _running_info_has_live_owner(self, info: Dict[str, Any]) -> bool:
        """Keep running state unless this host can prove its process exited.

        A lease is only a heartbeat, not proof that a child process stopped.
        In particular, another host cannot inspect the PID behind a shared
        NFS task record, and an absent legacy host field is equally
        inconclusive.
        """

        if not self._is_current_runner(info) and runner_location(info, self.runner_host) != "local":
            return True
        if self._is_foreign_live_runner(info, check_expired_local=True):
            return True
        pid, created_at = self._current_process_identity(info)
        if not pid:
            # Another runner may have spawned the child before its PID became visible on disk.
            return (
                bool(info.get("_attempt_id")) and not self._is_current_runner(info)
                and self._local_runner_pid(info) is not None
            )
        if created_at is None:
            return self._pid_may_exist(pid)
        if self._verified_run_process_time(info, pid, created_at) is not None:
            return True
        if not self._pid_may_exist(pid):
            return False
        # A retry may recover the creation time after a transient process read failure.
        actual = get_process_create_time(pid)
        return actual is None or process_create_times_match(actual, created_at)

    def _recover_task_result(
        self, task_dir: str, info: Dict[str, Any], *, persist: bool,
    ) -> tuple[Dict[str, Any], bool]:
        updated, recovered = recover_run_result(
            task_dir, info, read_only=lambda: not persist or self._is_git_snapshot(info, task_dir),
        )
        if recovered and not persist:
            # Continue checking the active record even if NFS caches its stat.
            updated["_terminal_write_pending"] = True
        return updated, recovered

    def _verified_local_orphan(self, info: Dict[str, Any]) -> bool:
        """Require both the local runner and the recorded workload to be gone."""
        if (
            not info.get("_attempt_id") or self._local_runner_pid(info) is None
            or self._lease_active(info)
        ):
            return False
        pid, _ = self._current_process_identity(info)
        return pid is not None and not self._running_info_has_live_owner(info)

    def _queue_local_recovery(self, name: str, task_dir: str, info: Dict[str, Any]) -> None:
        with self._lock:
            self._pending_local_recoveries[task_dir] = (
                name, info["runner_id"], active_task_run_index(info), info["_attempt_id"],
            )

    def _publish_next_local_recovery(self) -> None:
        """Publish a local exit result in the watcher, outside request and registry locks."""
        with self._lock:
            if not self._pending_local_recoveries:
                return
            task_dir = next(iter(self._pending_local_recoveries))
            pending = self._pending_local_recoveries.pop(task_dir)
        name, runner, run_index, attempt = pending

        def matches(info: Dict[str, Any]) -> bool:
            return (
                info.get("status") == "running" and info.get("runner_id") == runner
                and active_task_run_index(info) == run_index and task_attempt_matches(info, attempt)
                and runner_location(info, self.runner_host) == "local"
            )

        def finalize(info: Dict[str, Any]) -> None:
            if not matches(info) or not self._verified_local_orphan(info):
                raise TaskStateConflict("Run changed before recovery")
            self._apply_terminal_status_to_info(
                info, run_index=run_index, finish_now="",
                final_status="cancelled" if info.get("cancel_requested_at") else "failed",
            )

        try:
            info = load_task_metadata(task_dir, raise_error=True)
            if not matches(info):
                return
            # The worker may have saved its real exit result before disappearing.
            _, recovered = self._recover_task_result(task_dir, info, persist=True)
            if not recovered:
                if not self._verified_local_orphan(info):
                    return
                update_task_metadata(task_dir, finalize, timeout_sec=1.0)
        except (FileNotFoundError, TaskStateConflict, ValueError):
            return
        except OSError as exc:
            logger.debug("Could not save recovered state for %s yet: %s", name, exc)
            with self._lock:
                self._pending_local_recoveries.setdefault(task_dir, pending)
            return
        self.invalidate_ui_snapshot([name])
        self.refresh_from_disk(task_ids=[name], check_payload=False)
        self.trigger_update()

    def _reconcile_unowned_task_info(
        self,
        task_name: str,
        task_dir: str,
        info: Dict[str, Any],
        *,
        raise_on_error: bool = False,
        persist: bool | None = None,
    ) -> tuple[Dict[str, Any], bool]:
        if persist is None:
            persist = not self.read_only_refresh
        recorded = info
        try:
            info, recovered = self._recover_task_result(task_dir, info, persist=persist)
        except (OSError, ValueError) as exc:
            if raise_on_error:
                raise
            return self._info_with_pending_terminal_write(
                info, f"Could not {'persist final task metadata' if persist else 'read final task result'}: {exc}",
            ), True
        if recovered:
            if (
                not persist and self._publish_local_results and recorded.get("_attempt_id")
                and self._local_runner_pid(recorded) is not None and task_storage_scope(task_dir) != "remote"
            ):
                self._queue_local_recovery(task_name, task_dir, recorded)
            return info, True
        reconcile_running = (
            self.owns_task_lifecycle
            if self.reconcile_unowned_running is None
            else self.reconcile_unowned_running
        )
        status = normalize_task_status(info.get("status"))
        if (
            not reconcile_running or task_storage_scope(task_dir) == "remote"
            or status not in {"running", "queued"}
            or task_name in self._running_ids
        ):
            return info, False
        if status == "queued":
            if not info.get("cancel_requested_at") or self._queue_owned_elsewhere(info, task_dir, for_cancellation=True):
                return info, False
        elif not persist and self._publish_local_results and info.get("_attempt_id"):
            if self._verified_local_orphan(info):
                self._queue_local_recovery(task_name, task_dir, info)
            return info, False
        elif self._running_info_has_live_owner(info):
            return info, False

        if not persist:
            # A viewer can show a verified local exit. Its observation time is
            # not the process exit time. Only a writer finalizes the disk record.
            observed = copy.deepcopy(info)
            self._apply_terminal_status_to_info(
                observed, run_index=run_slot_count(info), finish_now="",
                final_status="cancelled" if info.get("cancel_requested_at") else "failed",
            )
            observed["_terminal_write_pending"] = True
            return observed, True

        try:
            self._mark_failed_on_disk(
                {"name": task_name, "dir": task_dir, "run_index": run_slot_count(info)},
                lock_timeout_sec=_STOP_TASK_STATE_TIMEOUT_SEC,
                expected_statuses={status},
                require_no_live_owner=True,
                expected_runner_id=str(info.get("runner_id", "") or ""),
                expected_run_index=active_task_run_index(info),
                expected_attempt_id=str(info.get("_attempt_id", "") or ""),
                final_status="cancelled" if status == "queued" else "failed",
            )
        except (TaskClaimConflict, TaskStateConflict):
            updated = load_task_metadata(task_dir) or info
            return updated, False
        except (OSError, ValueError) as exc:
            if raise_on_error:
                raise
            return self._info_with_pending_terminal_write(
                info, f"Could not persist final task metadata: {exc}",
            ), True
        updated = load_task_metadata(task_dir) or info
        logger.warning("%s: no live local owner for %s task; marked %s", task_name, status, updated.get("status"))
        return updated, True

    def _info_with_pending_terminal_write(self, info: Dict[str, Any], message: str) -> Dict[str, Any]:
        """Keep the shared status authoritative while a terminal write retries."""
        pending = copy.deepcopy(info)
        pending["_load_error"] = message
        pending["_terminal_write_pending"] = True
        return pending

    def persist_observed_completion(self, task_name: str) -> None:
        """Reconcile a displayed terminal result before an explicit task mutation."""
        if not self.read_only_refresh:
            return
        with self._lock:
            task = self._tasks_by_name.get(task_name)
            if not task or not task.get("_terminal_write_pending"):
                return
            task_dir = task["dir"]
        info = load_task_metadata(task_dir, raise_error=True)
        self._reconcile_unowned_task_info(task_name, task_dir, info, persist=True, raise_on_error=True)

    def observe_task_info(self, name: str, task_dir: str, info: Dict[str, Any]) -> Dict[str, Any]:
        """Resolve a fresh read for CLI, reports and run comparisons."""
        if info.get("status") not in {"running", "queued"}:
            return info
        return self._reconcile_unowned_task_info(name, task_dir, info, persist=False, raise_on_error=True)[0]

    @staticmethod
    def _same_task_dir(left: str | None, right: str | None) -> bool:
        if not left or not right:
            return False
        return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))

    @staticmethod
    def _directory_identity(path: str) -> tuple[int, int] | None:
        """Return the identity of one directory without following a link."""

        try:
            value = os.lstat(path)
        except OSError:
            return None
        return int(value.st_dev), int(value.st_ino)

    @classmethod
    def _task_identity_token(cls, path: str) -> str | None:
        identity = cls._directory_identity(path)
        return f"{identity[0]}:{identity[1]}" if identity is not None else None

    @classmethod
    def _require_task_identity(cls, task_dir: str, expected_identity: str | None) -> tuple[int, int] | None:
        identity = cls._directory_identity(task_dir)
        token = f"{identity[0]}:{identity[1]}" if identity is not None else None
        if expected_identity is not None and token != expected_identity:
            raise TaskStateConflict("Task identity changed since it was loaded. Reload the task before saving.")
        return identity

    def _namespace_operation_is_live(self, operation: Any) -> bool:
        """Return whether a task-directory move marker still has a live owner."""
        return namespace_operation_is_live(operation, local_host=self.runner_host)

    def _guard_namespace_operation(self, info: Dict[str, Any]) -> None:
        """Reject a live directory move and discard a stale marker atomically."""

        operation = info.get(_NAMESPACE_OPERATION_KEY)
        if operation is None:
            return
        if self._namespace_operation_is_live(operation):
            kind = str(operation.get("kind", "move") or "move")
            raise TaskStateConflict(f"task directory is being prepared for {kind}")
        info.pop(_NAMESPACE_OPERATION_KEY, None)

    def _begin_namespace_operation(
        self,
        task_dir: str,
        task_name: str,
        *,
        kind: str,
        expected_run_index: int,
        expected_identity: tuple[int, int],
        expected_attempt_id: str | None = None,
    ) -> str:
        """Reserve one inactive task directory against concurrent reruns."""

        token = secrets.token_hex(16)
        operation = {
            "kind": str(kind),
            "token": token,
            "host": self.runner_host,
            "pid": os.getpid(),
            "pid_create_time": get_process_create_time(os.getpid()),
            "expires_at": time.time() + _NAMESPACE_OPERATION_LEASE_SEC,
        }

        record_runner_device(operation)

        def _apply(info: Dict[str, Any]) -> None:
            if self._directory_identity(task_dir) != expected_identity:
                raise TaskStateConflict("task directory identity changed before move")
            self._guard_namespace_operation(info)
            if str(info.get("name", "") or "") != task_name:
                raise TaskStateConflict("task name changed before directory move")
            status = str(info.get("status", "") or "").lower()
            if status in {"queued", "running"}:
                raise TaskStateConflict("task became active before directory move")
            if active_task_run_index(info) != int(expected_run_index):
                raise TaskStateConflict("task run changed before directory move")
            if not task_attempt_matches(info, expected_attempt_id):
                raise TaskStateConflict("task attempt changed before directory move")
            info[_NAMESPACE_OPERATION_KEY] = operation

        update_task_metadata(task_dir, _apply)
        return token

    def _require_namespace_operation(
        self,
        task_dir: str,
        info: Dict[str, Any],
        token: str,
        expected_identity: tuple[int, int],
    ) -> None:
        """Require both the original directory and this caller's move marker."""
        if self._directory_identity(task_dir) != expected_identity:
            raise TaskStateConflict("task directory identity changed during move")
        operation = info.get(_NAMESPACE_OPERATION_KEY)
        if not isinstance(operation, dict) or operation.get("token") != token:
            raise TaskStateConflict("task directory move marker changed")

    def _finish_namespace_operation(
        self,
        task_dir: str,
        token: str,
        *,
        expected_identity: tuple[int, int],
        new_name: str | None = None,
    ) -> Dict[str, Any]:
        """Clear only the caller's move marker and optionally commit a new name."""

        def _apply(info: Dict[str, Any]) -> None:
            self._require_namespace_operation(task_dir, info, token, expected_identity)
            if new_name is not None:
                info["name"] = new_name
            info.pop(_NAMESPACE_OPERATION_KEY, None)

        return update_task_metadata(task_dir, _apply)

    def _rollback_namespace_operation(
        self,
        task_dir: str,
        token: str,
        *,
        expected_identity: tuple[int, int],
    ) -> None:
        """Best-effort cleanup after a task-directory move does not complete."""

        def _apply(info: Dict[str, Any]) -> None:
            self._require_namespace_operation(task_dir, info, token, expected_identity)
            info.pop(_NAMESPACE_OPERATION_KEY, None)

        try:
            update_task_metadata(task_dir, _apply)
        except (OSError, TypeError, ValueError, TaskStateConflict):
            pass

    def _refresh_memory_task_from_disk_info(
        self,
        task_name: str,
        task_dir: str,
        info: Dict[str, Any],
    ) -> None:
        """Refresh one in-memory task after a disk-side state race is detected."""

        with self._lock:
            current = self._tasks_by_name.get(task_name)
            if not current or not self._same_task_dir(str(current.get("dir", "") or ""), task_dir):
                return
            self._apply_info_to_task(current, info)
            status = str(current.get("status", "") or "").lower()
            if status != "running" or not self._is_current_runner(info):
                self._clear_running_locked(task_name)
                self.gpu_scheduler.release(task_name)
            self._recompute_processing_flag_locked()

    @staticmethod
    def _stat_signature(stat: os.stat_result) -> tuple[int, ...]:
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)

    @staticmethod
    def _payload_signature(task_dir: str, config_file: str) -> TaskPayloadSignature | None:
        """Detect edits to a task payload independently of task_info.json."""
        return read_task_payload_signature(task_dir, config_file)

    def _probe_refresh_task(
        self,
        task: Dict[str, Any],
        *,
        check_payload: bool,
    ) -> tuple[os.stat_result | None, tuple[int, ...] | None, bool, Exception | None]:
        try:
            info_stat = os.stat(os.path.join(task["dir"], TASK_INFO_FILENAME))
            info_signature = self._stat_signature(info_stat)
            payload_changed = check_payload and (
                self._payload_signature(task["dir"], task.get("config_file", ""))
                != task.get("_payload_signature")
                or (
                    task.get("task_kind") == TASK_KIND_SHELL
                    and not task.get("_config_file_explicit")
                    and resolve_task_config_file(
                        {"task_kind": TASK_KIND_SHELL}, task_dir=task["dir"],
                    ) != task.get("config_file")
                )
            )
            return info_stat, info_signature, payload_changed, None
        except Exception as exc:
            return None, None, False, exc

    def _load_task_dir(
        self,
        dir_name: str,
        *,
        raise_on_error: bool = False,
        _tasks_root_boundary: str | None = None,
    ) -> Dict[str, Any] | None:
        """Load one task folder into the normalized task dict shape."""
        if validate_task_name(dir_name) is not None:
            return None
        task_dir = self.task_directory(dir_name)
        task_identity = self._task_identity_token(task_dir)
        info_path = os.path.join(task_dir, TASK_INFO_FILENAME)
        try:
            info_stat = os.stat(info_path)
        except OSError:
            if not os.path.exists(info_path):
                return None
            info_stat = None

        metadata_error = ""
        # Keep task anchors local to these two reads; a batch may supply the
        # parent anchor. Recheck current ancestors and the actual payload file.
        parent_boundary: dict[str, str | None] = (
            {_workspace_abspath(self.tasks_dir): _tasks_root_boundary}
            if _tasks_root_boundary is not None and os.path.dirname(task_dir) == self.tasks_dir else {}
        )
        resolved_paths: dict[str, str | None] | None = dict(parent_boundary)
        try:
            info = load_task_metadata(task_dir, raise_error=True, _resolved_paths=resolved_paths)
            if raise_on_error:
                _validate_task_status_for_strict_refresh(info, dir_name)
            if not info:
                metadata_error = "Task metadata is empty"
        except Exception as exc:
            if raise_on_error:
                raise
            metadata_error = f"Could not load task metadata: {exc}"
            logger.error("Error loading info for %s: %s", dir_name, exc)
            info = {}
            resolved_paths = dict(parent_boundary) if parent_boundary else None
        if info:
            info = self._strip_queued_placeholder_run(info)

        config_file = resolve_task_config_file(info, None, task_dir)
        task_kind, config_data, config_text, payload_error, payload_signature = read_task_payload_snapshot(
            task_dir, {**info, "config_file": config_file}, config_view=True,
            _resolved_paths=resolved_paths,
        )
        task_name = dir_name
        if info:
            info, _ = self._reconcile_unowned_task_info(
                task_name, task_dir, info, raise_on_error=raise_on_error,
            )
        load_error = "; ".join(
            message for message in (metadata_error, info.get("_load_error"), payload_error) if message
        )

        mtime_ns = info_stat.st_mtime_ns if info_stat else 0
        # A failed read is not a valid snapshot, even if file attributes stay
        # unchanged when a temporary permission or sharing error disappears.
        info_signature = self._stat_signature(info_stat) if info_stat and not metadata_error else None

        task = {
            "dir": task_dir.replace("\\", "/"),
            "task_identity": task_identity,
            "name": task_name,
            # This status describes a cold read, and is never written to task_info.json.
            "status": "unavailable" if metadata_error else normalize_task_status(info.get("status", "pending")),
            "created_at": info.get("created_at"),
            "config": config_data,
            "config_text": config_text,
            "config_file": config_file,
            "_config_file_explicit": bool(str(info.get("config_file", "") or "").strip()),
            "_payload_signature": payload_signature,
            "log": "",
            "progress": info.get("progress", 0.0),
            "env": info.get("env", {}),
            "gpu_queue": self._stored_gpu_queue_rule(info),
            "pinned": info.get("pinned", False),
            "task_order": info.get("task_order"),
            "script": info.get("script"),
            "task_kind": task_kind or normalize_task_kind(info.get("task_kind", info.get("config_mode"))),
            "command_mode": info.get("command_mode"),
            "cmd": info.get("cmd"),
            "workdir": info.get("workdir"),
            "shell_executable": info.get("shell_executable"),
            "shell_kind": info.get("shell_kind"),
            "gpu_wait_rule": self._active_gpu_wait_rule(info),
            "_gpu_wait_override": copy.deepcopy(info.get("_gpu_wait_override")),
            "launch_command": info.get("launch_command"),
            "launch_workdir": info.get("launch_workdir"),
            "launch_started_at": info.get("launch_started_at"),
            "launch_run_index": info.get("launch_run_index"),
            "start_times": info.get("start_times", []),
            "finish_times": info.get("finish_times", []),
            "pids": info.get("pids", []),
            "pid_create_times": info.get("pid_create_times", []),
            "run_statuses": info.get("run_statuses", []),
            "run_attempt_ids": info.get("run_attempt_ids", []),
            "_attempt_id": info.get("_attempt_id"),
            "durations": info.get("durations", []),
            "exit_codes": info.get("exit_codes", []),
            "source_states": info.get("source_states", []),
            "run_environments": info.get("run_environments", []),
            "records": info.get("records", []),
            "metric_warnings": info.get("metric_warnings", {}),
            "checkpoints": info.get("checkpoints", {}),
            "tracks": info.get("tracks", []),
            "notes": info.get("notes", ""),
            "notes_revision": info.get("notes_revision", ""),
            "record_notes_start": info.get(RECORD_NOTES_START),
            "runner_id": info.get("runner_id"),
            "runner_host": info.get("runner_host"),
            "runner_device": info.get("runner_device"),
            "lease_until": info.get("lease_until"),
            "lease_heartbeat": info.get("lease_heartbeat"),
            "cancel_requested_at": info.get("cancel_requested_at"),
            "_load_error": load_error,
            "_terminal_write_pending": bool(info.get("_terminal_write_pending")),
            "_mtime": (mtime_ns / 1_000_000_000) if mtime_ns else 0.0,
            "_mtime_ns": mtime_ns,
            "_info_signature": info_signature,
        }
        if "track_store" in info:
            task["track_store"] = copy.deepcopy(info["track_store"])
        pending_run_index = info.get("run_index", info.get("_run_index"))
        if pending_run_index:
            task["run_index"] = int(pending_run_index)
        self._copy_gpu_schedule_info(task, info)
        self._copy_gpu_wait_info(task, info)
        self._refresh_derived_fields(task)
        return task

    def invalidate_ui_snapshot(self, task_names: List[str] | None = None) -> None:
        """Request a new UI snapshot without waiting for an ongoing disk scan."""
        with self._lock:
            self._ui_refresh_revision += 1
            if task_names is None:
                self._last_ui_refresh_time = None
                self._last_payload_refresh_time = None
                self._last_active_refresh_time = None
                self._last_discovery_refresh_time = None
            else:
                self._dirty_ui_tasks.update(task_names)

    def refresh_ui_snapshot(
        self,
        *,
        min_interval: float = 4.0,
        payload_interval: float = 4.0,
        force: bool = False,
        check_payload: bool = True,
        background: bool = False,
        wait_timeout: float | None = None,
    ) -> bool | None:
        """Share one disk reconciliation between UI requests and the scheduler.

        Return None when a recent snapshot suffices. State discovery can run
        more often than payload hashing; changed metadata always loads payloads.
        Explicit lifecycle validation continues to use refresh_from_disk.
        """
        # A warm viewer can serve the last snapshot while another request or
        # watcher is doing I/O. Cold loads and explicit refreshes wait for it.
        wait = not self.read_only_refresh or force or self._last_ui_refresh_time is None
        if wait and wait_timeout is not None:
            if not self._ui_refresh_lock.acquire(timeout=wait_timeout):
                raise TimeoutError("Task list refresh is still in progress. Try again shortly.")
        elif not self._ui_refresh_lock.acquire(blocking=wait):
            return None
        try:
            now = time.monotonic()
            with self._lock:
                revision = self._ui_refresh_revision
                state_due = force or self._last_ui_refresh_time is None or (
                    now - self._last_ui_refresh_time >= min_interval
                )
                # A results refresh needs fresh run metadata, not a rehash of
                # every unchanged script. Leave the normal payload deadline intact.
                payload_due = check_payload and (
                    force or self._last_payload_refresh_time is None
                    or now - self._last_payload_refresh_time >= payload_interval
                )
                active_due = background and (
                    force or self._last_active_refresh_time is None
                    or now - self._last_active_refresh_time >= min_interval
                )
                # Background consumers share the current registry. Only their
                # periodic full reconciliation checks historical task payloads.
                if background:
                    state_due = payload_due
                full_check = state_due or payload_due
                discover = full_check or (background and (
                    self._last_discovery_refresh_time is None
                    or now - self._last_discovery_refresh_time >= 4.0
                ))
                if not discover and not active_due and not self._dirty_ui_tasks:
                    return None
                dirty = set(self._dirty_ui_tasks)
                targets = set(dirty)
                if active_due and not full_check:
                    targets.update(
                        task["name"] for task in self.tasks
                        if task["status"] in ("running", "queued", "unavailable") or task.get("_terminal_write_pending")
                    )
            changed = self.refresh_from_disk(
                task_ids=sorted(targets) if targets and not full_check else None,
                check_all=full_check, discover=discover,
                check_payload=payload_due or bool(dirty),
            )
            # Time the cooldown from completion, including slow NFS reads. An
            # invalidation during I/O must survive until a subsequent scan.
            completed = time.monotonic()
            with self._lock:
                if revision == self._ui_refresh_revision:
                    self._dirty_ui_tasks.difference_update(dirty)
                    self._last_active_refresh_time = completed
                    if full_check:
                        self._last_ui_refresh_time = completed
                    if discover:
                        self._last_discovery_refresh_time = completed
                    if payload_due:
                        self._last_payload_refresh_time = completed
        finally:
            self._ui_refresh_lock.release()
        if changed:
            self.trigger_update()
        return changed

    def refresh_from_disk(
        self,
        task_ids: List[str] | None = None,
        force_all: bool = False,
        check_all: bool = False,
        discover: bool = False,
        raise_on_error: bool = False,
        *,
        check_payload: bool = True,
    ) -> bool:
        """Refresh active or requested tasks from task_info.json files.

        State-only callers can skip payload probes for unchanged metadata.
        New tasks and changed metadata still load their complete payloads.
        """
        known_names = None
        if discover:
            with self._lock:
                known_names = set(self._tasks_by_name)
        has_changed = (
            self.sync_task_dirs_from_disk(raise_on_error=raise_on_error)
            if discover
            else False
        )

        target_ids = set(task_ids) if task_ids else None
        with self._lock:
            if target_ids and not force_all and not check_all:
                selected = [
                    self._tasks_by_name[name]
                    for name in target_ids
                    if name in self._tasks_by_name
                ]
            else:
                selected = list(self.tasks)
            # Discovery already loaded new tasks, including their payloads.
            current = [
                (task, task.get("_registry_revision", 0)) for task in selected
                if task and (known_names is None or task["name"] in known_names)
            ]

        current = [
            (task, revision) for task, revision in current
            if force_all or check_all or target_ids or task["status"] in ("running", "queued")
            or task.get("_terminal_write_pending")
        ]
        check_payload = check_payload and (check_all or target_ids is not None)
        probes = map_disk_reads(
            current,
            lambda entry: self._probe_refresh_task(entry[0], check_payload=check_payload),
        )
        missing_metadata: list[tuple[Dict[str, Any], int]] = []
        # Reconcile once; subsequent metadata applies only affect this flag
        # when they change queue membership. Worker callbacks reconcile separately.
        processing_checked = False
        for (task, revision), (info_stat, info_signature, payload_changed, probe_error) in zip(
            current, probes, strict=True,
        ):
            info_path = os.path.join(task["dir"], TASK_INFO_FILENAME)
            if probe_error is not None:
                if raise_on_error:
                    raise probe_error
                if isinstance(probe_error, FileNotFoundError):
                    missing_metadata.append((task, revision))
                else:
                    logger.debug("refresh_from_disk skipped %s: %s", task.get("name"), probe_error)
                continue

            try:
                assert info_stat is not None
                mtime_ns = info_stat.st_mtime_ns
                if (
                    not force_all and task.get("_info_signature") == info_signature
                    and not payload_changed and not task.get("_terminal_write_pending")
                    and task.get("status") not in {"running", "queued"}
                ):
                    continue
                try:
                    task_identity = self._task_identity_token(task["dir"])
                    info = load_task_metadata(task["dir"], raise_error=True)
                    if not info:
                        raise ValueError("Task metadata is empty")
                except Exception as exc:
                    if raise_on_error:
                        raise
                    with self._lock:
                        existing = self._tasks_by_name.get(task["name"])
                        if existing is task and task.get("_registry_revision", 0) == revision:
                            before = self._task_snapshot(existing)
                            existing["_load_error"] = f"Could not load task metadata: {exc}"
                            existing["_info_signature"] = None
                            has_changed |= before != self._task_snapshot(existing)
                    continue
                if self._stat_signature(os.stat(info_path)) != info_signature:
                    raise TaskStateConflict(
                        f"Task metadata changed while reading {task['name']}"
                    )
                if raise_on_error:
                    _validate_task_status_for_strict_refresh(
                        info,
                        str(task.get("name", "") or ""),
                    )
                info = self._strip_queued_placeholder_run(info)
                if (
                    task.get("_info_signature") == info_signature or task.get("_terminal_write_pending")
                    or (info.get("status") in {"running", "queued"} and info.get("cancel_requested_at"))
                ):
                    info, _ = self._reconcile_unowned_task_info(
                        task["name"], task["dir"], info, raise_on_error=raise_on_error,
                    )
                else:
                    info, _ = self._recover_task_result(
                        task["dir"], info, persist=not self.read_only_refresh,
                    )

                # A slow config read must not block every cached task in the registry.
                payload_fields = self._read_payload_fields(
                    task, info, reuse=(not force_all and not raise_on_error and not payload_changed
                                       and task.get("_info_signature") == info_signature
                                       and task.get("task_identity") == task_identity
                                       and task.get("_payload_signature") is not None
                                       and task.get("status") == info.get("status")
                                       and not task.get("_load_error")),
                )
                with self._lock:
                    existing = self._tasks_by_name.get(task["name"])
                    if existing is not task or task.get("_registry_revision", 0) != revision:
                        continue
                    before = self._task_snapshot(existing)
                    was_queued = existing.get("status") == "queued"
                    self._apply_info_to_task(
                        existing, info, mtime_ns=mtime_ns,
                        info_signature=info_signature,
                        task_identity=task_identity, payload_fields=payload_fields,
                    )
                    if existing.get("status") not in {"running", "queued"}:
                        self._clear_running_locked(task["name"])
                        self.gpu_scheduler.release(task["name"])
                    if not processing_checked or was_queued != (existing.get("status") == "queued"):
                        self._recompute_processing_flag_locked()
                        processing_checked = True
                    after = self._task_snapshot(existing)
                has_changed |= before != after
            except Exception as exc:
                processing_checked = False
                if raise_on_error:
                    raise
                logger.debug("refresh_from_disk skipped %s: %s", task.get("name"), exc)

        missing_tasks = [
            (task, revision) for task, revision in missing_metadata
            if not os.path.isfile(os.path.join(task["dir"], TASK_INFO_FILENAME))
        ]
        if missing_tasks:
            with self._lock:
                missing_names = {
                    str(task.get("name", "") or "") for task, revision in missing_tasks
                    if self._tasks_by_name.get(task.get("name")) is task
                    and task.get("_registry_revision", 0) == revision
                }
                if missing_names:
                    self.tasks = [
                        task for task in self.tasks
                        if task and task.get("name") not in missing_names
                    ]
                    self._clear_running_many_locked(missing_names)
                    self._rebuild_indexes_locked()
                    self._recompute_processing_flag_locked()
                    has_changed = True

        return has_changed

    def load_task_by_name(self, name: str) -> Dict[str, Any] | None:
        """Load one exact task folder without scanning the whole workspace."""
        task_name = str(name or "")
        if validate_task_name(task_name) is not None:
            return None

        with self._lock:
            before = self._tasks_by_name.get(task_name)
            revision = before.get("_registry_revision", 0) if before else 0

        task = self._load_task_dir(task_name)

        with self._lock:
            existing = self._tasks_by_name.get(task_name)
            if existing is not before or (
                existing is not None and existing.get("_registry_revision", 0) != revision
            ):
                return existing
            if task is None:
                return None
            task["_registry_revision"] = (
                existing.get("_registry_revision", 0) + 1 if existing else 1
            )
            if existing:
                self._preserve_queue_dispatch_mode(task, existing)
                existing.clear()
                existing.update(task)
                loaded = existing
            else:
                self.tasks.insert(0, task)
                loaded = task
            self._rebuild_indexes_locked()
            self._recompute_processing_flag_locked()
        return loaded

    def _preserve_queue_dispatch_mode(
        self,
        loaded: Dict[str, Any],
        existing: Dict[str, Any] | None,
    ) -> None:
        """Keep a local Run Now request independent when reloading its queue entry."""
        if (
            existing
            and existing.get("_queued_independent")
            and self._is_current_runner(existing)
            and loaded.get("status") == existing.get("status") == "queued"
            and loaded.get("runner_id") == existing.get("runner_id")
            and loaded.get("created_at") == existing.get("created_at")
            and loaded.get("queued_at") == existing.get("queued_at")
            and active_task_run_index(loaded) == active_task_run_index(existing)
        ):
            loaded["_queued_independent"] = True

    def _upsert_task_locked(self, task_obj: Dict[str, Any]) -> Dict[str, Any]:
        """Merge one registry entry without rebuilding the ordered task list."""
        task_name = str((task_obj or {}).get("name", "") or "")
        if not task_name:
            return task_obj
        if "task_identity" not in task_obj and task_obj.get("dir"):
            task_obj["task_identity"] = self._task_identity_token(str(task_obj["dir"]))

        existing = self._tasks_by_name.get(task_name)
        revision = existing.get("_registry_revision", 0) if existing else 0
        if existing:
            merged = dict(existing)
            merged.update(task_obj)
            existing.clear()
            existing.update(merged)
            task_obj = existing
        task_obj["_registry_revision"] = revision + 1
        self._tasks_by_name[task_name] = task_obj
        return task_obj

    def add_task(self, task_obj: Dict[str, Any]) -> None:
        self.add_tasks([task_obj])

    def add_tasks(self, task_objs: List[Dict[str, Any]]) -> None:
        with self._lock:
            # Earlier entries keep their precedence, while repeated names
            # merge into the same object referenced by an active worker.
            incoming = [self._upsert_task_locked(task) for task in reversed(task_objs)]
            names: set[str] = set()
            ordered = []
            for task in reversed(incoming):
                name = str((task or {}).get("name", "") or "")
                if name:
                    if name in names:
                        continue
                    names.add(name)
                ordered.append(task)
            self.tasks = ordered + [
                task for task in self.tasks
                if str((task or {}).get("name", "") or "") not in names
            ]
            self._rebuild_indexes_locked()
            self._recompute_processing_flag_locked()
        self.trigger_update()

    @staticmethod
    def _clear_gpu_schedule_state(task: Dict[str, Any]) -> None:
        for key in (
            "_scheduled_env",
            "_gpu_assignment",
            "gpu_wait",
            "queued_at",
            "_gpu_last_wait_log_at",
            "_gpu_wait_refresh_width",
            "_gpu_wait_persisted_signature",
            "_queued_independent",
            "_gpu_wait_override",
        ):
            task.pop(key, None)

    @staticmethod
    def _clear_gpu_schedule_info(info: Dict[str, Any]) -> None:
        for key in ("_scheduled_env", "_gpu_assignment"):
            info.pop(key, None)

    @staticmethod
    def _clear_gpu_wait_info(info: Dict[str, Any]) -> None:
        info.pop("gpu_wait", None)
        info.pop("queued_at", None)
        info.pop("_gpu_wait_persisted_signature", None)

    @staticmethod
    def _copy_gpu_wait_info(task: Dict[str, Any], info: Dict[str, Any]) -> None:
        if str(info.get("status", "") or "").lower() != "queued":
            TaskManager._clear_gpu_wait_info(task)
            return

        task["queued_at"] = info.get("queued_at", task.get("queued_at"))
        incoming = info.get("gpu_wait")
        if not isinstance(incoming, dict):
            task.pop("gpu_wait", None)
            task.pop("_gpu_wait_persisted_signature", None)
            return
        current = task.get("gpu_wait")
        if isinstance(current, dict):
            same_wait = (
                current.get("run_index") == incoming.get("run_index")
                and current.get("started_at") == incoming.get("started_at")
            )
            try:
                current_updated = float(current.get("updated_at", 0.0) or 0.0)
                incoming_updated = float(incoming.get("updated_at", 0.0) or 0.0)
            except (TypeError, ValueError):
                current_updated = incoming_updated = 0.0
            if same_wait and current_updated > incoming_updated:
                return
        task["gpu_wait"] = copy.deepcopy(incoming)
        task["_gpu_wait_persisted_signature"] = TaskManager._gpu_wait_semantic_signature(incoming)

    @classmethod
    def _copy_gpu_schedule_info(cls, task: Dict[str, Any], info: Dict[str, Any]) -> None:
        if str(info.get("status", "") or "").lower() != "running":
            task.pop("_scheduled_env", None)
            task.pop("_gpu_assignment", None)
            return

        scheduled_env = info.get("_scheduled_env")
        if isinstance(scheduled_env, dict) and scheduled_env:
            task["_scheduled_env"] = dict(scheduled_env)
        else:
            task.pop("_scheduled_env", None)

        assignment = info.get("_gpu_assignment")
        if isinstance(assignment, dict) and assignment:
            task["_gpu_assignment"] = copy.deepcopy(assignment)
        else:
            task.pop("_gpu_assignment", None)

    @staticmethod
    def _gpu_ids_from_assignment(assignment: Any) -> List[int]:
        if not isinstance(assignment, dict):
            return []
        gpu_ids: List[int] = []
        for raw_id in assignment.get("gpu_ids", []) or []:
            try:
                gpu_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if gpu_id not in gpu_ids:
                gpu_ids.append(gpu_id)
        return gpu_ids

    @staticmethod
    def _next_run_index(task: Dict[str, Any]) -> int:
        run_index = max(1, TaskManager._effective_run_slot_count(task) + 1)
        if run_index > MAX_RUN_HISTORY_SLOTS:
            task_name = str(task.get("name", "") or "task")
            raise ValueError(
                f"Task '{task_name}' reached the run history limit of "
                f"{MAX_RUN_HISTORY_SLOTS}; create a new task to continue."
            )
        return run_index

    @staticmethod
    def _run_slot_has_data(meta: Dict[str, Any], slot: int) -> bool:
        descriptor = meta.get("track_store") or {}
        if slot < int(descriptor.get("max_run_index", 0)):
            return True
        for key in (
            "start_times",
            "finish_times",
            "pids",
            "pid_create_times",
            "run_statuses",
            "durations",
            "exit_codes",
            "source_states",
            "run_environments",
            "records",
            "tracks",
        ):
            values = list(meta.get(key, []) or [])
            if slot >= len(values):
                continue
            value = values[slot]
            if value not in (None, "", {}, []):
                return True
        return False

    @classmethod
    def _realized_run_slot_count(cls, meta: Dict[str, Any]) -> int:
        total = run_slot_count(meta)
        while total > 0 and not cls._run_slot_has_data(meta, total - 1):
            total -= 1
        return total

    @classmethod
    def _effective_run_slot_count(cls, meta: Dict[str, Any]) -> int:
        if str(meta.get("status", "") or "").lower() == "queued":
            return cls._realized_run_slot_count(meta)
        return run_slot_count(meta)

    @staticmethod
    def _trim_run_slots(meta: Dict[str, Any], total: int) -> None:
        target = max(0, int(total or 0))
        for key in (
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
        ):
            meta[key] = list(meta.get(key, []) or [])[:target]
        meta["run_index"] = target
        meta.pop("_run_index", None)

    @classmethod
    def _strip_queued_placeholder_run(cls, info: Dict[str, Any]) -> Dict[str, Any]:
        if str(info.get("status", "") or "").lower() != "queued":
            return info
        cleaned = copy.deepcopy(info)
        cls._trim_run_slots(cleaned, cls._realized_run_slot_count(cleaned))
        return cleaned

    def local_submission_status(
        self, task_name: str, run_index: int, *, attempt_id: str, finished_only: bool = False,
    ) -> str | None:
        """Report this submission's worker or queue state independently of the current disk read."""
        if attempt_id != self._submission_attempt_id:
            return None

        key = (task_name, run_index)
        if finished_only:
            # Dispatch can be doing I/O. Use a single lookup of the worker result.
            state = self._submission_worker_states.get(key)
            return state[0] if state is not None and state[1] else None

        # Serialize with dispatch so a refresh cannot hide a worker between
        # claiming the run and recording its submission.
        with self._shutdown_lock, self._lock:
            state = self._submission_worker_states.get(key)
            if state is not None:
                return state[0]
            task = self._tasks_by_name.get(task_name)
            if (
                task and self._is_current_runner(task) and task_attempt_matches(task, attempt_id)
                and active_task_run_index(task) == run_index
            ):
                status = task.get("status")
                if status == "queued" or (status == "running" and task_name in self._running_ids):
                    return status
        return None

    def start_batch_tasks(
        self,
        task_ids: List[str],
        max_workers: int | None = None,
        expected_run_indices: Dict[str, int] | None = None,
        gpu_wait_rule: str | None = None,
        expected_task_identities: Dict[str, str] | None = None,
    ) -> List[str]:
        """Queue a batch of tasks for scheduler-driven execution."""

        with self._shutdown_lock:
            if self._shutdown_event.is_set():
                return []
            return self._start_batch_tasks(
                task_ids,
                max_workers=max_workers,
                expected_run_indices=expected_run_indices,
                gpu_wait_rule=gpu_wait_rule,
                expected_task_identities=expected_task_identities,
            )

    def _start_batch_tasks(
        self,
        task_ids: List[str],
        max_workers: int | None = None,
        expected_run_indices: Dict[str, int] | None = None,
        gpu_wait_rule: str | None = None,
        expected_task_identities: Dict[str, str] | None = None,
    ) -> List[str]:
        """Queue tasks while the lifecycle lock prevents concurrent shutdown."""

        if max_workers is not None:
            self.max_workers = max(1, int(max_workers))

        project_gpu_config = self._gpu_scheduler_config()
        if gpu_wait_rule is not None:
            from pyruns.utils.gpu_wait import parse_gpu_wait_rule

            gpu_wait_rule = parse_gpu_wait_rule(gpu_wait_rule).canonical
        to_sync: list[dict[str, Any]] = []
        to_wait_log: list[tuple[Dict[str, Any], int, GpuSchedulerConfig]] = []
        # A detached CLI runner admits the tasks in one submission individually.
        serial_batch = self._submission_attempt_id if expected_run_indices is not None else None
        if self.max_workers == 1 and len(task_ids) > 1 and not serial_batch:
            serial_batch = uuid.uuid4().hex
        with self._lock:
            available_slots = max(0, int(self.max_workers) - len(self._batch_running_ids))
            for identifier in task_ids:
                task = self._resolve_identifier_locked(identifier)
                if not task:
                    continue
                if task.get("_load_error"):
                    logger.warning("Skip queuing %s: %s", task["name"], task["_load_error"])
                    continue
                if task.get("status") in ("running", "queued"):
                    logger.info("Skip queuing active task %s", task["name"])
                    continue
                expected_status = str(task.get("status", "pending") or "pending")
                if expected_task_identities is not None and (
                    expected_status != "pending"
                    or not expected_task_identities.get(str(task["name"]))
                    or task.get("task_identity") != expected_task_identities[str(task["name"])]
                ):
                    continue
                run_index = self._next_run_index(task)
                expected_run_index = None
                if expected_run_indices is not None:
                    raw_expected = expected_run_indices.get(str(task["name"]))
                    if type(raw_expected) is not int or raw_expected <= 0:
                        logger.info(
                            "Skip queuing %s: submission has no valid expected run",
                            task["name"],
                        )
                        continue
                    expected_run_index = raw_expected
                    if run_index != expected_run_index:
                        logger.info(
                            "Skip queuing %s: expected run %d, found next run %d",
                            task["name"],
                            expected_run_index,
                            run_index,
                        )
                        continue
                self._clear_gpu_schedule_state(task)
                gpu_config = self._task_gpu_scheduler_config(task, project_gpu_config, gpu_wait_rule)
                # Freeze the effective policy on the attempt.  A queued task
                # must not change behavior when project or task defaults are
                # edited while it is waiting.
                effective_gpu_rule = gpu_config.to_wait_rule()
                if gpu_config.enabled:
                    wait_state = self._new_gpu_wait_state(run_index, gpu_config)
                    if self.max_workers == 1 and serial_batch:
                        self._gpu_queue_sequence += 1
                        wait_state.update(_serial_batch=serial_batch, _queue_position=self._gpu_queue_sequence)
                    to_sync.append({
                        "name": task["name"],
                        "status": "queued",
                        "run_index": run_index,
                        "expected_run_index": expected_run_index,
                        "expected_status": expected_status,
                        "gpu_wait": wait_state,
                        "queued_independent": False,
                        "wait_log": True,
                        "gpu_config": gpu_config,
                        "gpu_wait_rule": effective_gpu_rule,
                        "submit": False,
                        "counts_for_batch": True,
                    })
                elif available_slots > 0:
                    to_sync.append({
                        "name": task["name"],
                        "status": "running",
                        "run_index": run_index,
                        "expected_run_index": expected_run_index,
                        "expected_status": expected_status,
                        "gpu_config": gpu_config,
                        "gpu_wait_rule": effective_gpu_rule,
                        "submit": True,
                        "counts_for_batch": True,
                    })
                    available_slots -= 1
                else:
                    to_sync.append({
                        "name": task["name"],
                        "status": "queued",
                        "run_index": run_index,
                        "expected_run_index": expected_run_index,
                        "expected_status": expected_status,
                        "gpu_config": gpu_config,
                        "gpu_wait_rule": effective_gpu_rule,
                        "submit": False,
                        "counts_for_batch": True,
                    })
            self._recompute_processing_flag_locked()

        logger.info(
            "Prepared %d task(s) for execution (%d immediate, %d queued)",
            len(to_sync),
            sum(1 for item in to_sync if item.get("submit")),
            sum(1 for item in to_sync if not item.get("submit")),
        )
        to_submit: list[tuple[Dict[str, Any], int]] = []
        claimed_names: list[str] = []
        for item in to_sync:
            task_name = str(item["name"])
            synced = self._sync_status_to_disk(
                task_name,
                str(item["status"]),
                run_index=int(item["run_index"]),
                expected_statuses={str(item["expected_status"])},
                expected_run_index=item.get("expected_run_index"),
                counts_for_batch=bool(item.get("counts_for_batch", True)),
                gpu_wait=item.get("gpu_wait"),
                gpu_wait_rule=item.get("gpu_wait_rule"),
                gpu_wait_config=item.get("gpu_config"),
                attempt_id=self._submission_attempt_id if expected_run_indices is not None else None,
                **({"expected_task_identity": expected_task_identities[task_name]}
                   if expected_task_identities is not None else {}),
            )
            if not synced:
                continue
            claimed_names.append(task_name)
            with self._lock:
                current = self._resolve_identifier_locked(task_name)
                if not current:
                    continue
                if item.get("gpu_wait") is not None:
                    current["_queued_independent"] = bool(item.get("queued_independent"))
                if item.get("wait_log"):
                    to_wait_log.append((current, int(item["run_index"]), item["gpu_config"]))
                if item.get("submit") and current.get("status") == "running":
                    to_submit.append((current, int(item["run_index"])))
        for task, run_index, gpu_config in to_wait_log:
            self._append_gpu_wait_started(task, run_index, gpu_config)
        self.trigger_update()
        for task, run_index in to_submit:
            self._submit_task(task, run_index, independent=False)
        return claimed_names

    def start_task_now(self, task_id: str) -> bool:
        """Immediately submit a single task outside the batch queue."""

        with self._shutdown_lock:
            if self._shutdown_event.is_set():
                return False
            return self._start_task_now(task_id)

    def _start_task_now(self, task_id: str) -> bool:
        """Start one task while the lifecycle lock prevents concurrent shutdown."""
        target = None
        run_index = 1
        target_name = ""
        expected_status = ""
        wait_state: Dict[str, Any] | None = None
        effective_gpu_rule = "off"
        gpu_config = self._gpu_scheduler_config()
        with self._lock:
            target = self._resolve_identifier_locked(task_id)
            if target:
                if target.get("status") in ("running", "queued"):
                    logger.info("Skip starting active task %s", target["name"])
                    return False
                if target.get("_load_error"):
                    logger.warning("Skip running %s: %s", target["name"], target["_load_error"])
                    return False
                target_name = str(target["name"])
                expected_status = str(target.get("status", "pending") or "pending")
                run_index = self._next_run_index(target)
                self._clear_gpu_schedule_state(target)
                gpu_config = self._task_gpu_scheduler_config(target, gpu_config)
                effective_gpu_rule = gpu_config.to_wait_rule()
                if gpu_config.enabled:
                    wait_state = self._new_gpu_wait_state(run_index, gpu_config)
                self._recompute_processing_flag_locked()

        if not target:
            return False

        if gpu_config.enabled:
            synced = self._sync_status_to_disk(
                target_name,
                "queued",
                run_index=run_index,
                expected_statuses={expected_status},
                counts_for_batch=False,
                gpu_wait=wait_state,
                gpu_wait_rule=effective_gpu_rule,
                gpu_wait_config=gpu_config,
            )
            if synced:
                with self._lock:
                    current = self._resolve_identifier_locked(target_name)
                    if current:
                        current["_queued_independent"] = True
                        target = current
                self._append_gpu_wait_started(target, run_index, gpu_config)
                self.trigger_update()
            return synced

        synced = self._sync_status_to_disk(
            target_name,
            "running",
            run_index=run_index,
            expected_statuses={expected_status},
            counts_for_batch=False,
            gpu_wait_rule=effective_gpu_rule,
            gpu_wait_config=gpu_config,
        )
        if synced:
            with self._lock:
                current = self._resolve_identifier_locked(target_name)
                if current:
                    target = current
            self.trigger_update()
            self._submit_task(target, run_index, independent=True)
        return synced

    def rerun_task(self, task_id: str) -> bool:
        """Queue a completed, failed, or cancelled task again."""

        with self._shutdown_lock:
            if self._shutdown_event.is_set():
                return False
            return self._rerun_task(task_id)

    def _rerun_task(self, task_id: str) -> bool:
        """Queue one rerun while the lifecycle lock prevents concurrent shutdown."""
        gpu_config = self._gpu_scheduler_config()
        target_name = ""
        expected_status = ""
        wait_state: Dict[str, Any] | None = None
        effective_gpu_rule = "off"
        with self._lock:
            target = self._resolve_identifier_locked(task_id)
            if not target or target["status"] not in ("completed", "failed", "cancelled"):
                return False
            if target.get("_load_error"):
                logger.warning("Skip re-queuing %s: %s", target["name"], target["_load_error"])
                return False

            target_name = str(target["name"])
            expected_status = str(target.get("status", "pending") or "pending")
            run_index = self._next_run_index(target)
            self._clear_gpu_schedule_state(target)
            gpu_config = self._task_gpu_scheduler_config(target, gpu_config)
            effective_gpu_rule = gpu_config.to_wait_rule()
            if gpu_config.enabled:
                wait_state = self._new_gpu_wait_state(run_index, gpu_config)
            self._recompute_processing_flag_locked()

        synced = self._sync_status_to_disk(
            target_name,
            "queued",
            run_index=run_index,
            expected_statuses={expected_status},
            counts_for_batch=True,
            gpu_wait=wait_state,
            gpu_wait_rule=effective_gpu_rule,
            gpu_wait_config=gpu_config,
        )
        if not synced:
            self.trigger_update()
            return False
        if gpu_config.enabled:
            with self._lock:
                current = self._resolve_identifier_locked(target_name)
                if current:
                    current["_queued_independent"] = False
                    target = current
            self._append_gpu_wait_started(target, run_index, gpu_config)
        self.trigger_update()
        return True

    def _apply_task_metadata_update(
        self,
        task_name: str,
        task_dir: str,
        observed: Dict[str, Any],
        revision: int,
        info: Dict[str, Any],
    ) -> None:
        """Merge editable fields without replacing a concurrent dispatch state."""
        for attempt in range(3):
            with self._lock:
                current = self._tasks_by_name.get(task_name)
                if current is not observed or not self._same_task_dir(current.get("dir"), task_dir):
                    return
                current_revision = current.get("_registry_revision", 0)
                if current_revision == revision:
                    order_changed = (
                        current.get("pinned", False) != info.get("pinned", False)
                        or current.get("task_order") != info.get("task_order")
                    )
                    notes_changed = current.get("notes", "") != info.get("notes", "")
                    current["record_notes_start"] = info.get(RECORD_NOTES_START)
                    for field, default in (
                        ("pinned", False),
                        ("task_order", None),
                        ("notes", ""),
                        ("notes_revision", ""),
                        ("env", {}),
                        ("gpu_queue", None),
                    ):
                        current[field] = copy.deepcopy(info.get(field, default))
                    current["_info_signature"] = None
                    if notes_changed:
                        self._refresh_derived_fields(current)
                    current["_registry_revision"] = current_revision + 1
                    if order_changed:
                        self._invalidate_task_page_cache_locked()
                    return
                # A newer mutation may contain this write plus other edits.
                # Reload it outside the registry lock before trying again.
                revision = current_revision
                current["_info_signature"] = None
            if attempt == 2:
                return  # Normal disk refresh reconciles sustained contention.
            try:
                info = load_task_metadata(task_dir, raise_error=True)
            except (OSError, ValueError) as exc:
                logger.debug("Could not reload edited metadata for %s yet: %s", task_name, exc)
                return
            if not info:
                return

    def set_task_pinned(self, task_name: str, pinned: Optional[bool] = None) -> tuple[bool, bool | str]:
        """Toggle or set a task's pinned state and sync in-memory caches."""
        with self._lock:
            target = self._tasks_by_name.get(task_name)
            if not target:
                return False, "Task not found"
            new_value = (not bool(target.get("pinned", False))) if pinned is None else bool(pinned)
            task_dir = target["dir"]
            revision = target.get("_registry_revision", 0)
            expected_identity = target.get("task_identity")

        def _apply(task_info: Dict[str, Any]) -> None:
            self._guard_namespace_operation(task_info)
            self._require_task_identity(task_dir, expected_identity)
            task_info["pinned"] = new_value

        updated = update_task_metadata(task_dir, _apply)
        self._apply_task_metadata_update(task_name, task_dir, target, revision, updated)
        self.trigger_update()
        return True, new_value

    def reorder_tasks(
        self, items: List[Dict[str, Any]], *, include_tracks: bool = True, include_items: bool = True,
    ) -> tuple[bool, List[Dict[str, Any]] | int | str]:
        """Persist manual task order and optional pinned states."""
        normalized: list[tuple[str, Optional[bool], int]] = []
        seen: set[str] = set()
        for order, item in enumerate(items):
            task_name = str((item or {}).get("name", ""))
            if not task_name:
                continue
            if task_name in seen:
                return False, f"Duplicate task in reorder request: {task_name}"
            seen.add(task_name)
            pinned_value = (item or {}).get("pinned")
            normalized.append(
                (
                    task_name,
                    None if pinned_value is None else bool(pinned_value),
                    order,
                )
            )

        if not normalized:
            return False, "No valid tasks were provided for reordering."

        # Keep a batch contiguous within this manager. Each task update
        # remains conditional on its own current metadata across processes.
        with self._reorder_lock:
            with self._lock:
                updates: list[tuple[str, str, Optional[bool], int, str | None]] = []
                observed_tasks = {}
                for task_name, pinned_value, order in normalized:
                    target = self._tasks_by_name.get(task_name)
                    if not target:
                        return False, f"Task not found: {task_name}"
                    updates.append((task_name, target["dir"], pinned_value, order, target.get("task_identity")))
                    observed_tasks[task_name] = (target, target.get("_registry_revision", 0))

            updated_info: dict[str, Dict[str, Any]] = {}
            original_fields: dict[str, dict[str, tuple[bool, Any]]] = {}
            try:
                for task_name, task_dir, pinned_value, order, expected_identity in updates:
                    def _apply(
                        task_info: Dict[str, Any],
                        task_name: str = task_name,
                        pinned_value: Optional[bool] = pinned_value,
                        order: int = order,
                        task_dir: str = task_dir,
                        expected_identity: str | None = expected_identity,
                    ) -> None:
                        self._guard_namespace_operation(task_info)
                        self._require_task_identity(task_dir, expected_identity)
                        changed_fields = ["task_order"]
                        if pinned_value is not None:
                            changed_fields.append("pinned")
                        original_fields[task_name] = {
                            field: (field in task_info, copy.deepcopy(task_info.get(field)))
                            for field in changed_fields
                        }
                        task_info["task_order"] = order
                        if pinned_value is not None:
                            task_info["pinned"] = pinned_value

                    updated_info[task_name] = update_task_metadata(task_dir, _apply)
            except Exception:
                for task_name, task_dir, _, _, expected_identity in reversed(updates):
                    if task_name not in updated_info:
                        continue
                    expected_info = updated_info[task_name]
                    previous_fields = original_fields[task_name]

                    def _restore(
                        task_info: Dict[str, Any],
                        task_name: str = task_name,
                        expected_info: Dict[str, Any] = expected_info,
                        previous_fields: dict[str, tuple[bool, Any]] = previous_fields,
                        task_dir: str = task_dir,
                        expected_identity: str | None = expected_identity,
                    ) -> None:
                        self._guard_namespace_operation(task_info)
                        self._require_task_identity(task_dir, expected_identity)
                        for field in previous_fields:
                            if task_info.get(field) != expected_info.get(field):
                                raise TaskStateConflict(
                                    f"Task changed while rolling back reorder: {task_name}"
                                )
                        for field, (existed, value) in previous_fields.items():
                            if existed:
                                task_info[field] = copy.deepcopy(value)
                            else:
                                task_info.pop(field, None)

                    try:
                        updated_info[task_name] = update_task_metadata(task_dir, _restore)
                    except Exception as rollback_exc:
                        logger.warning(
                            "Could not roll back task reorder for %s: %s",
                            task_name,
                            rollback_exc,
                        )
                        try:
                            updated_info[task_name] = load_task_metadata(task_dir, raise_error=True)
                        except Exception as refresh_exc:
                            updated_info.pop(task_name, None)
                            logger.warning(
                                "Could not reload task after reorder failure for %s: %s",
                                task_name,
                                refresh_exc,
                            )

                for task_name, task_dir, _, _, _ in updates:
                    if task_name in updated_info:
                        target, revision = observed_tasks[task_name]
                        self._apply_task_metadata_update(
                            task_name, task_dir, target, revision, updated_info[task_name],
                        )
                self.trigger_update()
                raise

            for task_name, task_dir, _, _, _ in updates:
                target, revision = observed_tasks[task_name]
                self._apply_task_metadata_update(
                    task_name, task_dir, target, revision, updated_info[task_name],
                )
            if include_items:
                with self._lock:
                    reordered = [
                        self._snapshot_task_for_api(
                            self._tasks_by_name.get(task_name), summary=False, include_tracks=include_tracks,
                        )
                        for task_name, _, _ in normalized
                    ]

        self.trigger_update()
        if not include_items:
            return True, len(normalized)
        return True, [
            self._finalize_full_task_snapshot(task, include_tracks=include_tracks)
            for task in reordered if task is not None
        ]

    def update_task_notes(
        self,
        task_name: str,
        notes: str,
        expected_notes: str,
        *,
        expected_task_identity: str | None = None,
        save_id: str | None = None,
        expected_notes_revision: str | None = None,
    ) -> tuple[bool, str]:
        """Persist task notes and refresh derived search/preview fields."""
        with self._lock:
            target = self._tasks_by_name.get(task_name)
            if not target:
                return False, "Task not found"
            task_dir = target["dir"]
            revision = target.get("_registry_revision", 0)
            expected_identity = expected_task_identity if expected_task_identity is not None else target.get("task_identity")

        # Older clients lack a per-edit ID. Identical payloads from those clients count as retries.
        if save_id is None:
            payload = json.dumps([expected_notes, notes]).encode("ascii")
            save_id = "legacy:" + hashlib.sha256(payload).hexdigest()

        def _apply(task_info: Dict[str, Any]) -> None:
            self._guard_namespace_operation(task_info)
            self._require_task_identity(task_dir, expected_identity)
            current_notes = str(task_info.get("notes", "") or "")
            revision = task_info.get("notes_revision", "")
            if revision == save_id:
                return
            if expected_notes_revision is not None and revision != expected_notes_revision:
                raise TaskStateConflict("Task notes changed since they were loaded.")
            # A matching draft can coincide with a new SDK append. Versioned
            # clients identify retries by save_id, so preserve both new entries.
            if current_notes == notes and (current_notes == expected_notes or expected_notes_revision is None):
                return
            if current_notes == expected_notes:
                merged = notes
                task_info.pop(RECORD_NOTES_START, None)
            else:
                start = task_info.get(RECORD_NOTES_START)
                prefix = expected_notes + ("\n\n" if expected_notes else "")
                if (type(start) is not int or not 0 <= start <= len(expected_notes)
                        or not current_notes.startswith(prefix + "[Run #")):
                    raise TaskStateConflict("Task notes changed since they were loaded.")
                suffix = current_notes[len(prefix):]
                merged = notes + ("\n\n" if notes else "") + suffix
                if len(merged) > MAX_TASK_NOTES_CHARS:
                    raise ValueError(f"Shorten your draft to keep the new run notes within {MAX_TASK_NOTES_CHARS} characters.")
                task_info[RECORD_NOTES_START] = len(notes)
            task_info["notes"] = merged
            task_info["notes_revision"] = save_id

        updated = update_task_metadata(task_dir, _apply)
        self._apply_task_metadata_update(task_name, task_dir, target, revision, updated)
        self.trigger_update()
        return True, str(updated.get("notes", "") or "")

    def update_task_env(
        self,
        task_name: str,
        env: Dict[str, Any],
        expected_env: Dict[str, Any],
        *,
        expected_task_identity: str | None = None,
    ) -> tuple[bool, Dict[str, Any] | str]:
        """Persist task env vars and sync in-memory task state."""
        with self._lock:
            target = self._tasks_by_name.get(task_name)
            if not target:
                return False, "Task not found"
            task_dir = target["dir"]
            revision = target.get("_registry_revision", 0)
            expected_identity = expected_task_identity if expected_task_identity is not None else target.get("task_identity")

        try:
            normalized_env = normalize_environment(env)
            normalized_expected_env = normalize_environment(expected_env)
        except ValueError as exc:
            return False, str(exc)

        def _apply(task_info: Dict[str, Any]) -> None:
            self._guard_namespace_operation(task_info)
            self._require_task_identity(task_dir, expected_identity)
            current_env = normalize_environment(task_info.get("env", {}))
            if current_env != normalized_expected_env:
                raise TaskStateConflict("Task environment changed since it was loaded.")
            task_info["env"] = normalized_env
            task_info.pop("custom_env", None)

        updated = update_task_metadata(task_dir, _apply)
        self._apply_task_metadata_update(task_name, task_dir, target, revision, updated)
        self.trigger_update()
        return True, dict(updated.get("env", {}) or {})

    def update_task_gpu_queue(
        self,
        task_name: str,
        rule: str | None,
        expected_rule: str | None,
        *,
        expected_task_identity: str | None = None,
    ) -> tuple[bool, str | None]:
        """Persist the task's GPU Queue default for future runs.

        ``None`` means inherit the project Runtime rule. ``off`` explicitly
        disables queueing for this task. A canonical five-field rule is a task
        default and never changes an already queued or running attempt.
        """
        with self._lock:
            target = self._tasks_by_name.get(task_name)
            if not target:
                return False, "Task not found"
            task_dir = target["dir"]
            revision = target.get("_registry_revision", 0)
            expected_identity = expected_task_identity if expected_task_identity is not None else target.get("task_identity")

        def normalize(value: str | None) -> str | None:
            if value is None or not str(value).strip():
                return None
            return parse_gpu_wait_rule(str(value)).canonical

        try:
            normalized_rule = normalize(rule)
            normalized_expected = normalize(expected_rule)
        except ValueError as exc:
            return False, str(exc)

        def _apply(task_info: Dict[str, Any]) -> None:
            self._guard_namespace_operation(task_info)
            self._require_task_identity(task_dir, expected_identity)
            current_rule = self._stored_gpu_queue_rule(task_info)
            if current_rule != normalized_expected:
                raise TaskStateConflict("Task GPU Queue changed since it was loaded.")
            if normalized_rule is None:
                task_info.pop("gpu_queue", None)
            else:
                task_info["gpu_queue"] = normalized_rule

        try:
            updated = update_task_metadata(task_dir, _apply)
        except TaskStateConflict:
            raise
        self._apply_task_metadata_update(task_name, task_dir, target, revision, updated)
        self.trigger_update()
        return True, self._stored_gpu_queue_rule(updated)

    def rename_task(self, old_name: str, new_name: str) -> tuple[bool, str]:
        """Rename a task by renaming both the folder and the stored task name."""
        self.persist_observed_completion(old_name)
        new_name = str(new_name or "")
        if not new_name:
            return False, "Task name cannot be empty"

        with self._lock:
            target = self._tasks_by_name.get(old_name)
            if not target:
                return False, "Task not found"
            if target["status"] == "unavailable":
                return False, "Task metadata is unavailable"
            if target["status"] in ("running", "queued"):
                return False, "Running or queued tasks cannot be renamed"
            old_dir = target["dir"]
            origin = task_source(old_dir)
            other_device = origin not in {"local", "shared"}
            old_folder = os.path.basename(old_dir)
            if new_name == (old_folder if other_device else old_name):
                return True, old_name

            err = validate_task_name(new_name)
            if err:
                return False, err

            parent = os.path.dirname(old_dir)
            new_dir = os.path.join(parent, new_name)
            expected_identity = target.get("task_identity")

        roots = (parent,) if other_device else self._task_roots
        if any(os.path.lexists(os.path.join(root, new_name)) for root in roots):
            return False, f"Task name '{new_name}' already exists in the current workspace"

        try:
            source_identity = self._require_task_identity(old_dir, expected_identity)
            if source_identity is None:
                raise FileNotFoundError("task directory disappeared before rename")
            disk_info = load_task_metadata(old_dir, raise_error=True)
            move_token = self._begin_namespace_operation(
                old_dir,
                old_folder,
                kind="rename",
                expected_run_index=active_task_run_index(disk_info),
                expected_identity=source_identity,
                expected_attempt_id=str(disk_info.get("_attempt_id", "") or ""),
            )
        except Exception as exc:
            return False, str(exc)

        try:
            self._require_namespace_operation(
                old_dir, load_task_metadata(old_dir, raise_error=True),
                move_token, source_identity,
            )
            publish_task_directory(old_dir, new_dir, identity=source_identity)
        except (OSError, ValueError, TaskStateConflict) as exc:
            self._rollback_namespace_operation(
                old_dir, move_token, expected_identity=source_identity,
            )
            return False, str(exc)

        try:
            updated = self._finish_namespace_operation(
                new_dir,
                move_token,
                expected_identity=source_identity,
                new_name=new_name,
            )
        except Exception as exc:
            try:
                self._require_namespace_operation(
                    new_dir, load_task_metadata(new_dir, raise_error=True),
                    move_token, source_identity,
                )
                if os.path.lexists(old_dir):
                    raise FileExistsError("original task path is occupied")
                os.rename(new_dir, old_dir)
            except Exception as rollback_exc:
                return False, f"Rename failed ({exc}); rollback incomplete: {rollback_exc}"
            self._rollback_namespace_operation(
                old_dir, move_token, expected_identity=source_identity,
            )
            return False, str(exc)

        with self._lock:
            new_identifier = next((
                name for name, path in self._scanned_paths.items() if self._same_task_dir(path, new_dir)
            ), None)
            if new_identifier is None:
                new_identifier = self._qualify_task_name(
                    new_name, origin[6:], self._tasks_by_name.keys() - {old_name}, self._scanned_paths.keys() - {old_name},
                ) if other_device else new_name
            # Discovery may already have applied the move. Keep its newer
            # snapshot, or a same-name replacement, intact.
            if self._tasks_by_name.get(old_name) is target and new_identifier not in self._tasks_by_name:
                target["dir"] = new_dir.replace("\\", "/")
                target["name"] = new_identifier
                self._scanned_paths.pop(old_name, None)
                self._scanned_paths[new_identifier] = new_dir
                self._apply_info_to_task(target, updated)
                self._refresh_derived_fields(target)
                self._rebuild_indexes_locked()

        self.trigger_update()
        event_sys.emit("on_task_rename", old_name, new_identifier)
        return True, new_identifier

    def request_task_cancel(
        self,
        task_id: str,
        *,
        expected_runner_id: str | None = None,
        expected_run_index: int | None = None,
        expected_attempt_id: str | None = None,
        reason: Literal["submission_rollback"] | None = None,
    ) -> bool:
        """Request cancellation or safely reconcile work whose runner disappeared."""
        with self._lock:
            target = self._resolve_identifier_locked(task_id)
            if not target:
                return False
            task_name = str(target.get("name", "") or "")
            task_dir = str(target.get("dir", "") or "")
        if not task_name or not task_dir:
            return False

        requested_at = get_now_str()
        request_context: Dict[str, Any] = {
            "action": "",
            "original_status": "",
            "finalized_run_slot": False,
            "run_index": 0,
            "runner_id": "",
        }

        def _request(info: Dict[str, Any]) -> None:
            if not task_attempt_matches(info, expected_attempt_id):
                raise TaskStateConflict("task attempt changed before cancellation")
            if expected_runner_id is not None and (
                str(info.get("runner_id", "") or "") != expected_runner_id
            ):
                raise TaskStateConflict("task ownership changed before cancellation")
            status = str(info.get("status", "") or "").lower()
            if status not in {"queued", "running"}:
                raise TaskStateConflict(f"task is not active: {status}")
            current_run_index = active_task_run_index(info)
            if expected_run_index is not None:
                if current_run_index != expected_run_index:
                    raise TaskStateConflict(
                        "task run changed before cancellation"
                    )
            if not info.get("cancel_requested_at"):
                info["cancel_requested_at"] = requested_at
                if reason:
                    info["_cancel_request_reason"] = reason
            request_context["original_status"] = status
            request_context["run_index"] = current_run_index
            request_context["runner_id"] = str(info.get("runner_id", "") or "")
            request_context["attempt_id"] = str(info.get("_attempt_id", "") or "")
            if self._is_current_runner(info):
                request_context["action"] = "cancel_local"
                return
            # Common task metadata may be shared even when Git tracks it.
            # Only the execution host can confirm the end of a recorded run.
            if (
                self._is_git_snapshot(info, task_dir)
                or (
                    self._queue_owned_elsewhere(info, task_dir, for_cancellation=True)
                    if status == "queued" else self._is_foreign_live_runner(info)
                )
            ):
                request_context["action"] = "request_foreign"
                return
            if status == "running" and self._running_info_has_live_owner(info):
                # An expired heartbeat does not prove that a workload stopped.
                # Only this host can verify and stop its recorded process tree.
                request_context["action"] = "request_foreign"
                pid, created_at = self._current_process_identity(info)
                if runner_location(info, self.runner_host) == "local" and pid and created_at is not None:
                    request_context["action"] = "cancel_expired_local"
                return

            final_status = "cancelled"
            _, finalized_run_slot = self._apply_terminal_status_to_info(
                info,
                run_index=current_run_index,
                finish_now=requested_at,
                final_status=final_status,
            )
            request_context["action"] = f"reconcile_{status}"
            request_context["finalized_run_slot"] = finalized_run_slot

        def _prepare_request(info: Dict[str, Any]) -> None:
            deadline = stop_request_deadline.get()
            if time.monotonic() >= deadline:
                raise TimeoutError("Stop request expired before it was recorded")
            _request(info)
            if time.monotonic() >= deadline:
                raise TimeoutError("Stop request expired before it was recorded")

        try:
            updated = update_task_metadata(task_dir, _prepare_request)
        except (FileNotFoundError, TaskStateConflict):
            return False

        with self._lock:
            current = self._resolve_identifier_locked(task_name)
            if current and self._same_task_dir(current.get("dir"), task_dir):
                self._apply_info_to_task(current, updated)
        self.trigger_update()

        action = request_context["action"]
        if action == "cancel_expired_local":
            return self._cancel_expired_local_run(task_name, task_dir, updated)
        if action == "cancel_local":
            cancelled = self.cancel_task(
                task_name,
                expected_runner_id=str(request_context["runner_id"] or ""),
                expected_run_index=int(request_context["run_index"] or 0),
                expected_attempt_id=request_context.get("attempt_id"),
            )
            if cancelled:
                return True

            # The next scheduler pass retries a durable stop request if
            # immediate process termination could not be verified.
            latest = load_task_metadata(task_dir) or {}
            if latest:
                self._refresh_memory_task_from_disk_info(task_name, task_dir, latest)
                self.trigger_update()
            latest_status = str(latest.get("status", "") or "").lower()
            same_run = (
                active_task_run_index(latest) == int(request_context["run_index"] or 0)
                and task_attempt_matches(latest, request_context.get("attempt_id"))
            )
            if same_run and latest_status in {"completed", "failed", "cancelled"}:
                return True
            # Keep returning False while the local runner has not confirmed
            # termination. CLI and detached runner callers must retry until a
            # terminal state is observed.
            return False
        if action.startswith("reconcile_"):
            status = str(request_context["original_status"] or "")
            if request_context["finalized_run_slot"]:
                display_run_index = max(
                    int(request_context["run_index"] or 0),
                    int(updated.get("run_index", 0) or 0),
                    1,
                )
                title = f"Run #{display_run_index} {updated['status']} at {requested_at}"
            elif status == "queued":
                title = f"Queued task stopped at {requested_at}"
            else:
                title = f"Task {updated['status']} at {requested_at}"
            self._append_error_summary(
                task_dir,
                title=title,
                detail_lines=[
                    "reason=runner_unavailable_during_cancel",
                    f"previous_status={status}",
                ],
            )
            logger.warning(
                "%s: runner unavailable during cancellation; reconciled %s as %s",
                task_name,
                status,
                updated.get("status"),
            )
        return True

    def _cancel_expired_local_run(
        self,
        task_name: str,
        task_dir: str,
        requested: Dict[str, Any],
    ) -> bool:
        """Stop an identified local orphan before publishing its terminal state."""
        runner_id = str(requested.get("runner_id", "") or "")
        attempt_id = str(requested.get("_attempt_id", "") or "")
        run_index = active_task_run_index(requested)
        pid, created_at = self._current_process_identity(requested)
        try:
            latest = load_task_metadata(task_dir, raise_error=True) or {}
            if (
                latest.get("status") != "running"
                or str(latest.get("runner_id", "") or "") != runner_id
                or active_task_run_index(latest) != run_index
                or not task_attempt_matches(latest, attempt_id)
                or self._current_process_identity(latest) != (pid, created_at)
                or runner_location(latest, self.runner_host) != "local"
            ):
                return False
            if self._is_foreign_live_runner(latest):
                return True  # The recovered runner can honor the durable request.
            if not pid or created_at is None:
                return False
            verified_time = self._verified_run_process_time(latest, pid, created_at)
            if not kill_process(pid, expected_create_time=verified_time or created_at):
                return False
            self._mark_failed_on_disk(
                {"name": task_name, "dir": task_dir, "run_index": run_index},
                event="stopped",
                reason="cancelled_after_runner_expired",
                lock_timeout_sec=_STOP_TASK_STATE_TIMEOUT_SEC,
                expected_statuses={"running"},
                expected_runner_id=runner_id,
                expected_run_index=run_index,
                expected_attempt_id=attempt_id,
                final_status="cancelled",
            )
        except (TaskClaimConflict, TaskStateConflict):
            # The original worker may have finished while its tree was stopped.
            pass
        except (OSError, ValueError) as exc:
            logger.warning("Could not verify cancellation of %s yet: %s", task_name, exc)
            return False

        latest = load_task_metadata(task_dir) or {}
        if latest:
            self._refresh_memory_task_from_disk_info(task_name, task_dir, latest)
            self.trigger_update()
        return bool(
            active_task_run_index(latest) == run_index
            and task_attempt_matches(latest, attempt_id)
            and latest.get("status") in {"completed", "failed", "cancelled"}
        )

    def _process_cancel_requests(self) -> None:
        """Confirm cancellation flags discovered by the preceding metadata refresh."""
        with self._lock:
            candidates = [
                (str(task.get("name", "") or ""), str(task.get("dir", "") or ""))
                for task in self.tasks
                if task and str(task.get("status", "") or "") in {"queued", "running"}
                and task.get("cancel_requested_at") and self._is_current_runner(task)
            ]
        for task_name, task_dir in candidates:
            if not task_name or not task_dir:
                continue
            info = load_task_metadata(task_dir) or {}
            if not info.get("cancel_requested_at") or not self._is_current_runner(info):
                continue
            self.cancel_task(
                task_name,
                expected_runner_id=str(info.get("runner_id", "") or ""),
                expected_run_index=active_task_run_index(info),
                expected_attempt_id=str(info.get("_attempt_id", "") or ""),
            )

    def cancel_task(
        self,
        task_id: str,
        *,
        expected_runner_id: str | None = None,
        expected_run_index: int | None = None,
        expected_attempt_id: str | None = None,
    ) -> bool:
        """Cancel a queued or running task."""
        target_name = ""
        target_ref: Dict[str, Any] | None = None

        with self._lock:
            target = self._resolve_identifier_locked(task_id)
            if not target or target["status"] not in ("queued", "running"):
                return False
            target_name = target["name"]
            target_ref = dict(target)

        if target_ref is None:
            return False

        disk_info = load_task_metadata(target_ref["dir"])
        if not disk_info:
            return False
        disk_status = str(disk_info.get("status", "") or "").lower()
        if disk_status not in {"queued", "running"}:
            self._refresh_memory_task_from_disk_info(target_name, target_ref["dir"], disk_info)
            self.trigger_update()
            return False
        disk_runner_id = str(disk_info.get("runner_id", "") or "")
        disk_run_index = active_task_run_index(disk_info)
        if not task_attempt_matches(disk_info, expected_attempt_id):
            return False
        disk_attempt_id = str(disk_info.get("_attempt_id", "") or "") or None
        if (
            expected_runner_id is not None
            and disk_runner_id != expected_runner_id
        ) or (
            expected_run_index is not None
            and disk_run_index != expected_run_index
        ):
            self._refresh_memory_task_from_disk_info(target_name, target_ref["dir"], disk_info)
            self.trigger_update()
            return False
        if (
            (disk_status == "running" and not self._is_current_runner(disk_info))
            or (disk_status == "queued" and self._queue_owned_elsewhere(disk_info, target_ref["dir"]))
        ):
            self._refresh_memory_task_from_disk_info(target_name, target_ref["dir"], disk_info)
            self.trigger_update()
            return False

        previous_status = disk_status
        was_running = disk_status == "running"
        reason = (
            "submission_rollback" if disk_info.get("_cancel_request_reason") == "submission_rollback"
            else "cancelled_by_user"
        )
        action_task = dict(target_ref)
        action_task["status"] = disk_status
        action_task["run_index"] = disk_run_index

        if was_running:
            pid, created_at = self._current_process_identity(disk_info)
            try:
                self._persist_pending_stop_summary(
                    action_task,
                    event="stopped",
                    reason=reason,
                    detail_lines=[f"previous_status={previous_status}"],
                    lock_timeout_sec=_STOP_TASK_STATE_TIMEOUT_SEC,
                    expected_statuses={"running"},
                    require_current_runner=True,
                    expected_runner_id=disk_runner_id,
                    expected_run_index=disk_run_index,
                    expected_attempt_id=disk_attempt_id,
                )
            except TimeoutError as exc:
                logger.warning("Could not update task state to cancel %s: %s", target_name, exc)
                return False
            except (TaskClaimConflict, TaskStateConflict) as exc:
                logger.info("Cancel skipped for %s because disk state changed: %s", target_name, exc)
                latest = load_task_metadata(target_ref["dir"]) or disk_info
                self._refresh_memory_task_from_disk_info(target_name, target_ref["dir"], latest)
                self.trigger_update()
                return False
            if pid:
                if created_at is None:
                    logger.warning(
                        "Refusing to stop %s because PID %s has no recorded creation time",
                        target_name,
                        pid,
                    )
                    self._clear_pending_stop_request(
                        target_ref["dir"],
                        run_index=action_task["run_index"],
                        expected_attempt_id=disk_attempt_id,
                    )
                    return False
                if not self._should_kill_task_process(disk_info or {}):
                    self._clear_pending_stop_request(
                        target_ref["dir"],
                        run_index=action_task["run_index"],
                        expected_attempt_id=disk_attempt_id,
                    )
                    return False
                verified_time = self._verified_run_process_time(disk_info, pid, created_at) or created_at
                if not kill_process(pid, expected_create_time=verified_time):
                    logger.warning(
                        "Could not verify termination of PID %s for %s",
                        pid,
                        target_name,
                    )
                    # Keep a durable request only while the recorded process
                    # is still the same process.  The scheduler can retry a
                    # transient termination failure, while a reused PID is
                    # rolled back so an unrelated process is never stopped.
                    try:
                        process_still_matches = self._verified_run_process_time(disk_info, pid, verified_time) is not None
                    except Exception:
                        process_still_matches = False
                    if not process_still_matches:
                        self._clear_pending_stop_request(
                            target_ref["dir"],
                            run_index=action_task["run_index"],
                            expected_attempt_id=disk_attempt_id,
                        )
                    else:
                        logger.info(
                            "Keeping cancellation request for %s; PID %s is still owned by this run",
                            target_name,
                            pid,
                        )
                    latest = load_task_metadata(target_ref["dir"]) or disk_info
                    self._refresh_memory_task_from_disk_info(
                        target_name,
                        target_ref["dir"],
                        latest,
                    )
                    self.trigger_update()
                    return False
        else:
            try:
                self._mark_failed_on_disk(
                    action_task,
                    event="stopped",
                    reason=reason,
                    detail_lines=[f"previous_status={previous_status}"],
                    lock_timeout_sec=_STOP_TASK_STATE_TIMEOUT_SEC,
                    expected_statuses={"queued"},
                    expected_runner_id=disk_runner_id,
                    expected_run_index=disk_run_index,
                    expected_attempt_id=disk_attempt_id,
                    final_status="cancelled",
                )
            except TimeoutError as exc:
                logger.warning("Could not lock queued task state to cancel %s: %s", target_name, exc)
                return False
            except (TaskClaimConflict, TaskStateConflict) as exc:
                logger.info("Cancel skipped for %s because disk state changed: %s", target_name, exc)
                latest = load_task_metadata(target_ref["dir"]) or disk_info
                self._refresh_memory_task_from_disk_info(target_name, target_ref["dir"], latest)
                self.trigger_update()
                return False

        latest = load_task_metadata(target_ref["dir"]) or action_task
        with self._lock:
            current = self._tasks_by_name.get(target_name)
            if current and self._same_task_dir(str(current.get("dir", "") or ""), target_ref["dir"]):
                self._apply_info_to_task(current, latest)
                if str(latest.get("status", "") or "").lower() not in {"queued", "running"}:
                    self.gpu_scheduler.release(target_name)
            self._recompute_processing_flag_locked()
            logger.info(
                "%s task %s",
                "Cancellation requested for" if was_running else "Cancelled",
                target_name,
            )
        self.trigger_update()
        return True

    def delete_tasks(self, task_ids: List[str]) -> List[str]:
        """Soft-delete tasks by moving folders into .trash."""
        for task_id in task_ids:
            self.persist_observed_completion(task_id)
        candidates: list[Dict[str, Any]] = []
        seen: set[str] = set()
        with self._lock:
            for identifier in task_ids:
                target = self._tasks_by_name.get(identifier)
                if not target or target.get("status") == "unavailable":
                    continue
                if target.get("status") in {"queued", "running"} and task_storage_scope(target["dir"]) == "remote":
                    continue
                target_name = str(target.get("name", "") or "")
                if not target_name or target_name in seen:
                    continue
                seen.add(target_name)
                candidates.append({
                    "name": target_name,
                    "dir": target["dir"],
                    "task_identity": target.get("task_identity"),
                    "status": target.get("status"),
                    "run_index": target.get("run_index", 0),
                })

        if not candidates:
            return []

        # Validate trash before stopping or otherwise mutating any selected task.
        for root in {os.path.dirname(candidate["dir"]) for candidate in candidates}:
            trash_dir = os.path.join(root, TRASH_DIR)
            validate_tasks_root(root)
            validate_tasks_root(trash_dir)
            os.makedirs(trash_dir, exist_ok=True)
            validate_tasks_root(trash_dir)

        targets: list[Dict[str, Any]] = []
        for candidate in candidates:
            try:
                source_identity = self._require_task_identity(candidate["dir"], candidate.get("task_identity"))
                if source_identity is None:
                    raise FileNotFoundError("task directory disappeared before delete")
                disk_info = load_task_metadata(candidate["dir"], raise_error=True)
                if not disk_info:
                    raise ValueError("Task metadata is empty")
                # Never stop a replacement that appeared while reading the old task.
                self._require_task_identity(candidate["dir"], f"{source_identity[0]}:{source_identity[1]}")
            except (OSError, ValueError, TaskStateConflict) as exc:
                logger.info("Delete skipped for %s: %s", candidate["name"], exc)
                continue
            disk_status = str(disk_info.get("status", candidate.get("status", "")) or "").lower()
            if disk_status in {"queued", "running"} and task_storage_scope(candidate["dir"]) == "remote":
                continue
            if (
                (disk_status == "running" and not self._is_current_runner(disk_info or {}))
                or (disk_status == "queued" and self._queue_owned_elsewhere(disk_info or {}, candidate["dir"]))
            ):
                logger.info("Delete skipped for %s because another runner owns it", candidate["name"])
                if disk_info:
                    self._refresh_memory_task_from_disk_info(candidate["name"], candidate["dir"], disk_info)
                continue

            action_task = dict(candidate)
            if disk_info:
                action_task["run_index"] = active_task_run_index(disk_info)
                action_task["_attempt_id"] = str(disk_info.get("_attempt_id", "") or "")
            action_task["status"] = disk_status

            if disk_status in {"queued", "running"}:
                previous_status = disk_status
                if disk_status == "running":
                    pid, created_at = self._current_process_identity(disk_info or {})
                    try:
                        self._persist_pending_stop_summary(
                            action_task,
                            event="stopped",
                            reason="deleted_while_active",
                            detail_lines=[f"previous_status={previous_status}"],
                            lock_timeout_sec=_STOP_TASK_STATE_TIMEOUT_SEC,
                            expected_statuses={"running"},
                            require_current_runner=True,
                            expected_runner_id=str((disk_info or {}).get("runner_id", "") or ""),
                            expected_run_index=active_task_run_index(disk_info or {}),
                        )
                    except TimeoutError as exc:
                        logger.warning(
                            "Delete skipped for %s because task state is busy: %s",
                            candidate["name"],
                            exc,
                        )
                        continue
                    except (TaskClaimConflict, TaskStateConflict) as exc:
                        logger.info(
                            "Delete skipped for %s because disk state changed: %s",
                            candidate["name"],
                            exc,
                        )
                        latest = load_task_metadata(candidate["dir"])
                        if latest:
                            self._refresh_memory_task_from_disk_info(
                                candidate["name"],
                                candidate["dir"],
                                latest,
                            )
                        continue

                    if pid:
                        terminated = bool(
                            created_at is not None
                            and self._should_kill_task_process(disk_info or {})
                            and kill_process(int(pid), expected_create_time=created_at)
                        )
                        if not terminated:
                            self._clear_pending_stop_request(
                                candidate["dir"],
                                run_index=action_task["run_index"],
                                expected_attempt_id=(disk_info or {}).get("_attempt_id"),
                            )
                            logger.warning(
                                "Delete skipped for %s because process termination was not verified",
                                candidate["name"],
                            )
                            continue

                    settled = self._wait_for_task_settle(
                        candidate["name"],
                        candidate["dir"],
                    )
                    if settled is None:
                        logger.warning(
                            "Delete skipped for %s because its worker did not settle",
                            candidate["name"],
                        )
                        continue
                    settled_info = settled
                    with self._lock:
                        current = self._tasks_by_name.get(candidate["name"])
                        if current and self._same_task_dir(str(current.get("dir", "") or ""), candidate["dir"]):
                            self._apply_info_to_task(current, settled)
                            self._clear_running_locked(candidate["name"])
                            self.gpu_scheduler.release(candidate["name"])
                            self._recompute_processing_flag_locked()
                else:
                    try:
                        self._mark_failed_on_disk(
                            action_task,
                            event="stopped",
                            reason="deleted_while_active",
                            detail_lines=[f"previous_status={previous_status}"],
                            lock_timeout_sec=_STOP_TASK_STATE_TIMEOUT_SEC,
                            expected_statuses={"queued"},
                            expected_runner_id=str((disk_info or {}).get("runner_id", "") or ""),
                            expected_run_index=active_task_run_index(disk_info or {}),
                        )
                    except TimeoutError as exc:
                        logger.warning(
                            "Delete skipped for %s because task state is busy: %s",
                            candidate["name"],
                            exc,
                        )
                        continue
                    except (TaskClaimConflict, TaskStateConflict) as exc:
                        logger.info(
                            "Delete skipped for %s because disk state changed: %s",
                            candidate["name"],
                            exc,
                        )
                        latest = load_task_metadata(candidate["dir"])
                        if latest:
                            self._refresh_memory_task_from_disk_info(
                                candidate["name"],
                                candidate["dir"],
                                latest,
                            )
                        continue
                    with self._lock:
                        current = self._tasks_by_name.get(candidate["name"])
                        if current and self._same_task_dir(
                            str(current.get("dir", "") or ""),
                            candidate["dir"],
                        ):
                            current["status"] = "failed"
                            self._invalidate_task_page_cache_locked()
                            self.gpu_scheduler.release(candidate["name"])
                            self._recompute_processing_flag_locked()

            try:
                validate_task_directory(candidate["dir"])
            except ValueError as exc:
                logger.warning("Delete skipped for %s: %s", candidate["name"], exc)
                continue
            if not os.path.isdir(candidate["dir"]):
                logger.warning(
                    "Delete skipped for %s because its task directory disappeared",
                    candidate["name"],
                )
                continue

            targets.append({
                "name": candidate["name"],
                "dir": candidate["dir"],
                "identity": source_identity,
                "run_index": active_task_run_index(
                    settled_info if disk_status == "running" else (load_task_metadata(candidate["dir"]) or action_task)
                ),
                "attempt_id": action_task.get("_attempt_id"),
            })

        self.trigger_update()

        deleted_names: list[str] = []
        for target in targets:
            folder = os.path.basename(target["dir"])
            trash_dir = os.path.join(os.path.dirname(target["dir"]), TRASH_DIR)
            moved = False
            destination = ""
            move_token = ""
            try:
                move_token = self._begin_namespace_operation(
                    target["dir"],
                    folder,
                    kind="delete",
                    expected_run_index=int(target["run_index"]),
                    expected_identity=target["identity"],
                    expected_attempt_id=target.get("attempt_id"),
                )
                validate_tasks_root(self.tasks_dir)
                validate_tasks_root(trash_dir)
                validate_task_directory(target["dir"])
                self._require_namespace_operation(
                    target["dir"], load_task_metadata(target["dir"], raise_error=True),
                    move_token, target["identity"],
                )
                os.makedirs(trash_dir, exist_ok=True)
                for attempt in range(3):
                    destination = os.path.join(trash_dir, folder)
                    if os.path.lexists(destination):
                        destination = os.path.join(trash_dir, f"{folder}_{get_now_str()}_{uuid.uuid4().hex[:8]}")
                    try:
                        publish_task_directory(target["dir"], destination, identity=target["identity"])
                        moved = True
                        break
                    except FileExistsError:
                        continue
                    except PermissionError:
                        if attempt >= 2:
                            raise
                        time.sleep(0.2)
                if moved:
                    try:
                        self._finish_namespace_operation(destination, move_token, expected_identity=target["identity"])
                    except Exception as exc:
                        logger.warning("Moved %s to trash but could not clear its move marker: %s", target["name"], exc)
            except Exception as exc:
                logger.error("Error moving task to trash safely: %s", exc)
            if not moved and move_token:
                self._rollback_namespace_operation(
                    target["dir"], move_token, expected_identity=target["identity"],
                )
            if moved:
                deleted_names.append(str(target["name"]))

        if deleted_names:
            deleted_set = set(deleted_names)
            with self._lock:
                self.tasks = [
                    task
                    for task in self.tasks
                    if str((task or {}).get("name", "") or "") not in deleted_set
                ]
                self._clear_running_many_locked(deleted_set)
                self._rebuild_indexes_locked()
                self._recompute_processing_flag_locked()
            self.trigger_update()

        return deleted_names

    def _scheduler_loop(self) -> None:
        """Submit queued tasks up to max_workers and keep UI state fresh."""
        last_trigger = 0.0
        last_refresh = 0.0
        while not self._shutdown_event.is_set():
            try:
                if self._pending_local_recoveries:
                    self._publish_next_local_recovery()
                now = time.monotonic()
                snapshot_refreshed = self.has_reactive_watchers() and (
                    self.refresh_ui_snapshot(
                        min_interval=_REACTIVE_DISK_REFRESH_INTERVAL_SEC,
                        payload_interval=30.0, background=True,
                    ) is not None
                )
                should_refresh = self.owns_task_lifecycle and (
                    self._running_ids or
                    self.is_processing or
                    (now - last_refresh >= 1.0)
                )

                if snapshot_refreshed or should_refresh:
                    if not snapshot_refreshed and self.refresh_from_disk():
                        if now - last_trigger >= 1.0:
                            last_trigger = now
                            self.trigger_update()
                    last_refresh = time.monotonic()
                    if self.owns_task_lifecycle:
                        self._refresh_queued_runner_leases()
                        self._process_cancel_requests()

                if not self.owns_task_lifecycle or not self.is_processing:
                    if self._shutdown_event.wait(0.5):
                        break
                    continue

                self._ensure_executor()

                independent_only = False
                if len(self._batch_running_ids) >= self.max_workers:
                    with self._lock:
                        has_independent_queued = any(
                            task
                            and task.get("status") == "queued"
                            and bool(task.get("_queued_independent"))
                            for task in self.tasks
                        )
                    if not has_independent_queued:
                        if self._shutdown_event.wait(0.1):
                            break
                        continue
                    independent_only = True

                target, run_index = self._pick_queued_task(independent_only=independent_only)
                if not target:
                    with self._lock:
                        self._recompute_processing_flag_locked()
                    if self._shutdown_event.wait(0.1):
                        break
                    continue

                independent = bool(target.pop("_queued_independent", False))
                self._submit_task(
                    target,
                    run_index,
                    independent=independent,
                )
            except Exception as exc:
                logger.error("Scheduler error: %s", exc, exc_info=True)
                if self._shutdown_event.wait(1):
                    break

            if self._shutdown_event.wait(0.2):
                break

    def _ensure_executor(self) -> None:
        """Create or recreate the batch executor when the worker count changes."""
        with self._executor_lock:
            if self._shutdown_event.is_set():
                raise RuntimeError("task manager is shutting down")
            workers = max(1, int(self.max_workers))
            changed = self._executor_workers != workers
            if self._executor and not changed:
                return
            if self._executor:
                try:
                    self._executor.shutdown(wait=False)
                except Exception:
                    pass

            self._executor = ThreadPoolExecutor(max_workers=workers)
            self._executor_workers = workers

    @staticmethod
    def _queue_started_at_value(task: Dict[str, Any]) -> float:
        values = [task.get("queued_at")]
        gpu_wait = task.get("gpu_wait")
        if isinstance(gpu_wait, dict):
            values.append(gpu_wait.get("started_at"))
        for raw in values:
            try:
                value = float(raw or 0.0)
            except (TypeError, ValueError):
                continue
            if value > 0 and value == value:
                return value
        return -1.0

    def _queued_candidates_locked(
        self,
        *,
        independent_only: bool,
    ) -> List[Dict[str, Any]]:
        # Only each serial submission's head may compete for a GPU. A later
        # task with a different visibility mask cannot pass its blocked predecessor.
        heads: dict[str, tuple[int, int]] = {}
        active_groups: set[str] = set()
        candidates = []
        for index, task in enumerate(self.tasks):
            if not task:
                continue
            status = normalize_task_status(task.get("status"))
            if status == "running":
                assignment = task.get("_gpu_assignment")
                group = assignment.get("_serial_batch") if isinstance(assignment, dict) else None
                if isinstance(group, str):
                    active_groups.add(group)
            if status != "queued" or (independent_only and not task.get("_queued_independent")):
                continue
            wait = task.get("gpu_wait")
            if isinstance(wait, dict):
                group, position = wait.get("_serial_batch"), wait.get("_queue_position")
                if isinstance(group, str) and type(position) is int:
                    if group not in heads or position < heads[group][0]:
                        heads[group] = (position, index)
                    continue
            if not self._queue_owned_elsewhere(task):
                candidates.append((index, task))
        if (
            self._submission_attempt_id and self._submission_attempt_id in heads
            and any(status == "running" for status, _ in self._submission_worker_states.values())
        ):
            active_groups.add(self._submission_attempt_id)
        candidates.extend(
            (index, self.tasks[index]) for group, (_, index) in heads.items()
            if group not in active_groups and not self._queue_owned_elsewhere(self.tasks[index])
        )
        ordered = sorted(
            candidates,
            key=lambda item: (
                item[1].get("name") in self._failed_claim_ids,
                self._queue_started_at_value(item[1]),
                -item[0],
            ),
        )
        return [task for _index, task in ordered]

    def _queued_candidate_locked(self, *, independent_only: bool) -> Dict[str, Any] | None:
        candidates = self._queued_candidates_locked(independent_only=independent_only)
        return candidates[0] if candidates else None

    def _pick_queued_task(self, *, independent_only: bool = False) -> tuple[Dict[str, Any] | None, int]:
        """Pick the next queued task and mark it running."""
        gpu_config = self._gpu_scheduler_config()
        with self._lock:
            gpu_enabled = any(
                self._task_gpu_scheduler_config(task, gpu_config).enabled
                for task in self._queued_candidates_locked(independent_only=independent_only)
            )
        if not gpu_enabled:
            with self._lock:
                task = self._queued_candidate_locked(independent_only=independent_only)
                if task:
                    run_index = self._next_run_index(task)
                    is_independent = bool(task.get("_queued_independent"))
                    task["status"] = "running"
                    task["run_index"] = run_index
                    self._mark_running_locked(task["name"], counts_for_batch=not is_independent)
                    self._recompute_processing_flag_locked()
                    return task, run_index
                self._recompute_processing_flag_locked()
            return None, 1

        return self._pick_queued_gpu_task(gpu_config, independent_only=independent_only)

    def _gpu_claim_store(self) -> RevisionFile:
        device = local_runner_device() or self.runner_host
        name = f".pyruns-gpu-{uuid.uuid5(uuid.NAMESPACE_OID, device).hex}.json"
        path = os.path.join(self.tasks_dir, name)
        validate_workspace_file(path, self.tasks_dir, label="GPU reservations")
        return RevisionFile(path, 1024 * 1024)

    def _gpu_claim_is_live(self, claim: Dict[str, Any]) -> bool:
        try:
            info = load_task_metadata(str(claim["directory"]), raise_error=True)
        except FileNotFoundError:
            info = {}
        except (OSError, ValueError):
            return True
        owner_pid = int(claim["pid"])
        actual = get_process_create_time(owner_pid)
        owner = actual is not None and actual == claim["created_at"]
        if info:
            index = active_task_run_index(info)
            matching = str(info.get("_attempt_id") or "") == claim["attempt"]
            if index > claim["run_index"] or (index == claim["run_index"] and matching and
                    info.get("status") in {"completed", "failed", "cancelled"}):
                return False
            if index == claim["run_index"] and matching and info.get("status") == "running":
                return owner or self._running_info_has_live_owner(info)
        # The runner may have reserved devices just before publishing its task.
        return owner or time.time() < float(claim["expires_at"])

    def _claim_gpu_devices(
        self, task: Dict[str, Any], run_index: int, gpu_ids: tuple[int, ...],
    ) -> str | None:
        claim_id = uuid.uuid4().hex
        accepted = False
        claim = {
            "directory": str(task["dir"]), "run_index": run_index,
            "attempt": str(task.get("_attempt_id") or ""),
            "pid": os.getpid(), "created_at": get_process_create_time(os.getpid()),
            "expires_at": time.time() + self.lease_seconds,
            "devices": list(gpu_ids),
        }

        def reserve(raw: bytes | None) -> bytes | None:
            nonlocal accepted
            claims = json.loads(raw) if raw else {}
            accepted = False
            for key, previous in list(claims.items()):
                if not set(gpu_ids).intersection(previous["devices"]):
                    continue
                if self._gpu_claim_is_live(previous):
                    return None
                del claims[key]
            claims[claim_id] = claim
            accepted = True
            return json.dumps(claims, separators=(",", ":")).encode("utf-8")

        self._gpu_claim_store().edit(reserve, timeout=0.5)
        return claim_id if accepted else None

    def _discard_gpu_claim(self, claim_id: str) -> None:
        def discard(raw: bytes | None) -> bytes | None:
            claims = json.loads(raw) if raw else {}
            if claims.pop(claim_id, None) is not None:
                return json.dumps(claims, separators=(",", ":")).encode("utf-8")
            return None

        self._gpu_claim_store().edit(discard, timeout=0.5)

    def _pick_queued_gpu_task(
        self,
        gpu_config: GpuSchedulerConfig,
        *,
        independent_only: bool,
    ) -> tuple[Dict[str, Any] | None, int]:
        """Evaluate one GPU queue pass and publish its device reservation."""

        monotonic_now = self.gpu_scheduler.clock()
        wall_now = time.time()
        wait_logs: List[tuple[Dict[str, Any], List[str]]] = []
        assignment_log: tuple[Dict[str, Any], GpuAssignment, List[str]] | None = None
        timeout_log: tuple[Dict[str, Any], int, float, float] | None = None
        gpu_wait_persists: List[tuple[str, str, Dict[str, Any], tuple[Any, ...]]] = []
        target: Dict[str, Any] | None = None
        result_run_index = 1
        workspace_env: Dict[str, str] | None = None
        project_gpu_config = gpu_config

        self.gpu_scheduler.snapshot(gpu_config, now=monotonic_now)
        try:
            reservation_error = self._sync_gpu_reservations_from_running_tasks()
            with self._lock:
                candidate_names = [
                    str(task.get("name", "") or "")
                    for task in self._queued_candidates_locked(independent_only=independent_only)
                ]
            for task_name in candidate_names:
                with self._lock:
                    candidate = self._resolve_identifier_locked(task_name)
                    if (
                        not candidate
                        or candidate.get("status") != "queued"
                        or self._queue_owned_elsewhere(candidate)
                        or (independent_only and not candidate.get("_queued_independent"))
                    ):
                        continue
                    is_independent = bool(candidate.get("_queued_independent"))
                    run_index = self._next_run_index(candidate)
                    observed_attempt = candidate.get("_attempt_id")
                    gpu_config = self._task_gpu_scheduler_config(candidate, project_gpu_config)
                    if not gpu_config.enabled:
                        candidate["status"] = "running"
                        candidate["run_index"] = run_index
                        self._mark_running_locked(task_name, counts_for_batch=not is_independent)
                        self._recompute_processing_flag_locked()
                        target, result_run_index = candidate, run_index
                if not gpu_config.enabled:
                    assert target is not None
                    if self._claim_task_for_run(target, run_index, counts_for_batch=not is_independent) is None:
                        self._restore_unsubmitted_task(target, run_index, independent=is_independent)
                        target = None
                        continue
                    break
                # Settings can live on a shared filesystem. A slow read must
                # not keep the registry locked against task views or Stop.
                if workspace_env is None:
                    workspace_env = _load_workspace_global_env(candidate.get("dir"))
                with self._lock:
                    current = self._resolve_identifier_locked(task_name)
                    if (
                        current is not candidate or current.get("status") != "queued"
                        or self._next_run_index(current) != run_index or current.get("_attempt_id") != observed_attempt
                    ):
                        continue
                    wait_state = self._ensure_gpu_wait_state(
                        candidate,
                        run_index,
                        gpu_config,
                        now=wall_now,
                    )
                    started_at = float(wait_state["started_at"])
                    deadline_at = wait_state.get("deadline_at")
                    waited = max(0.0, wall_now - started_at)
                    max_wait = float(wait_state["max_wait_seconds"])
                    # Match executor._prepare_env so admission checks see
                    # the same visibility mask as the eventual worker.
                    task_env = dict(os.environ)
                    task_env.update(workspace_env)
                    task_env.update(candidate.get("env", {}) or {})

                if deadline_at is not None and wall_now >= float(deadline_at):
                    try:
                        self._mark_failed_on_disk(
                            candidate,
                            event="failed",
                            reason="gpu_wait_timeout",
                            detail_lines=[
                                f"waited={self._format_duration(waited)}",
                                f"max_wait={self._format_duration(max_wait)}",
                            ],
                            expected_statuses={"queued"},
                            require_no_live_owner=True,
                            expected_runner_id=str(candidate.get("runner_id", "") or ""),
                            expected_run_index=active_task_run_index(candidate),
                        )
                    except (TaskClaimConflict, TaskStateConflict) as exc:
                        logger.info(
                            "GPU wait timeout skipped for %s because disk state changed: %s",
                            task_name,
                            exc,
                        )
                        latest = load_task_metadata(candidate["dir"])
                        if latest:
                            self._refresh_memory_task_from_disk_info(task_name, candidate["dir"], latest)
                    else:
                        self.gpu_scheduler.release(task_name)
                        timeout_log = (candidate, run_index, waited, max_wait)
                    break

                if reservation_error:
                    decision = GpuDecision(None, reservation_error, [])
                else:
                    decision = self.gpu_scheduler.try_reserve(
                        task_name,
                        run_index,
                        gpu_config,
                        task_env=task_env,
                        queued_since=monotonic_now - waited,
                        refresh_snapshot=False,
                    )

                claim_id = None
                if decision.assignment is not None:
                    try:
                        claim_id = self._claim_gpu_devices(candidate, run_index, tuple(decision.assignment.gpu_ids))
                    except BaseException:
                        self.gpu_scheduler.release(task_name)
                        raise
                    if claim_id is None:
                        self.gpu_scheduler.release(task_name)
                        decision = GpuDecision(None, "GPU reserved by another runner", [])

                with self._lock:
                    current = self._resolve_identifier_locked(task_name)
                    if (
                        current is None or current is not candidate or current.get("status") != "queued"
                        or self._next_run_index(current) != run_index or current.get("_attempt_id") != observed_attempt
                    ):
                        if decision.assignment is not None:
                            self.gpu_scheduler.release(task_name)
                        current = None
                    else:
                        run_index = self._next_run_index(current)
                        wait_changed = self._update_gpu_wait_state(
                            current,
                            run_index,
                            gpu_config,
                            decision,
                            waited=waited,
                            now=wall_now,
                        )

                        if decision.assignment is None:
                            if wait_changed:
                                wait_snapshot = copy.deepcopy(current.get("gpu_wait"))
                                wait_signature = self._gpu_wait_semantic_signature(wait_snapshot)
                                if isinstance(wait_snapshot, dict) and wait_signature is not None:
                                    gpu_wait_persists.append(
                                        (
                                            str(current.get("name", "") or ""),
                                            str(current.get("dir", "") or ""),
                                            wait_snapshot,
                                            wait_signature,
                                        )
                                    )
                            lines = self._gpu_wait_decision_lines(
                                current,
                                run_index,
                                gpu_config,
                                decision,
                                waited,
                                monotonic_now,
                            )
                            if lines:
                                wait_logs.append((current, lines))
                            self._recompute_processing_flag_locked()
                        else:
                            launch_env = dict(decision.assignment.env)
                            if not _cli_terminal_runtime_enabled():
                                # Runtime Env may change between a web reservation and process launch.
                                launch_env[CUDA_VISIBLE_DEVICES] = decision.assignment.cuda_visible_devices
                            assignment = dataclasses.replace(decision.assignment, run_index=run_index, env=launch_env)
                            current["_scheduled_env"] = launch_env
                            current["_gpu_assignment"] = self._gpu_assignment_to_dict(assignment)
                            current["_gpu_assignment"]["claim_id"] = claim_id
                            if serial_batch := wait_state.get("_serial_batch"):
                                current["_gpu_assignment"]["_serial_batch"] = serial_batch
                            current["status"] = "running"
                            current["run_index"] = run_index
                            self._mark_running_locked(current["name"], counts_for_batch=not is_independent)
                            self._recompute_processing_flag_locked()
                            assignment_log = (
                                current, assignment,
                                self._gpu_wait_status_lines(current, gpu_config, decision, waited),
                            )
                            target = current
                            result_run_index = run_index

                if current is None:
                    if claim_id is not None:
                        self._discard_gpu_claim(claim_id)
                    continue
                if target is not None and self._claim_task_for_run(
                    target,
                    run_index,
                    counts_for_batch=not is_independent,
                ) is None:
                    if claim_id is not None:
                        self._discard_gpu_claim(claim_id)
                    self._restore_unsubmitted_task(target, run_index, independent=is_independent)
                    target = None
                    assignment_log = None
                    # A claim race can reveal a newly running foreign task.
                    # Refresh reservations before evaluating another candidate.
                    reservation_error = self._sync_gpu_reservations_from_running_tasks()
                    continue
                if target is not None:
                    break
            with self._lock:
                self._recompute_processing_flag_locked()
        except (OSError, ValueError) as exc:
            logger.debug("Could not reserve GPU resources: %s", exc)
            return None, 1

        gpu_wait_changed = False
        for task_name, task_dir, wait_snapshot, wait_signature in gpu_wait_persists:
            if self._persist_gpu_wait_semantics(
                task_name,
                task_dir,
                wait_snapshot,
                wait_signature,
            ):
                gpu_wait_changed = True

        for wait_task, lines in wait_logs:
            self._append_gpu_wait_refresh(wait_task, lines)
        if gpu_wait_changed or wait_logs:
            self.trigger_update()
        if timeout_log:
            timeout_task, timeout_run_index, waited, max_wait = timeout_log
            self._append_gpu_queue_log(
                timeout_task,
                "GPU WAIT TIMEOUT",
                [
                    f"Run #{timeout_run_index} GPU wait timed out after {self._format_duration(waited)}",
                    f"max wait={self._format_duration(max_wait)}",
                ],
            )
            self.trigger_update()
        if assignment_log:
            self._append_gpu_assignment(*assignment_log)
        if target is not None:
            return target, result_run_index
        return None, 1

    def _submit_task(
        self,
        target: Dict[str, Any],
        run_index: int,
        *,
        independent: bool,
    ) -> None:
        """Persist a running state and submit one task to the chosen executor."""

        with self._shutdown_lock:
            if self._shutdown_event.is_set():
                return
            self._submit_task_before_shutdown(
                target,
                run_index,
                independent=independent,
            )

    def _submit_task_before_shutdown(
        self,
        target: Dict[str, Any],
        run_index: int,
        *,
        independent: bool,
    ) -> None:
        """Submit one task while the lifecycle lock is held."""

        claimed = self._claim_task_for_run(target, run_index, counts_for_batch=not independent)
        if claimed is None:
            self._restore_unsubmitted_task(target, run_index, independent=independent)
            return
        attempt_id = str(claimed.get("_attempt_id", "") or "") or None
        gpu_claim = (claimed.get("_gpu_assignment") or {}).get("claim_id")

        submission_ready = threading.Event()
        submission_accepted = False

        def run_after_submission(*args):
            # ThreadPoolExecutor can enqueue work and then fail to start a
            # thread.  Such an item must stay inert if another worker finds it.
            submission_ready.wait()
            if submission_accepted:
                return run_task_worker(*args)
            return None

        try:
            if independent:
                with self._executor_lock:
                    if not self._independent_executor:
                        self._independent_executor = ThreadPoolExecutor(max_workers=32)
                executor = self._independent_executor
            else:
                self._ensure_executor()
                executor = self._executor

            assert executor is not None
            run_config = target["config"]
            if isinstance(run_config, dict):
                run_config = OmegaConf.create(run_config)
            task_env = {str(k): str(v) for k, v in (target.get("env", {}) or {}).items()}
            task_env.update({str(k): str(v) for k, v in (target.get("_scheduled_env", {}) or {}).items()})
            future = executor.submit(
                run_after_submission,
                target["dir"],
                target["name"],
                target["created_at"],
                run_config,
                task_env,
                run_index,
                self.runner_id,
                self.runner_host,
                self.lease_seconds,
                attempt_id,
            )
            future.add_done_callback(
                lambda fut, tid=target["name"], rid=self.runner_id, run=run_index, aid=attempt_id: self._on_task_done(
                    fut,
                    tid,
                    expected_runner_id=rid,
                    expected_run_index=run,
                    expected_attempt_id=aid,
                    gpu_claim_id=gpu_claim,
                )
            )
            logger.debug(
                "Submitted task %s to %s executor (batch_running=%d/%d, local_running=%d)",
                target["name"],
                "independent" if independent else "batch",
                len(self._batch_running_ids),
                self.max_workers,
                len(self._running_ids),
            )
            if attempt_id is not None and attempt_id == self._submission_attempt_id:
                # Record the worker before submission_ready releases it.
                with self._lock:
                    self._submission_worker_states[(target["name"], run_index)] = ("running", False)
            submission_accepted = True
        except Exception as exc:
            self._finalize_task_attempt(
                target["name"],
                expected_runner_id=self.runner_id,
                expected_run_index=run_index,
                error=exc,
                reason="submission_error",
                expected_attempt_id=attempt_id,
                detail_lines=[f"independent={independent}"],
            )
            logger.error("Failed to submit task %s: %s", target["name"], exc)
            if gpu_claim:
                self._release_gpu_claim(gpu_claim)
        finally:
            submission_ready.set()

    def _restore_unsubmitted_task(
        self, target: Dict[str, Any], run_index: int, *, independent: bool,
    ) -> None:
        """Release a rejected dispatch without clearing a newer local run."""
        task_name = str(target["name"])
        task_dir = str(target["dir"])
        queued_at = target.get("queued_at")
        with self._lock:
            observed = self._tasks_by_name.get(task_name)
            revision = observed.get("_registry_revision", 0) if observed else 0
        try:
            info = load_task_metadata(task_dir)
            if info:
                info = self._strip_queued_placeholder_run(info)
        except (OSError, ValueError):
            info = None

        with self._lock:
            current = self._tasks_by_name.get(task_name)
            if current and self._same_task_dir(current.get("dir"), task_dir):
                if (
                    current.get("status") == "running" and self._is_current_runner(current)
                    and (active_task_run_index(current) != run_index or not task_attempt_matches(current, target.get("_attempt_id")))
                ):
                    return
                if info and current is observed and current.get("_registry_revision", 0) == revision:
                    self._apply_info_to_task(current, info)
                if (
                    current.get("status") == "running" and self._is_current_runner(current)
                    and (active_task_run_index(current) != run_index or not task_attempt_matches(current, target.get("_attempt_id")))
                ):
                    return
                if current.get("status") == "queued":
                    if (
                        self._is_current_runner(current) and self._next_run_index(current) == run_index
                        and current.get("queued_at") == queued_at
                    ):
                        current["_queued_independent"] = independent
                else:
                    current.pop("_queued_independent", None)
            self._clear_running_locked(task_name)
            self.gpu_scheduler.release(task_name)
            self._recompute_processing_flag_locked()
        self.trigger_update()

    def _on_task_done(
        self,
        future: Future,
        task_id: str,
        *,
        expected_runner_id: str,
        expected_run_index: int,
        expected_attempt_id: str | None = None,
        gpu_claim_id: str | None = None,
    ) -> None:
        """Handle worker completion and pull final state from disk."""
        track_submission = (
            expected_runner_id == self.runner_id and expected_attempt_id is not None
            and expected_attempt_id == self._submission_attempt_id
        )
        worker_error = None
        worker_status = "failed"
        worker_finished = False
        try:
            exc = future.exception()
            if exc:
                worker_error = exc
                logger.error("Worker for %s raised: %s", task_id, exc)
            elif track_submission or gpu_claim_id:
                result = future.result()
                if isinstance(result, dict) and result.get("status") in ("completed", "failed", "cancelled"):
                    worker_status = result["status"]
                    worker_finished = result.get("child_process_terminated", True) is not False
        except CancelledError as exc:
            worker_error = exc
        except Exception:
            pass

        try:
            self._finalize_task_attempt(
                task_id,
                expected_runner_id=expected_runner_id,
                expected_run_index=expected_run_index,
                expected_attempt_id=expected_attempt_id,
                error=worker_error,
            )
        finally:
            if worker_finished and gpu_claim_id:
                self._release_gpu_claim(gpu_claim_id)
            if track_submission:
                with self._lock:
                    key = (task_id, expected_run_index)
                    if key in self._submission_worker_states:
                        self._submission_worker_states[key] = (worker_status, worker_finished)

    def _release_gpu_claim(self, claim_id: str) -> None:
        try:
            self._discard_gpu_claim(claim_id)
        except (OSError, ValueError) as exc:
            logger.debug("Could not remove completed GPU reservation: %s", exc)

    def _finalize_task_attempt(
        self,
        task_id: str,
        *,
        expected_runner_id: str,
        expected_run_index: int,
        expected_attempt_id: str | None = None,
        error: BaseException | None = None,
        reason: str = "worker_exception",
        detail_lines: List[str] | None = None,
    ) -> None:
        """Reconcile a finished worker or a rejected executor submission."""
        with self._lock:
            task = self._tasks_by_name.get(task_id)
            if not task:
                self._clear_running_locked(task_id)
                self.gpu_scheduler.release(task_id)
                self._recompute_processing_flag_locked()
                return
            task_dir = str(task.get("dir", "") or "")
            revision = task.get("_registry_revision", 0)

        try:
            info = load_task_metadata(task_dir)
        except Exception:
            info = None

        persistence_error = None
        if info:
            try:
                info, _ = recover_run_result(task_dir, info)
            except (OSError, ValueError) as exc:
                persistence_error = exc
                logger.warning("Could not replay task completion for %s: %s", task_id, exc)
            info = self._strip_queued_placeholder_run(info)
            disk_status = str(info.get("status", "") or "").lower()
            same_run = active_task_run_index(info) == expected_run_index
            same_active_owner = (
                disk_status not in {"queued", "running"}
                or str(info.get("runner_id", "") or "") == expected_runner_id
            )
            same_generation = same_run and same_active_owner and task_attempt_matches(info, expected_attempt_id)
        else:
            disk_status = ""
            same_generation = False

        if error and persistence_error is None and same_generation and disk_status in {"queued", "running"}:
            try:
                self._mark_failed_on_disk(
                    {
                        "name": task_id,
                        "dir": task_dir,
                        "run_index": expected_run_index,
                    },
                    reason=reason,
                    detail_lines=[f"exception={type(error).__name__}: {error}", *(detail_lines or [])],
                    lock_timeout_sec=_STOP_TASK_STATE_TIMEOUT_SEC,
                    expected_statuses={disk_status},
                    expected_runner_id=expected_runner_id,
                    expected_run_index=expected_run_index,
                    expected_attempt_id=expected_attempt_id,
                )
            except (TaskClaimConflict, TaskStateConflict):
                pass
            except (OSError, ValueError) as exc:
                persistence_error = exc
                logger.warning("Could not persist task completion for %s: %s", task_id, exc)
            try:
                info = load_task_metadata(task_dir)
            except Exception:
                info = None

        with self._lock:
            current = self._tasks_by_name.get(task_id)
            if current is None:
                self._clear_running_locked(task_id)
                self.gpu_scheduler.release(task_id)
            elif self._same_task_dir(current.get("dir"), task_dir):
                unchanged = current is task and current.get("_registry_revision", 0) == revision
                if info and unchanged:
                    self._apply_info_to_task(current, info)
                if (
                    (not info or persistence_error is not None)
                    and active_task_run_index(current) == expected_run_index
                    and current.get("runner_id") == expected_runner_id
                    and task_attempt_matches(current, expected_attempt_id)
                    and current.get("status") in {"queued", "running"}
                ):
                    # Finished workers and rejected submissions must not leave
                    # a slot occupied because their terminal write failed.
                    error_message = (
                        f"Could not persist final task metadata: {persistence_error}"
                        if persistence_error is not None
                        else "Final task metadata could not be read"
                    )
                    self._apply_info_to_task(
                        current, self._info_with_pending_terminal_write(current, error_message),
                    )
                current_status = str(current.get("status", "") or "").lower()
                if (
                    active_task_run_index(current) == expected_run_index
                    and task_attempt_matches(current, expected_attempt_id)
                    and (current_status not in {"queued", "running"} or current.get("_terminal_write_pending"))
                ):
                    self._clear_running_locked(task_id)
                    self._clear_gpu_schedule_state(current)
                    self.gpu_scheduler.release(task_id)
            self._recompute_processing_flag_locked()

        self.trigger_update()

    def _cleanup_on_shutdown(self) -> None:
        """Stop active tasks owned by this manager when the app shuts down."""
        with self._shutdown_lock:
            if self._shutdown_cleanup_done or self._shutdown_cleanup_in_progress:
                return
            self._shutdown_cleanup_in_progress = True

        completed = False
        try:
            completed = self._perform_shutdown_cleanup()
        finally:
            with self._shutdown_lock:
                self._shutdown_cleanup_in_progress = False
                if completed:
                    self._shutdown_cleanup_done = True

    def _perform_shutdown_cleanup(self) -> bool:
        """Perform one cleanup attempt and report whether it completed."""

        logger.debug("Task manager shutting down; checking tasks owned by this runner.")
        acquired = self._lock.acquire(timeout=2.0)
        if not acquired:
            logger.warning("Skip shutdown cleanup: task manager lock not acquired in time.")
            return False

        try:
            active_tasks = [
                task
                for task in self.tasks
                if task and task.get("status") in ("running", "queued")
                and task_storage_scope(task.get("dir", "")) != "remote"
            ]
        finally:
            self._lock.release()

        changed = False
        for task in active_tasks:
            status = task.get("status")
            task_name = str(task.get("name", ""))
            disk_info = load_task_metadata(task["dir"])
            if not disk_info and not os.path.isdir(task["dir"]):
                if not self._is_current_runner(task):
                    continue
                termination_verified = status != "running"
                if status == "running":
                    pid, created_at = self._current_process_identity(task)
                    if pid and created_at is not None and self._should_kill_task_process(task):
                        try:
                            pid_value = int(pid)
                            if pid_value != os.getpid():
                                logger.info(
                                    "Shutdown cleanup: terminating running process %s for deleted task %s",
                                    pid_value,
                                    task_name,
                                )
                                termination_verified = bool(
                                    kill_process(
                                        pid_value,
                                        expected_create_time=created_at,
                                    )
                                )
                        except Exception as exc:
                            logger.warning("Failed to kill pid %s on shutdown cleanup: %s", pid, exc)
                if not termination_verified:
                    logger.warning(
                        "Shutdown cleanup kept deleted task %s active because process termination "
                        "was not verified",
                        task_name,
                    )
                    continue
                with self._lock:
                    current = self._resolve_identifier_locked(task_name)
                    if current:
                        current["status"] = "failed"
                        self._invalidate_task_page_cache_locked()
                        self._clear_running_locked(task_name)
                        self.gpu_scheduler.release(task_name)
                        changed = True
                continue
            disk_status = str((disk_info or {}).get("status", status) or "").lower()
            if disk_info and disk_status not in {"queued", "running"}:
                continue
            # Every UI sees the same task records on a shared workspace, but
            # shutdown may only stop and finalize work claimed by this
            # TaskManager. An expired foreign lease does not transfer process
            # ownership to the observer that happens to be shutting down.
            if disk_info and not self._is_current_runner(disk_info):
                continue
            expected_runner_id = str((disk_info or {}).get("runner_id", "") or "")
            expected_run_index = active_task_run_index(disk_info or {})
            termination_verified = True
            if disk_status == "running":
                pid, created_at = self._current_process_identity(disk_info or {})
                if not pid:
                    try:
                        self._persist_pending_stop_summary(
                            task,
                            event="stopped",
                            reason="system_shutdown",
                            detail_lines=["detail=Shutdown requested before the child PID was published."],
                            lock_timeout_sec=_STOP_TASK_STATE_TIMEOUT_SEC,
                            expected_statuses={"running"},
                            require_current_runner=True,
                            expected_runner_id=expected_runner_id,
                            expected_run_index=expected_run_index,
                        )
                    except (TaskClaimConflict, TaskStateConflict, TimeoutError) as exc:
                        logger.warning("Could not defer shutdown stop for %s: %s", task_name, exc)
                        continue
                    changed = True
                    continue
                if pid and self._should_kill_task_process(disk_info or {}):
                    try:
                        logger.info(
                            "Shutdown cleanup: terminating running process %s for task %s",
                            pid,
                            task_name,
                        )
                        termination_verified = bool(
                            created_at is not None
                            and kill_process(
                                int(pid),
                                expected_create_time=created_at,
                            )
                        )
                    except Exception as exc:
                        termination_verified = False
                        logger.warning("Failed to kill pid %s on shutdown cleanup: %s", pid, exc)
            if not termination_verified:
                logger.warning(
                    "Shutdown cleanup left %s running because process termination was not verified",
                    task_name,
                )
                continue

            try:
                self._mark_failed_on_disk(
                    task,
                    event="stopped",
                    reason="system_shutdown",
                    detail_lines=["detail=Task forcibly terminated due to system shutdown or Ctrl+C."],
                    lock_timeout_sec=_STOP_TASK_STATE_TIMEOUT_SEC,
                    expected_statuses={disk_status},
                    expected_runner_id=expected_runner_id,
                    expected_run_index=expected_run_index,
                )
            except (TaskClaimConflict, TaskStateConflict, TimeoutError) as exc:
                logger.warning("Could not persist shutdown state for %s yet: %s", task_name, exc)
                continue

            with self._lock:
                current = self._resolve_identifier_locked(task_name)
                if (
                    current
                    and active_task_run_index(current) == expected_run_index
                    and str(current.get("status", "") or "").lower()
                    not in {"queued", "running"}
                ):
                    self._clear_running_locked(task_name)
                    self.gpu_scheduler.release(task_name)
                    changed = True

        with self._lock:
            self._recompute_processing_flag_locked()

        if changed:
            self.trigger_update()
        return True

    def shutdown(self) -> None:
        """Stop background scheduling and release executors promptly."""
        with self._shutdown_lock:
            self._shutdown_event.set()
        with self._lock:
            self._search_view_cache.clear()
            self._invalidate_task_page_cache_locked()
        if self.owns_task_lifecycle:
            try:
                self._cleanup_on_shutdown()
            except Exception as exc:
                logger.warning("Shutdown cleanup failed and will remain retryable: %s", exc)

        with self._shutdown_lock:
            if self._shutdown_cleanup_done and self._atexit_registered:
                try:
                    atexit.unregister(self._atexit_callback)
                except ValueError:
                    pass
                self._atexit_registered = False

        with self._executor_lock:
            executors = [self._executor, self._independent_executor]
            self._executor = None
            self._independent_executor = None
            self._executor_workers = 0

        for executor in executors:
            if executor is None:
                continue
            try:
                # Claimed workers must run long enough to consume a pending
                # pre-spawn stop request; cancelling their Future would leave
                # the task permanently running without a child PID.
                executor.shutdown(wait=False)
            except Exception as exc:
                logger.debug("Executor shutdown failed: %s", exc)

    def _resolve_identifier_locked(self, identifier: str | None) -> Dict[str, Any] | None:
        """Resolve a task in this device's execution scope."""
        if not identifier:
            return None
        task = self._tasks_by_name.get(identifier)
        return task if task and task_storage_scope(task.get("dir", "")) != "remote" else None

    @staticmethod
    def _latest_pid(info: Dict[str, Any]) -> Any:
        pids = info.get("pids", [])
        if not isinstance(pids, list):
            return None
        for pid in reversed(pids):
            if pid:
                return pid
        return None

    @staticmethod
    def _current_process_identity(
        info: Dict[str, Any],
    ) -> tuple[int | None, float | None]:
        """Return the PID identity for the current run slot, never an older run."""

        try:
            run_index = int(info.get("run_index", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            return None, None
        if run_index <= 0:
            return None, None

        pids = info.get("pids")
        if not isinstance(pids, (list, tuple)) or run_index > len(pids):
            return None, None
        try:
            pid = int(pids[run_index - 1])
        except (TypeError, ValueError, OverflowError):
            return None, None
        if pid <= 0:
            return None, None

        create_times = info.get("pid_create_times")
        if not isinstance(create_times, (list, tuple)) or run_index > len(create_times):
            return pid, None
        try:
            created_at = float(create_times[run_index - 1])
        except (TypeError, ValueError, OverflowError):
            return pid, None
        if not math.isfinite(created_at) or created_at <= 0:
            return pid, None
        return pid, created_at

    @staticmethod
    def _verified_run_process_time(info: Dict[str, Any], pid: int, recorded: float | None) -> float | None:
        if recorded is None:
            return None
        if process_identity_matches(pid, recorded):
            return recorded
        attempt_id = str(info.get("_attempt_id") or "")
        if not attempt_id or "microsoft" not in platform.release().lower() or runner_location(info) != "local":
            return None
        # WSL can change the wall-clock boot time used to compute a process's
        # creation time. Verify the unique launch markers and recheck the PID.
        observed = get_process_create_time(pid)
        if observed is not None and process_environment_matches(pid, {
            ENV_KEY_RUN_ATTEMPT_ID: attempt_id,
            ENV_KEY_RUN_INDEX: str(info["run_index"]),
        }) and process_identity_matches(pid, observed):
            return observed
        return None

    def _latest_pid_from_disk(self, task: Dict[str, Any]) -> Any:
        task_info = load_task_metadata(task["dir"])
        return self._latest_pid(task_info) if task_info else None

    def _set_runner_lease_fields(self, info: Dict[str, Any]) -> None:
        now = time.time()
        info["runner_id"] = self.runner_id
        info["runner_host"] = self.runner_host
        record_runner_device(info)
        info["lease_heartbeat"] = now
        # Heartbeat scheduling uses monotonic time, but the shared deadline
        # is wall-clock based.  Do not shorten a live lease after a clock
        # correction.  A new owner can still replace an expired deadline.
        extension = now + max(1, int(self.lease_seconds))
        try:
            previous = float(info.get("lease_until", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            previous = 0.0
        if not math.isfinite(previous) or previous < 0:
            previous = 0.0
        info["lease_until"] = max(previous, extension)

    def _refresh_queued_runner_leases(self) -> None:
        """Keep queued and starting tasks owned while they wait for execution."""

        now = time.monotonic()
        interval = min(DEFAULT_RUNNER_HEARTBEAT_SECONDS, max(1.0, self.lease_seconds / 3))
        if now - self._last_queued_lease_heartbeat < interval:
            return
        self._last_queued_lease_heartbeat = now
        self._refresh_starting_runner_leases()

        with self._lock:
            queued = [
                (
                    task,
                    task.get("_registry_revision", 0),
                    str(task.get("name", "") or ""),
                    str(task.get("dir", "") or ""),
                    self._next_run_index(task),
                    self._queue_started_at_value(task),
                    copy.deepcopy(task.get("gpu_wait")) if isinstance(task.get("gpu_wait"), dict) else None,
                    task.get("_attempt_id"),
                )
                for task in self.tasks
                if task and task.get("status") == "queued" and not self._queue_owned_elsewhere(task)
            ]

        for task, revision, task_name, task_dir, run_index, queued_at, gpu_wait, attempt_id in queued:
            if not task_name or not task_dir:
                continue

            def _apply(
                info: Dict[str, Any],
                run_index: int = run_index,
                queued_at: float = queued_at,
                gpu_wait: Dict[str, Any] | None = gpu_wait,
                attempt_id: str | None = attempt_id,
                task_dir: str = task_dir,
            ) -> None:
                if not task_attempt_matches(info, attempt_id):
                    raise TaskStateConflict("task attempt changed before lease renewal")
                if str(info.get("status", "") or "").lower() != "queued":
                    raise TaskStateConflict("task is no longer queued")
                if self._next_run_index(info) != run_index or self._queue_started_at_value(info) != queued_at:
                    raise TaskStateConflict("task queue changed before lease renewal")
                if self._queue_owned_elsewhere(info, task_dir):
                    raise TaskClaimConflict("queued task already owned by another runner")
                self._set_runner_lease_fields(info)
                if isinstance(gpu_wait, dict):
                    info["gpu_wait"] = copy.deepcopy(gpu_wait)

            try:
                updated = update_task_metadata(task_dir, _apply)
            except (FileNotFoundError, TaskClaimConflict, TaskStateConflict):
                continue
            except (OSError, ValueError) as exc:
                logger.debug("Could not renew queued task %s yet: %s", task_name, exc)
                continue
            with self._lock:
                current = self._resolve_identifier_locked(task_name)
                if (
                    current is task and current.get("_registry_revision", 0) == revision
                    and self._same_task_dir(current.get("dir"), task_dir)
                ):
                    self._apply_info_to_task(current, updated)
                    self._failed_claim_ids.discard(task_name)

    def _refresh_starting_runner_leases(self) -> None:
        """Bridge executor admission and worker preparation until a PID is saved."""
        with self._lock:
            starting = [
                (task, task.get("_registry_revision", 0), name, str(task["dir"]), active_task_run_index(task), task.get("_attempt_id"))
                for name in self._running_ids
                if (task := self._tasks_by_name.get(name))
                and task.get("status") == "running" and self._is_current_runner(task)
                and self._current_process_identity(task)[0] is None
            ]
        for task, revision, task_name, task_dir, run_index, attempt_id in starting:
            def _renew(info: Dict[str, Any], run_index: int = run_index, attempt_id: str | None = attempt_id) -> None:
                if (
                    info.get("status") != "running" or not self._is_current_runner(info)
                    or active_task_run_index(info) != run_index
                    or self._current_process_identity(info)[0] is not None
                    or not task_attempt_matches(info, attempt_id)
                ):
                    raise TaskStateConflict("task already left its starting state")
                self._set_runner_lease_fields(info)

            try:
                updated = update_task_metadata(task_dir, _renew)
            except (TaskClaimConflict, TaskStateConflict):
                continue
            except (OSError, ValueError) as exc:
                logger.debug("Could not renew starting task %s yet: %s", task_name, exc)
                continue
            with self._lock:
                current = self._tasks_by_name.get(task_name)
                if (
                    current is task and current.get("_registry_revision", 0) == revision
                    and self._same_task_dir(current.get("dir"), task_dir)
                ):
                    self._apply_info_to_task(current, updated)

    @staticmethod
    def _clear_runner_lease_fields(info: Dict[str, Any]) -> None:
        for key in ("runner_id", "runner_host", "runner_device", "lease_heartbeat", "lease_until", "_gpu_wait_override"):
            info.pop(key, None)

    def _claim_task_for_run(
        self,
        task: Dict[str, Any],
        run_index: int,
        *,
        counts_for_batch: bool,
    ) -> Dict[str, Any] | None:
        """Atomically claim one task before submitting it to a local worker."""
        task_name = str(task.get("name", "") or "")
        task_dir = str(task.get("dir", "") or "")
        if not task_name or not task_dir:
            return None
        with self._lock:
            current = self._resolve_identifier_locked(task_name)
            if not current or not self._same_task_dir(current.get("dir"), task_dir):
                return None
            dispatch = dict(task)

        info_path = os.path.join(task_dir, TASK_INFO_FILENAME)
        if not os.path.isfile(info_path):
            return None

        def _apply(info: Dict[str, Any]) -> None:
            if info.get("_creation_rollback"):
                raise TaskStateConflict("task is being rolled back after failed creation")
            self._guard_namespace_operation(info)
            status = str(info.get("status", "pending") or "pending").lower()
            if not task_attempt_matches(info, dispatch.get("_attempt_id")):
                raise TaskStateConflict("task attempt changed before claim")
            if status == "running":
                if not self._is_current_runner(info):
                    raise TaskClaimConflict("task already owned by another runner")
                if active_task_run_index(info) != run_index:
                    raise TaskStateConflict("task run changed before claim")
            elif status == "queued":
                if self._queue_owned_elsewhere(info, task_dir):
                    raise TaskClaimConflict("queued task already owned by another runner")
                if info.get("cancel_requested_at"):
                    raise TaskStateConflict("queued task already has a stop request")
                if self._next_run_index(info) != run_index:
                    raise TaskStateConflict("queued task run changed before claim")
            else:
                raise TaskStateConflict(f"task is no longer claimable: {status}")
            info["status"] = "running"
            info["run_index"] = run_index
            slot = ensure_run_slot(info, run_index)
            info["run_attempt_ids"][slot] = str(info.get("_attempt_id", "") or "")
            policy = self._task_gpu_scheduler_config(info, self._gpu_scheduler_config())
            history = dict(info.get("gpu_wait_runs", {}) or {})
            history[str(run_index)] = dataclasses.asdict(policy)
            info["gpu_wait_runs"] = history
            self._clear_gpu_wait_info(info)
            scheduled_env = task.get("_scheduled_env")
            if isinstance(scheduled_env, dict) and scheduled_env:
                info["_scheduled_env"] = {str(k): str(v) for k, v in scheduled_env.items() if str(k)}
            else:
                info.pop("_scheduled_env", None)
            assignment = task.get("_gpu_assignment")
            if isinstance(assignment, dict) and assignment:
                info["_gpu_assignment"] = copy.deepcopy(assignment)
            else:
                info.pop("_gpu_assignment", None)
            self._set_runner_lease_fields(info)

        try:
            updated = update_task_metadata(task_dir, _apply)
        except (FileNotFoundError, TaskClaimConflict, TaskStateConflict) as exc:
            logger.info("Skip submitting %s: %s", task_name, exc)
            return None
        except (OSError, ValueError) as exc:
            self._restore_unsubmitted_task(dispatch, run_index, independent=not counts_for_batch)
            with self._lock:
                current = self._tasks_by_name.get(task_name)
                still_queued = current is not None and current.get("status") == "queued"
                if still_queued:
                    self._failed_claim_ids.add(task_name)
            if not still_queued:
                self._finalize_task_attempt(
                    task_name,
                    expected_runner_id=self.runner_id,
                    expected_run_index=run_index,
                    expected_attempt_id=dispatch.get("_attempt_id"),
                    error=exc,
                    reason="claim_error",
                )
            raise

        with self._lock:
            current = self._resolve_identifier_locked(task_name)
            if current and self._same_task_dir(current.get("dir"), task_dir):
                self._apply_info_to_task(current, updated)
                current["status"] = "running"
                self._failed_claim_ids.discard(task_name)
                self._mark_running_locked(current["name"], counts_for_batch=counts_for_batch)
                self._recompute_processing_flag_locked()
            else:
                return None
        return updated

    def _sync_status_to_disk(
        self,
        identifier: str,
        status: str,
        run_index: int = 1,
        *,
        expected_statuses: set[str] | None = None,
        expected_run_index: int | None = None,
        counts_for_batch: bool = True,
        gpu_wait: Dict[str, Any] | None = None,
        gpu_wait_rule: str | None = None,
        gpu_wait_config: GpuSchedulerConfig | None = None,
        attempt_id: str | None = None,
        expected_task_identity: str | None = None,
    ) -> bool:
        """Persist transient queue/running status changes."""
        with self._lock:
            task = self._resolve_identifier_locked(identifier)
            if not task:
                return False
            task_dir = task["dir"]
        info_path = os.path.join(task_dir, TASK_INFO_FILENAME)
        if not os.path.isfile(info_path):
            return False
        expected = {str(item).lower() for item in (expected_statuses or set())}
        next_status = str(status or "").lower()

        def _apply(task_info: Dict[str, Any]) -> None:
            if expected_task_identity is not None:
                self._require_task_identity(task_dir, expected_task_identity)
            if task_info.get("_creation_rollback"):
                raise TaskStateConflict("task is being rolled back after failed creation")
            self._guard_namespace_operation(task_info)
            current_status = str(task_info.get("status", "pending") or "pending").lower()
            if expected and current_status not in expected:
                raise TaskStateConflict(
                    f"expected {sorted(expected)}, found {current_status}"
                )
            actual_next_run = self._next_run_index(task_info)
            if expected_run_index is not None and (
                type(expected_run_index) is not int
                or expected_run_index <= 0
                or run_index != expected_run_index
            ):
                raise TaskStateConflict("invalid expected task run")
            if next_status in {"queued", "running"} and actual_next_run != run_index:
                raise TaskStateConflict(
                    f"expected next run {run_index}, found {actual_next_run}"
                )
            if next_status in {"queued", "running"} and (
                (current_status == "running" and not self._is_current_runner(task_info))
                or (current_status == "queued" and self._queue_owned_elsewhere(task_info, task_dir))
            ):
                raise TaskClaimConflict("task already owned by another runner")
            if next_status in {"queued", "running"} and current_status not in {"queued", "running"}:
                # Stop markers belong to the previous attempt. Preserve any
                # current request when dispatching an already queued run.
                task_info.pop("cancel_requested_at", None)
                task_info.pop("_pending_stop_summary", None)
                task_info.pop("_cancel_request_reason", None)
                task_info["_attempt_id"] = attempt_id or uuid.uuid4().hex
            task_info["status"] = next_status
            # The effective GPU Queue policy belongs to this attempt, never to
            # future reruns. This also freezes task and project defaults while
            # a run is waiting for capacity.
            task_info.pop("gpu_wait_rule", None)
            task_info.pop("_gpu_wait_override", None)
            if gpu_wait_rule is not None and next_status in {"queued", "running"}:
                override: Dict[str, Any] = {
                    "attempt_id": task_info["_attempt_id"], "rule": gpu_wait_rule,
                }
                if gpu_wait_config is not None:
                    override["config"] = dataclasses.asdict(gpu_wait_config)
                task_info["_gpu_wait_override"] = override
            if next_status == "running":
                task_info["run_index"] = run_index
                slot = ensure_run_slot(task_info, run_index)
                task_info["run_attempt_ids"][slot] = str(task_info.get("_attempt_id", "") or "")
            task_info.pop("_queued_run_index", None)
            if next_status == "queued":
                self._trim_run_slots(task_info, self._realized_run_slot_count(task_info))
                started_at = (
                    float(gpu_wait.get("started_at", 0.0) or 0.0)
                    if isinstance(gpu_wait, dict)
                    else time.time()
                )
                task_info["queued_at"] = started_at if started_at > 0 else time.time()
                if isinstance(gpu_wait, dict):
                    task_info["gpu_wait"] = copy.deepcopy(gpu_wait)
                else:
                    task_info.pop("gpu_wait", None)
            else:
                self._clear_gpu_wait_info(task_info)
            if next_status in {"queued", "running"}:
                self._set_runner_lease_fields(task_info)
            else:
                self._clear_runner_lease_fields(task_info)
            if next_status != "running":
                self._clear_gpu_schedule_info(task_info)

        try:
            updated = update_task_metadata(task_dir, _apply)
        except (FileNotFoundError, TaskClaimConflict, TaskStateConflict) as exc:
            logger.info("Skip syncing %s as %s: %s", identifier, status, exc)
            try:
                refreshed = load_task_metadata(task_dir)
            except Exception:
                refreshed = None
            if refreshed:
                refreshed = self._strip_queued_placeholder_run(refreshed)
            with self._lock:
                current = self._resolve_identifier_locked(identifier)
                if current and refreshed:
                    self._apply_info_to_task(current, refreshed)
                self._clear_running_locked(identifier)
                self.gpu_scheduler.release(identifier)
                self._clear_gpu_schedule_state(current or {})
                self._recompute_processing_flag_locked()
            self.trigger_update()
            return False

        with self._lock:
            current = self._resolve_identifier_locked(identifier)
            if current and updated and self._same_task_dir(current.get("dir"), task_dir):
                self._apply_info_to_task(current, updated)
                self._failed_claim_ids.discard(identifier)
                if current["status"] == "running":
                    self._mark_running_locked(identifier, counts_for_batch=counts_for_batch)
                elif current.get("status") != "running":
                    self._clear_running_locked(identifier)
                self._recompute_processing_flag_locked()
        return True

    def _settings_root(self) -> str:
        """Return the workspace root used for shared settings."""

        return os.path.dirname(os.path.abspath(self.tasks_dir))

    def _gpu_scheduler_config(self) -> GpuSchedulerConfig:
        """Load the current workspace GPU scheduler settings."""

        config = GpuSchedulerConfig.from_settings(load_settings(self._settings_root()))
        # CLI submissions have always opted out of the Web Runtime default.
        # Keep that boundary while still allowing an explicit task GPU Queue
        # rule to apply to CLI reruns.
        if _cli_terminal_runtime_enabled():
            config.enabled = False
        return config

    @staticmethod
    def _stored_gpu_queue_rule(task: Dict[str, Any]) -> str | None:
        """Return a canonical task GPU Queue default, ignoring stale metadata."""

        raw = task.get("gpu_queue")
        if raw is None or not str(raw).strip():
            return None
        try:
            return parse_gpu_wait_rule(str(raw)).canonical
        except ValueError:
            logger.warning("Ignoring invalid task GPU Queue rule: %r", raw)
            return None

    @staticmethod
    def _active_gpu_wait_override(task: Dict[str, Any]) -> Dict[str, Any] | None:
        """Read the policy marker attached to the current active attempt."""
        if task.get("status") not in {"queued", "running"}:
            return None
        override = task.get("_gpu_wait_override")
        if (
            isinstance(override, dict)
            and override.get("attempt_id")
            and override.get("attempt_id") == task.get("_attempt_id")
            and isinstance(override.get("rule"), str)
        ):
            return override
        return None

    @staticmethod
    def _active_gpu_wait_rule(task: Dict[str, Any]) -> str | None:
        """Read only the compact rule attached to the current active attempt."""
        override = TaskManager._active_gpu_wait_override(task)
        return override.get("rule") if override is not None else None

    @staticmethod
    def _active_gpu_wait_config(task: Dict[str, Any]) -> GpuSchedulerConfig | None:
        """Restore the complete effective policy when it was persisted."""
        override = TaskManager._active_gpu_wait_override(task)
        raw = override.get("config") if override is not None else None
        if not isinstance(raw, dict):
            return None
        fields = {field.name for field in dataclasses.fields(GpuSchedulerConfig)}
        values = {name: raw[name] for name in fields if name in raw}
        try:
            return GpuSchedulerConfig(**values)
        except (TypeError, ValueError):
            logger.warning("Ignoring invalid active GPU Queue configuration: %r", raw)
            return None

    @staticmethod
    def _task_gpu_scheduler_config(
        task: Dict[str, Any], project: GpuSchedulerConfig, override: str | None = None,
    ) -> GpuSchedulerConfig:
        if override is None:
            active_config = TaskManager._active_gpu_wait_config(task)
            if active_config is not None:
                return active_config
        rule = override if override is not None else TaskManager._active_gpu_wait_rule(task)
        if rule is None:
            rule = TaskManager._stored_gpu_queue_rule(task)
        return GpuSchedulerConfig.from_wait_rule(rule) if rule is not None else project

    @staticmethod
    def _new_gpu_wait_state(
        run_index: int,
        config: GpuSchedulerConfig,
        *,
        started_at: float | None = None,
    ) -> Dict[str, Any]:
        start = float(time.time() if started_at is None else started_at)
        max_wait = max(0.0, float(config.max_wait_seconds))
        return {
            "state": "waiting",
            "run_index": int(run_index),
            "started_at": start,
            "deadline_at": start + max_wait if max_wait else None,
            "waited_seconds": 0.0,
            "remaining_seconds": max_wait if max_wait else None,
            "max_wait_seconds": max_wait,
            "requested_gpu_count": config.required_gpu_count,
            "eligible_gpu_count": 0,
            "total_gpu_count": 0,
            "reason": "Waiting for GPU scheduler",
            "devices": [],
            "updated_at": start,
        }

    @staticmethod
    def _gpu_wait_reason_signature(reason: Any) -> str:
        normalized = str(reason or "")
        for pattern, replacement in _GPU_WAIT_REASON_NORMALIZERS:
            normalized = pattern.sub(replacement, normalized)
        return normalized

    @staticmethod
    def _gpu_wait_semantic_signature(wait: Dict[str, Any] | None) -> tuple[Any, ...] | None:
        """Return the persisted GPU-wait meaning, excluding elapsed clock fields."""

        if not isinstance(wait, dict):
            return None
        devices = wait.get("devices")
        device_signature = tuple(
            (
                device.get("index"),
                device.get("name"),
                device.get("uuid"),
                device.get("eligible"),
                TaskManager._gpu_wait_reason_signature(device.get("reason")),
            )
            for device in (devices if isinstance(devices, list) else [])
            if isinstance(device, dict)
        )
        return (
            wait.get("state"),
            wait.get("run_index"),
            wait.get("started_at"),
            wait.get("deadline_at"),
            wait.get("max_wait_seconds"),
            wait.get("requested_gpu_count"),
            wait.get("eligible_gpu_count"),
            wait.get("total_gpu_count"),
            TaskManager._gpu_wait_reason_signature(wait.get("reason")),
            device_signature,
        )

    def _persist_gpu_wait_semantics(
        self,
        task_name: str,
        task_dir: str,
        wait: Dict[str, Any],
        signature: tuple[Any, ...],
    ) -> bool:
        """Persist a changed GPU-wait decision once without extending its lease."""

        if not task_name or not task_dir:
            return False
        wait_run_index = wait.get("run_index")
        wait_started_at = wait.get("started_at")

        def _apply(info: Dict[str, Any]) -> None:
            if str(info.get("status", "") or "").lower() != "queued":
                raise TaskStateConflict("task is no longer queued")
            if self._queue_owned_elsewhere(info, task_dir):
                raise TaskClaimConflict("queued task already owned by another runner")
            persisted_wait = info.get("gpu_wait")
            if isinstance(persisted_wait, dict) and (
                persisted_wait.get("run_index") != wait_run_index
                or persisted_wait.get("started_at") != wait_started_at
            ):
                raise TaskStateConflict("GPU wait generation changed")
            info["gpu_wait"] = copy.deepcopy(wait)

        try:
            update_task_metadata(task_dir, _apply)
        except (FileNotFoundError, OSError, TimeoutError, TaskClaimConflict, TaskStateConflict) as exc:
            logger.debug("Could not persist GPU wait details for %s yet: %s", task_name, exc)
            return False

        with self._lock:
            current = self._resolve_identifier_locked(task_name)
            if (
                current
                and self._same_task_dir(current.get("dir"), task_dir)
                and current.get("status") == "queued"
                and self._gpu_wait_semantic_signature(current.get("gpu_wait")) == signature
            ):
                current["_gpu_wait_persisted_signature"] = signature
        return True

    @staticmethod
    def _ensure_gpu_wait_state(
        task: Dict[str, Any],
        run_index: int,
        config: GpuSchedulerConfig,
        *,
        now: float,
    ) -> Dict[str, Any]:
        current = task.get("gpu_wait")
        try:
            current_run_index = int(current.get("run_index", 0) or 0) if isinstance(current, dict) else 0
        except (TypeError, ValueError):
            current_run_index = 0
        if isinstance(current, dict) and current_run_index == int(run_index):
            try:
                started_at = float(current.get("started_at", 0.0) or 0.0)
                deadline_at = float(current.get("deadline_at", 0.0) or 0.0)
            except (TypeError, ValueError):
                started_at = deadline_at = 0.0
            if started_at > 0:
                try:
                    max_wait = max(0.0, float(current.get("max_wait_seconds", config.max_wait_seconds)))
                except (TypeError, ValueError):
                    max_wait = max(0.0, float(config.max_wait_seconds))
                current["max_wait_seconds"] = max_wait
                if max_wait == 0:
                    current["deadline_at"] = None
                    current["remaining_seconds"] = None
                    task["queued_at"] = started_at
                    return current
                if deadline_at <= 0:
                    current["deadline_at"] = started_at + max_wait
                task["queued_at"] = started_at
                return current

        try:
            queued_at = float(task.get("queued_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            queued_at = 0.0
        state = TaskManager._new_gpu_wait_state(run_index, config, started_at=queued_at or now)
        task["gpu_wait"] = state
        task["queued_at"] = state["started_at"]
        return state

    @staticmethod
    def _update_gpu_wait_state(
        task: Dict[str, Any],
        run_index: int,
        config: GpuSchedulerConfig,
        decision: GpuDecision,
        *,
        waited: float,
        now: float,
    ) -> bool:
        state = task.get("gpu_wait")
        if not isinstance(state, dict):
            state = TaskManager._new_gpu_wait_state(run_index, config, started_at=now - waited)
        try:
            deadline_at = float(state.get("deadline_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            deadline_at = now + max(0.0, float(config.max_wait_seconds or 0.0) - waited)
        state.update(
            {
                "state": "waiting",
                "run_index": int(run_index),
                "waited_seconds": max(0.0, float(waited)),
                "remaining_seconds": max(0.0, deadline_at - now) if state.get("max_wait_seconds") else None,
                "requested_gpu_count": config.required_gpu_count,
                "eligible_gpu_count": int(decision.eligible_gpu_count),
                "total_gpu_count": int(decision.total_gpu_count),
                "reason": str(decision.reason or "waiting"),
                "devices": [
                    {
                        "index": device.index,
                        "name": device.name,
                        "uuid": device.uuid,
                        "eligible": device.eligible,
                        "reason": device.reason,
                        "memory_used_pct": device.memory_used_pct,
                        "free_memory_gb": device.free_memory_gb,
                        "compute_util_pct": device.compute_util_pct,
                    }
                    for device in decision.devices
                ],
                "updated_at": now,
            }
        )
        task["gpu_wait"] = state
        return (
            TaskManager._gpu_wait_semantic_signature(state)
            != task.get("_gpu_wait_persisted_signature")
        )

    @staticmethod
    def _format_duration(seconds: float) -> str:
        """Format queue wait durations for compact log messages."""

        total = max(0, int(round(float(seconds or 0))))
        if total >= 3600:
            hours = total / 3600
            if total % 3600 == 0:
                return f"{int(hours)}h"
            return f"{hours:.1f}h"
        if total >= 60:
            minutes = total / 60
            if total % 60 == 0:
                return f"{int(minutes)}m"
            return f"{minutes:.1f}m"
        return f"{total}s"

    @staticmethod
    def _format_elapsed(seconds: float) -> str:
        total = max(0, int(round(float(seconds or 0))))
        hours = total // 3600
        minutes = (total % 3600) // 60
        secs = total % 60
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"

    @staticmethod
    def _gpu_need_label(config: GpuSchedulerConfig) -> str:
        count = config.required_gpu_count
        return f"{count} GPU{'s' if count != 1 else ''}"

    @staticmethod
    def _gpu_pool_label(config: GpuSchedulerConfig) -> str:
        if not config.device_ids:
            return "not set" if config.uses_specified_devices else "any"
        label = ",".join(str(device_id) for device_id in config.device_ids)
        return f"specified {label}" if config.uses_specified_devices else label

    @staticmethod
    def _gpu_assignment_to_dict(assignment: GpuAssignment) -> Dict[str, Any]:
        return {
            "task_name": assignment.task_name,
            "run_index": assignment.run_index,
            "gpu_ids": list(assignment.gpu_ids),
            "cuda_visible_devices": assignment.cuda_visible_devices,
            "env": dict(assignment.env),
            "waited_seconds": assignment.waited_seconds,
        }

    def _observed_gpu_run_may_be_active(self, run: _ObservedGpuRun) -> bool:
        if run.pid and run.created_at:
            identity = {
                "runner_host": self.runner_host, "runner_device": run.runner_device,
                "_attempt_id": run.attempt_id, "run_index": run.run_index,
            }
            if self._verified_run_process_time(identity, run.pid, run.created_at) is not None:
                return True
            if get_process_create_time(run.pid) is not None or not self._pid_may_exist(run.pid):
                return False
        return run.lease_until > time.time()

    def _sync_gpu_reservations_from_running_tasks(self) -> str | None:
        """Publish a complete reservation table, or return why GPU admission must wait."""
        with self._lock:
            known_tasks = {
                str(task.get("name", "") or ""): {
                    "dir": str(task.get("dir", "") or ""),
                    "status": str(task.get("status", "") or "").lower(),
                    "info_signature": task.get("_info_signature"),
                    "load_error": task.get("_load_error"),
                    "foreign_live": self._is_foreign_live_runner(task),
                    "local_live": self._is_current_runner(task) and self._lease_active(task),
                    # A local runner has already published its assignment into
                    # the in-memory task.  Keep a copy so the scheduler does
                    # not reread task_info.json on every 100 ms queue pass.
                    "gpu_assignment": copy.deepcopy(task.get("_gpu_assignment")),
                }
                for task in self.tasks
                if task and str(task.get("name", "") or "")
                and task_storage_scope(task.get("dir", "")) != "remote"
            }

        # GPU admission scans more often than UI discovery and only reserves
        # GPUs on this host. Keep the full UI path index intact.
        local_paths: dict[str, str] = {}
        prior_owners = self.gpu_scheduler.reserved_task_names() | self._observed_gpu_runs.keys()
        prior_paths = self._scanned_paths
        if self._include_other_devices:
            scan_ok, disk_names = self._scan_task_dir_names(local_paths=local_paths)
        else:
            scan_ok, disk_names = self._scan_task_dir_names()
        if not scan_ok:
            return "Cannot verify GPU reservations: task directory scan unavailable"

        reservations: Dict[str, List[int]] = {}
        observed_runs: dict[str, _ObservedGpuRun] = {}
        task_refs: List[tuple[str, str]] = []
        # Shared storage may return an old listing while a direct lookup of a
        # previously reserved task still works. Recheck only those absent names.
        for task_name in prior_owners.difference(disk_names):
            task_refs.append((task_name, prior_paths.get(task_name) or self.task_directory(task_name)))
        for task_name in disk_names:
            task_dir = local_paths.get(task_name) or self.task_directory(task_name)
            known = known_tasks.get(task_name)
            if known is not None and known["status"] == "running" and known["local_live"]:
                local_gpu_ids = self._gpu_ids_from_assignment(known["gpu_assignment"])
                if local_gpu_ids:
                    reservations[task_name] = local_gpu_ids
                    continue
                # The assignment may have been persisted just after this snapshot.
            if known is None or known["status"] == "running" or known["foreign_live"] or task_name in prior_owners:
                task_refs.append((task_name, task_dir))
                continue
            if known["status"] == "queued":
                if not known["local_live"]:
                    task_refs.append((task_name, task_dir))
                continue
            try:
                disk_stat = os.stat(os.path.join(task_dir, TASK_INFO_FILENAME))
            except FileNotFoundError:
                continue
            except OSError:
                return f"Cannot verify GPU reservations: metadata unavailable for {task_name}"
            if self._stat_signature(disk_stat) != known["info_signature"]:
                task_refs.append((task_name, task_dir))
        for task_name, task_dir in task_refs:
            if not task_name or not task_dir:
                continue
            known = known_tasks.get(task_name)
            previous = self._observed_gpu_runs.get(task_name)
            try:
                info = load_task_metadata(task_dir, raise_error=True)
            except FileNotFoundError:
                # Task roots can also contain non-task directories. A known
                # owner with a temporarily missing record still holds its cards.
                if not (known and known["status"] == "running") and task_name not in prior_owners:
                    continue
                if task_name not in disk_names:
                    try:
                        os.lstat(task_dir)
                    except FileNotFoundError:
                        if not (previous and self._observed_gpu_run_may_be_active(previous)) and not (
                            known and (known["local_live"] or known["foreign_live"])
                        ):
                            continue
                    except OSError:
                        pass
                info = {}
            except ValueError:
                # A corrupt historical task already isolated by discovery should
                # not stall unrelated experiments. Never discard an active owner.
                if known and known["status"] in {"failed", "unavailable"} and known["load_error"] and task_name not in prior_owners:
                    continue
                info = {}
            except OSError:
                info = {}
            status = str(info.get("status", "") or "").lower()
            if not info or (status not in _VALID_TASK_STATUSES and task_name in prior_owners):
                return f"Cannot verify GPU reservations: metadata unavailable for {task_name}"
            if status != "running" and not previous:
                continue
            try:
                run_index = active_task_run_index(info)
            except ValueError:
                return f"Cannot verify GPU reservations: invalid run history for {task_name}"
            runner_id = str(info.get("runner_id") or "")
            attempt_id = read_run_attempt_id(info, run_index) or str(info.get("_attempt_id") or "")
            if previous:
                different_attempt = previous.attempt_id and attempt_id != previous.attempt_id
                inconsistent = run_index <= previous.run_index and (
                    run_index < previous.run_index or different_attempt or status in {"pending", "queued"}
                    or (status == "running" and (
                        runner_id != previous.runner_id
                        or (not self._is_current_runner(info) and runner_location(info, self.runner_host) != "local")
                    ))
                )
                if inconsistent and self._observed_gpu_run_may_be_active(previous):
                    return f"Cannot verify GPU reservations: stale run metadata for {task_name}"
            if status != "running":
                continue
            same_run = (
                previous is not None and previous.run_index == run_index
                and previous.attempt_id == attempt_id and previous.runner_id == runner_id
            )
            if self._is_current_runner(info):
                with self._lock:
                    current = self._tasks_by_name.get(task_name)
                    if (
                        current and current.get("_terminal_write_pending")
                        and active_task_run_index(current) == active_task_run_index(info)
                    ):
                        continue
            elif runner_location(info, self.runner_host) != "local" or not self._running_info_has_live_owner(info):
                if same_run and self._observed_gpu_run_may_be_active(previous):
                    return f"Cannot verify GPU reservations: stale owner metadata for {task_name}"
                continue
            gpu_ids = self._gpu_ids_from_assignment(info.get("_gpu_assignment"))
            if same_run and previous.gpu_ids != tuple(gpu_ids):
                # GPU allocation cannot change during an execution. A partial
                # running record must not release some or all of its devices.
                return f"Cannot verify GPU reservations: inconsistent assignment for {task_name}"
            if gpu_ids:
                reservations[task_name] = gpu_ids
                lease_until = self._lease_until_value(info)
                pid, created_at = self._current_process_identity(info)
                if same_run:
                    lease_until = max(lease_until, previous.lease_until)
                    if not created_at and (not pid or pid == previous.pid):
                        pid, created_at = previous.pid, previous.created_at
                observed_runs[task_name] = _ObservedGpuRun(
                    runner_id, run_index, attempt_id, tuple(gpu_ids), lease_until,
                    pid, created_at, str(info.get("runner_device") or ""),
                )

        self.gpu_scheduler.sync_reservations(reservations)
        self._observed_gpu_runs = observed_runs
        return None

    @staticmethod
    def _gpu_queue_run_index(lines: List[str]) -> int | None:
        for line in lines:
            match = _GPU_QUEUE_RUN_RE.search(str(line))
            if match:
                return int(match.group(1))
        return None

    @staticmethod
    def _last_gpu_queue_run_index(queue_log: str) -> int | None:
        try:
            with open(queue_log, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 64 * 1024))
                text = handle.read().decode("utf-8", errors="replace")
        except OSError:
            return None

        matches = _GPU_QUEUE_RUN_RE.findall(text)
        return int(matches[-1]) if matches else None

    @staticmethod
    def _gpu_queue_run_separator(run_index: int) -> str:
        return f"[PYRUNS] -------------------- RUN #{run_index} --------------------\n"

    @staticmethod
    def _gpu_queue_paragraph_prefix(last_byte: bytes) -> str:
        return "\n" if last_byte == b"\n" else "\n\n"

    def _append_gpu_queue_log(self, task: Dict[str, Any], title: str, lines: List[str]) -> None:
        updated_at = get_now_str()
        status_summary = str(lines[0] if lines else title).strip()
        run_index = self._gpu_queue_run_index(lines)
        run_context = [f"Run log: run{run_index}.log"] if run_index is not None else []
        detail_lines = [status_summary, f"Updated at {updated_at}", *run_context, *lines[1:]]
        try:
            queue_log = prepare_task_log_path(str(task.get("dir", "")), QUEUE_LOG_FILENAME)
            prefix = ""
            last_run_index = None
            if os.path.exists(queue_log) and os.path.getsize(queue_log) > 0:
                with open(queue_log, "rb") as existing:
                    existing.seek(-1, os.SEEK_END)
                    last_byte = existing.read(1)
                prefix = self._gpu_queue_paragraph_prefix(last_byte)
                last_run_index = task.get("_gpu_queue_log_last_run_index") or self._last_gpu_queue_run_index(queue_log)
            if run_index is not None and last_run_index is not None and run_index != last_run_index:
                prefix = f"{prefix}{self._gpu_queue_run_separator(run_index)}"
            with open(queue_log, "a", encoding="utf-8", newline="") as handle:
                handle.write(prefix)
                handle.write(format_gpu_queue_block(title, detail_lines))
            if run_index is not None:
                task["_gpu_queue_log_last_run_index"] = run_index
        except Exception as exc:
            logger.error("Failed to write GPU queue log for %s: %s", task.get("name"), exc)

    def _append_gpu_wait_refresh(self, task: Dict[str, Any], lines: List[str]) -> None:
        run_index = self._gpu_queue_run_index(lines)
        status_line = self._gpu_wait_refresh_line(lines)
        if not status_line:
            return

        try:
            queue_log = prepare_task_log_path(str(task.get("dir", "")), QUEUE_LOG_FILENAME)
            prefix = ""
            last_run_index = None
            if os.path.exists(queue_log) and os.path.getsize(queue_log) > 0:
                with open(queue_log, "rb") as existing:
                    existing.seek(-1, os.SEEK_END)
                    last_byte = existing.read(1)
                last_run_index = task.get("_gpu_queue_log_last_run_index") or self._last_gpu_queue_run_index(queue_log)
                if run_index is not None and last_run_index is not None and run_index != last_run_index:
                    prefix = f"{self._gpu_queue_paragraph_prefix(last_byte)}{self._gpu_queue_run_separator(run_index)}"
                elif last_byte == b"\n":
                    prefix = "\n"

            previous_width = int(task.get("_gpu_wait_refresh_width", 0) or 0)
            visible_width = len(status_line)
            task["_gpu_wait_refresh_width"] = max(previous_width, visible_width)
            padding = " " * max(0, previous_width - visible_width)
            with open(queue_log, "a", encoding="utf-8", newline="") as handle:
                handle.write(prefix)
                handle.write(f"\r{status_line}{padding}")
            if run_index is not None:
                task["_gpu_queue_log_last_run_index"] = run_index
        except Exception as exc:
            logger.error("Failed to write GPU wait refresh for %s: %s", task.get("name"), exc)

    @staticmethod
    def _gpu_wait_refresh_line(lines: List[str]) -> str:
        clean_lines = [str(line).strip() for line in lines if str(line).strip()]
        if not clean_lines:
            return ""

        return "[PYRUNS] " + " | ".join(clean_lines)

    def _append_gpu_wait_started(
        self,
        task: Dict[str, Any],
        run_index: int,
        config: GpuSchedulerConfig,
    ) -> None:
        # Show the first sampled decision immediately, then keep periodic updates bounded.
        task["_gpu_last_wait_log_at"] = 0.0
        timeout = self._format_duration(config.max_wait_seconds) if config.max_wait_seconds else "unlimited"
        mode = "multi" if config.required_gpu_count > 1 else "single"
        self._append_gpu_queue_log(
            task,
            "GPU WAIT",
            [
                (
                    f"Run #{run_index} waiting for GPU resources, mode={mode}, "
                    f"need={self._gpu_need_label(config)}, timeout={timeout}"
                ),
                f"GPU selection={config.selection_mode}",
                f"GPU pool={self._gpu_pool_label(config)}",
                format_gpu_rule(config),
            ],
        )

    def _append_gpu_wait_decision(
        self,
        task: Dict[str, Any],
        run_index: int,
        config: GpuSchedulerConfig,
        decision: GpuDecision,
        waited: float,
        now: float,
    ) -> None:
        lines = self._gpu_wait_decision_lines(task, run_index, config, decision, waited, now)
        if lines:
            self._append_gpu_wait_refresh(task, lines)

    @staticmethod
    def _gpu_wait_log_interval(config: GpuSchedulerConfig) -> float:
        return max(1.0, float(config.stable_seconds or 1.0))

    def _gpu_wait_decision_lines(
        self,
        task: Dict[str, Any],
        run_index: int,
        config: GpuSchedulerConfig,
        decision: GpuDecision,
        waited: float,
        now: float,
    ) -> List[str] | None:
        last_log_at = float(task.get("_gpu_last_wait_log_at", 0.0) or 0.0)
        periodic_seconds = self._gpu_wait_log_interval(config)
        if last_log_at > now:
            last_log_at = 0.0
        if last_log_at > 0 and now - last_log_at < periodic_seconds:
            return None

        task["_gpu_last_wait_log_at"] = now
        return [
            f"Run #{run_index} still waiting after {self._format_elapsed(waited)}",
            *self._gpu_wait_status_lines(task, config, decision, waited),
        ]

    def _gpu_wait_status_lines(
        self, task: Dict[str, Any], config: GpuSchedulerConfig, decision: GpuDecision, waited: float,
    ) -> List[str]:
        reason = str(decision.reason or "waiting")
        reason_line = "Stabilizing" if "stabilizing" in reason else "Blocked"
        ready = decision.eligible_gpu_count
        required = config.required_gpu_count
        count_state = "ready" if ready >= required else "blocked"
        waited = max(0.0, waited)
        wait_state = task.get("gpu_wait")
        timeout = max(0.0, float(
            wait_state.get("max_wait_seconds", config.max_wait_seconds)
            if isinstance(wait_state, dict) else config.max_wait_seconds
        ))
        if timeout:
            remaining = max(0.0, timeout - waited)
            time_state = "ready" if remaining > 0 else "blocked: timeout reached"
            timing = (
                f"Wait: {self._format_elapsed(waited)} / {self._format_elapsed(timeout)} "
                f"[{time_state}]; remaining {self._format_elapsed(remaining)}"
            )
        else:
            timing = f"Wait: {self._format_elapsed(waited)} / unlimited [ready]; no timeout"
        lines = [
            f"GPU count: {ready}/{required} ready [{count_state}]; {decision.total_gpu_count} candidates",
            timing,
            "Decision: GPUs ready" if decision.assignment is not None else f"{reason_line}: {reason}",
        ]
        lines.extend(self._gpu_device_status_lines(decision, config))
        return lines

    def _append_gpu_assignment(
        self, task: Dict[str, Any], assignment: GpuAssignment, detail_lines: List[str] | None = None,
    ) -> None:
        gpu_label = assignment.cuda_visible_devices or ",".join(str(gpu_id) for gpu_id in assignment.gpu_ids)
        cuda_visible = assignment.cuda_visible_devices or str(assignment.env.get("CUDA_VISIBLE_DEVICES", "") or gpu_label)
        self._append_gpu_queue_log(
            task,
            "GPU ASSIGNED",
            [
                (
                    f"Run #{assignment.run_index} assigned GPUs {gpu_label} "
                    f"after {self._format_elapsed(assignment.waited_seconds)}"
                ),
                *(detail_lines or []),
                f"PYRUNS_ASSIGNED_GPUS={gpu_label}",
                f"CUDA_VISIBLE_DEVICES={cuda_visible}",
            ],
        )

    @staticmethod
    def _gpu_device_status_lines(decision: GpuDecision, config: GpuSchedulerConfig) -> List[str]:
        if not decision.devices:
            return [
                "GPU metrics: [blocked] no NVIDIA GPU metrics available"
                if not decision.snapshot else "GPU candidates: [blocked] no GPUs in the visible configured pool"
            ]

        def threshold(label: str, current: float | None, minimum: float, unit: str, *, stale: bool) -> str:
            requirement = f"{minimum:g}{unit}"
            if current is None or stale:
                reason = "metrics expired" if stale else "metrics unavailable or invalid"
                return f"{label} unknown / {requirement} [blocked: {reason}]"
            passed = current >= minimum
            return f"{label} {current:g}{unit} {'>=' if passed else '<'} {requirement} [{'ready' if passed else 'blocked'}]"

        lines: List[str] = []
        for device in decision.devices:
            stale = "metrics expired" in device.reason
            compute = device.compute_util_pct
            idle = 100 - compute if compute is not None and 0 <= compute <= 100 else None
            fields = [
                threshold("free memory", device.free_memory_gb, config.min_free_memory_gb, " GiB", stale=stale),
                threshold("idle", idle, 100 - config.compute_used_pct, "%", stale=stale),
            ]
            if compute is not None and idle is not None and not stale:
                fields[-1] += f" (utilization {compute:g}%)"
            metrics_valid = (
                not stale and device.memory_used_pct is not None
                and device.free_memory_gb is not None and device.compute_util_pct is not None
                and 0 <= device.compute_util_pct <= 100
            )
            if not metrics_valid:
                stability = f"stable unknown / {config.stable_seconds:g}s [blocked: valid fresh metrics required]"
            else:
                assert device.free_memory_gb is not None
                assert device.memory_used_pct is not None
                assert device.compute_util_pct is not None
                thresholds_met = (
                    device.free_memory_gb >= config.min_free_memory_gb
                    and device.memory_used_pct <= config.memory_used_pct
                    and device.compute_util_pct <= config.compute_used_pct
                )
                observed = min(device.stable_elapsed_seconds, config.stable_seconds) if thresholds_met else 0.0
                state = (
                    "ready" if thresholds_met and observed >= config.stable_seconds else
                    "blocked: observing" if thresholds_met else "blocked: waiting for thresholds"
                )
                stability = f"stable {observed:g}/{config.stable_seconds:g}s [{state}]"
            fields.append(stability)
            if device.reason:
                fields.append(f"reason: {device.reason}")
            state = "ready" if device.eligible else "blocked"
            lines.append(
                f"GPU {device.index} [{state}]: " + "; ".join(fields)
            )
        return lines

    def _append_error_summary(
        self,
        task_dir: str,
        *,
        title: str,
        detail_lines: List[str],
    ) -> None:
        """Append a structured failure/cancel summary block into error.log."""

        block = (
            f"\n\n{'=' * 70}\n"
            f"[PYRUNS] {title}\n"
            + "\n".join(detail_lines)
            + f"\n{'=' * 70}\n"
        )
        try:
            error_log = prepare_task_log_path(task_dir, ERROR_LOG_FILENAME)
            with open(error_log, "a", encoding="utf-8") as handle:
                handle.write(block)
        except Exception as exc:
            logger.error("Failed to write error.log for %s: %s", task_dir, exc)

    def _clear_pending_stop_request(
        self,
        task_dir: str,
        *,
        run_index: int,
        expected_attempt_id: str | None = None,
    ) -> bool:
        """Roll back a stop marker after identity verification or termination fails."""

        def _apply(info: Dict[str, Any]) -> None:
            if not task_attempt_matches(info, expected_attempt_id):
                return
            if str(info.get("status", "") or "").lower() != "running":
                return
            if not self._is_current_runner(info):
                return
            summary = info.get("_pending_stop_summary")
            if isinstance(summary, dict):
                try:
                    summary_run = int(summary.get("run_index", 0) or 0)
                except (TypeError, ValueError):
                    summary_run = 0
                if summary_run == int(run_index):
                    info.pop("_pending_stop_summary", None)
            info.pop("cancel_requested_at", None)
            info.pop("_cancel_request_reason", None)

        try:
            update_task_metadata(
                task_dir,
                _apply,
                timeout_sec=_STOP_TASK_STATE_TIMEOUT_SEC,
            )
            return True
        except (OSError, TimeoutError, TypeError, ValueError):
            return False

    def _wait_for_task_settle(
        self,
        task_name: str,
        task_dir: str,
        *,
        timeout: float = _ACTIVE_DELETE_SETTLE_TIMEOUT_SEC,
    ) -> Dict[str, Any] | None:
        """Wait until disk is terminal and the local worker released the task."""

        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                info = load_task_metadata(task_dir) or {}
            except (OSError, TypeError, ValueError):
                return None
            status = str(info.get("status", "") or "").lower()
            with self._lock:
                locally_running = task_name in self._running_ids
            if status not in {"queued", "running"} and not locally_running:
                return info
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)

    def _persist_pending_stop_summary(
        self,
        task: Dict[str, Any],
        *,
        event: str,
        reason: str,
        detail_lines: List[str] | None = None,
        lock_timeout_sec: float | None = None,
        expected_statuses: set[str] | None = None,
        require_current_runner: bool = False,
        expected_runner_id: str | None = None,
        expected_run_index: int | None = None,
        expected_attempt_id: str | None = None,
    ) -> None:
        """Store a stop request without publishing a terminal state prematurely."""

        if expected_attempt_id is None:
            expected_attempt_id = task.get("_attempt_id")

        finish_now = get_now_str()
        with self._lock:
            task_dir = task["dir"]
            run_index = int(task.get("run_index", 0) or 0)
            observed_revision = (
                task.get("_registry_revision", 0)
                if self._tasks_by_name.get(task.get("name", "")) is task else None
            )

        def _apply(task_info: Dict[str, Any]) -> None:
            original_status = normalize_task_status(task_info.get("status", ""))
            original_status = str(original_status or "").strip().lower()
            if not task_attempt_matches(task_info, expected_attempt_id):
                raise TaskStateConflict("task attempt changed before stop request")
            if expected_statuses is not None and original_status not in expected_statuses:
                raise TaskStateConflict(f"expected {sorted(expected_statuses)}, found {original_status!r}")
            if require_current_runner and not self._is_current_runner(task_info):
                raise TaskClaimConflict("task already owned by another runner")
            if expected_runner_id is not None and (
                str(task_info.get("runner_id", "") or "") != expected_runner_id
            ):
                raise TaskClaimConflict("task ownership changed before stop request")
            if expected_run_index is not None and (
                active_task_run_index(task_info) != expected_run_index
            ):
                raise TaskStateConflict("task run changed before stop request")
            target_index = max(run_index, run_slot_count(task_info), 1)
            task_info.setdefault("cancel_requested_at", finish_now)
            task_info["_pending_stop_summary"] = {
                "run_index": target_index,
                "event": event,
                "reason": reason,
                "detail_lines": list(detail_lines or []),
            }

        update_kwargs = {}
        if lock_timeout_sec is not None:
            update_kwargs["timeout_sec"] = lock_timeout_sec
        updated = update_task_metadata(task_dir, _apply, **update_kwargs)
        self._publish_stop_metadata(task, updated, observed_revision=observed_revision)

    def _publish_stop_metadata(
        self,
        task: Dict[str, Any],
        updated: Dict[str, Any],
        *,
        observed_revision: int | None,
    ) -> None:
        """Keep stop snapshots from replacing a later run or completion."""
        if "status" not in task:
            return
        with self._lock:
            if observed_revision is None:
                # Cancel/delete use detached action copies of the original run.
                self._apply_info_to_task(task, updated)
                return
            task_name = str(task.get("name", "") or "")
            if (
                self._tasks_by_name.get(task_name) is not task
                or task.get("_registry_revision", 0) != observed_revision
            ):
                return
            task_dir = task["dir"]
        try:
            # Another process can have started a run after the write even when
            # our registry has not reconciled it yet. Read its current state.
            latest = load_task_metadata(task_dir, raise_error=True)
        except (OSError, TypeError, ValueError) as exc:
            logger.debug("Could not reconcile stop metadata for %s: %s", task_name, exc)
            return
        if not latest:
            return
        with self._lock:
            if (
                self._tasks_by_name.get(task_name) is task
                and task.get("_registry_revision", 0) == observed_revision
            ):
                self._apply_info_to_task(task, latest)

    def _apply_terminal_status_to_info(
        self,
        task_info: Dict[str, Any],
        *,
        run_index: int,
        finish_now: str,
        final_status: str,
    ) -> tuple[str, bool]:
        """Prepare a terminal update from the current task metadata."""

        original_status = normalize_task_status(task_info.get("status", ""))
        original_status = str(original_status or "").strip().lower()
        slot_count = (
            self._realized_run_slot_count(task_info)
            if original_status == "queued"
            else run_slot_count(task_info)
        )
        if original_status == "queued":
            self._trim_run_slots(task_info, slot_count)
        target_index = max(run_index, slot_count)
        should_finalize_slot = original_status == "running" and target_index > 0
        if should_finalize_slot:
            slot = ensure_run_slot(task_info, target_index)
            if not task_info["finish_times"][slot]:
                task_info["finish_times"][slot] = finish_now
            task_info["run_statuses"][slot] = final_status
        task_info["status"] = final_status
        task_info["progress"] = 0.0
        self._clear_runner_lease_fields(task_info)
        self._clear_gpu_schedule_info(task_info)
        self._clear_gpu_wait_info(task_info)
        return original_status, should_finalize_slot

    def _mark_failed_on_disk(
        self,
        task: Dict[str, Any],
        *,
        event: str = "failed",
        reason: str | None = None,
        detail_lines: List[str] | None = None,
        lock_timeout_sec: float | None = None,
        expected_statuses: set[str] | None = None,
        require_current_runner: bool = False,
        require_no_live_owner: bool = False,
        expected_runner_id: str | None = None,
        expected_run_index: int | None = None,
        expected_attempt_id: str | None = None,
        final_status: str = "failed",
    ) -> None:
        """Persist a terminal state and finalize the active run slot if needed."""
        if expected_attempt_id is None:
            expected_attempt_id = task.get("_attempt_id")
        finish_now = get_now_str()
        failure_context = {"finalized_run_slot": False, "original_status": ""}
        with self._lock:
            task_dir = task["dir"]
            run_index = int(task.get("run_index", 0) or 0)
            observed_revision = (
                task.get("_registry_revision", 0)
                if self._tasks_by_name.get(task.get("name", "")) is task else None
            )

        def _apply(task_info: Dict[str, Any]) -> None:
            original_status = normalize_task_status(task_info.get("status", ""))
            original_status = str(original_status or "").strip().lower()
            if not task_attempt_matches(task_info, expected_attempt_id):
                raise TaskStateConflict("task attempt changed before terminal update")
            if expected_statuses is not None and original_status not in expected_statuses:
                raise TaskStateConflict(f"expected {sorted(expected_statuses)}, found {original_status!r}")
            if require_current_runner and not self._is_current_runner(task_info):
                raise TaskClaimConflict("task already owned by another runner")
            if require_no_live_owner:
                if original_status == "queued":
                    stopping = bool(task_info.get("cancel_requested_at"))
                    if final_status == "cancelled" and not stopping:
                        raise TaskStateConflict("queued stop request changed before terminal update")
                    has_live_owner = self._queue_owned_elsewhere(task_info, task_dir, for_cancellation=stopping)
                else:
                    has_live_owner = self._running_info_has_live_owner(task_info)
                if has_live_owner:
                    raise TaskClaimConflict("task is owned by a live runner")
            if expected_runner_id is not None and (
                str(task_info.get("runner_id", "") or "") != expected_runner_id
            ):
                raise TaskClaimConflict("task ownership changed before terminal update")
            if expected_run_index is not None and (
                active_task_run_index(task_info) != expected_run_index
            ):
                raise TaskStateConflict("task run changed before terminal update")
            original_status, should_finalize_slot = self._apply_terminal_status_to_info(
                task_info,
                run_index=run_index,
                finish_now=finish_now,
                final_status=(
                    "cancelled" if require_no_live_owner and task_info.get("cancel_requested_at")
                    else final_status
                ),
            )
            failure_context["original_status"] = original_status
            failure_context["finalized_run_slot"] = should_finalize_slot

        update_kwargs = {}
        if lock_timeout_sec is not None:
            update_kwargs["timeout_sec"] = lock_timeout_sec
        updated = update_task_metadata(task_dir, _apply, **update_kwargs)
        if reason or detail_lines:
            if failure_context.get("finalized_run_slot"):
                display_run_index = max(run_index, int(updated.get("run_index", 0) or 0), 1)
                title = f"Run #{display_run_index} {event} at {finish_now}"
            elif failure_context.get("original_status") == "queued":
                title = f"Queued task {event} at {finish_now}"
            else:
                title = f"Task {event} at {finish_now}"
            lines: List[str] = []
            if reason:
                lines.append(f"reason={reason}")
            lines.extend(detail_lines or [])
            self._append_error_summary(
                task_dir,
                title=title,
                detail_lines=lines,
            )
        self._publish_stop_metadata(task, updated, observed_revision=observed_revision)

    @staticmethod
    def _task_snapshot(task: Dict[str, Any]) -> tuple:
        """Compact comparison tuple for change detection."""
        return (
            task.get("name"),
            task.get("status"),
            task.get("progress"),
            tuple(task.get("start_times", [])),
            tuple(task.get("finish_times", [])),
            tuple(task.get("pids", [])),
            tuple(task.get("pid_create_times", [])),
            tuple(task.get("run_statuses", [])),
            tuple(task.get("durations", [])),
            tuple(task.get("exit_codes", [])),
            tuple(task.get("source_states", [])),
            tuple(repr(item) for item in (task.get("run_environments", []) or [])),
            tuple(repr(item) for item in (task.get("records", []) or [])),
            # These mappings are replaced on refresh, never edited in place.
            task.get("metric_warnings"),
            task.get("checkpoints"),
            tuple(repr(item) for item in (task.get("tracks", []) or [])),
            repr(task.get("track_store")),
            task.get("pinned"),
            task.get("task_order"),
            task.get("task_kind"),
            task.get("config_file"),
            task.get("gpu_queue"),
            task.get("command_mode"),
            repr(task.get("cmd")),
            task.get("workdir"),
            task.get("shell_executable"),
            task.get("shell_kind"),
            repr(task.get("launch_command")),
            task.get("launch_workdir"),
            task.get("launch_started_at"),
            task.get("launch_run_index"),
            task.get("notes", ""),
            task.get("_info_signature"),
            task.get("_payload_signature"),
            task.get("_load_error"),
            task.get("runner_id"),
            task.get("runner_host"),
            task.get("runner_device"),
            task.get("lease_until"),
            task.get("cancel_requested_at"),
            task.get("queued_at"),
            repr(task.get("gpu_wait")),
        )

    def _apply_info_to_task(
        self,
        task: Dict[str, Any],
        info: Dict[str, Any],
        *,
        mtime_ns: int | None = None,
        info_signature: tuple[int, ...] | None = None,
        task_identity: str | None = None,
        payload_fields: Dict[str, Any] | None = None,
    ) -> None:
        """Refresh under the registry lock, retaining indexes on payload-only edits."""
        registered = self._tasks_by_name.get(task.get("name", "")) is task
        before = self._task_page_order_signature(task) if registered else None
        try:
            self._apply_info_to_task_fields(
                task, info, mtime_ns=mtime_ns, info_signature=info_signature,
                task_identity=task_identity, payload_fields=payload_fields,
            )
        finally:
            # A failed payload load can still have copied new lifecycle fields.
            if registered and before != self._task_page_order_signature(task):
                self._invalidate_task_page_cache_locked()

    @staticmethod
    def _task_page_order_signature(task: Dict[str, Any]) -> tuple:
        return (
            task.get("name"), task.get("task_identity"), task.get("status", "pending"), bool(task.get("pinned")),
            task.get("task_order"), task_sort_key(task)[1],
        )

    @staticmethod
    def _read_payload_fields(task: Dict[str, Any], info: Dict[str, Any], *, reuse: bool = False) -> Dict[str, Any]:
        kind = normalize_task_kind(info.get("task_kind", info.get("config_mode", task.get("task_kind", TASK_KIND_CONFIG))))
        filename = resolve_task_config_file(info, kind, task["dir"])
        fields: Dict[str, Any] = {"task_kind": kind, "config_file": filename}
        error = ""
        if not reuse or (filename, kind) != (task.get("config_file"), task.get("task_kind")):
            loaded_kind, config, text, error, signature = read_task_payload_snapshot(
                task["dir"], {**info, "config_file": filename}, config_view=True,
            )
            fields.update(task_kind=loaded_kind or kind, config=config, config_text=text, _payload_signature=signature)
        fields["_load_error"] = "; ".join(message for message in (info.get("_load_error"), error) if message)
        return fields

    @classmethod
    def _apply_info_to_task_fields(
        cls,
        task: Dict[str, Any],
        info: Dict[str, Any],
        *,
        mtime_ns: int | None = None,
        info_signature: tuple[int, ...] | None = None,
        task_identity: str | None = None,
        payload_fields: Dict[str, Any] | None = None,
    ) -> None:
        """Copy task_info.json fields used by UI and scheduler."""
        if payload_fields is None:
            payload_fields = cls._read_payload_fields(task, info)
        if "track_store" in info:
            task["track_store"] = copy.deepcopy(info["track_store"])
        else:
            task.pop("track_store", None)
        # Keep the identity captured before reading metadata. A stat here could
        # pair old metadata with a new task that reused the same directory name.
        if task_identity is not None:
            task["task_identity"] = task_identity
        elif "task_identity" not in task:
            task["task_identity"] = cls._task_identity_token(task["dir"])
        task.update(
            {
                "name": task.get("name") or os.path.basename(os.path.normpath(task["dir"])),
                "status": normalize_task_status(
                    info.get("status", "pending" if task.get("status") == "unavailable" else task.get("status", "pending"))
                ),
                "progress": info.get("progress", task.get("progress", 0.0)),
                "env": info.get("env", task.get("env", {})),
                "gpu_queue": cls._stored_gpu_queue_rule(info),
                "pinned": info.get("pinned", task.get("pinned", False)),
                "task_order": info.get("task_order", task.get("task_order")),
                "script": info.get("script", task.get("script")),
                "command_mode": info.get("command_mode", task.get("command_mode")),
                "cmd": info.get("cmd", task.get("cmd")),
                "workdir": info.get("workdir", task.get("workdir")),
                "shell_executable": info.get("shell_executable", task.get("shell_executable")),
                "shell_kind": info.get("shell_kind", task.get("shell_kind")),
                "gpu_wait_rule": cls._active_gpu_wait_rule(info),
                "_gpu_wait_override": copy.deepcopy(info.get("_gpu_wait_override")),
                "launch_command": info.get("launch_command"),
                "launch_workdir": info.get("launch_workdir"),
                "launch_started_at": info.get("launch_started_at"),
                "launch_run_index": info.get("launch_run_index"),
                **payload_fields,
                "_config_file_explicit": bool(str(info.get("config_file", "") or "").strip()),
                "start_times": info.get("start_times", []),
                "finish_times": info.get("finish_times", []),
                "pids": info.get("pids", []),
                "pid_create_times": info.get("pid_create_times", []),
                "run_statuses": info.get("run_statuses", []),
                "run_attempt_ids": info.get("run_attempt_ids", []),
                "_attempt_id": info.get("_attempt_id"),
                "durations": info.get("durations", []),
                "exit_codes": info.get("exit_codes", []),
                "source_states": info.get("source_states", []),
                "run_environments": info.get("run_environments", []),
                "records": info.get("records", []),
                "metric_warnings": info.get("metric_warnings", {}),
                "checkpoints": info.get("checkpoints", {}),
                "tracks": info.get("tracks", []),
                "notes": info.get("notes", ""),
                "notes_revision": info.get("notes_revision", ""),
                "record_notes_start": info.get(RECORD_NOTES_START),
                "run_index": int(info.get("run_index", info.get("_run_index", task.get("run_index", 0))) or 0),
                "runner_id": info.get("runner_id"),
                "runner_host": info.get("runner_host"),
                "runner_device": info.get("runner_device"),
                "lease_until": info.get("lease_until"),
                "lease_heartbeat": info.get("lease_heartbeat"),
                "cancel_requested_at": info.get("cancel_requested_at"),
            }
        )
        cls._copy_gpu_schedule_info(task, info)
        cls._copy_gpu_wait_info(task, info)
        # Only the caller that brackets its read can validate this signature.
        # A stat here could tag old info with a newer writer's file identity,
        # causing every subsequent refresh to skip that writer's changes.
        task["_info_signature"] = info_signature
        if info.get("_terminal_write_pending"):
            task["_terminal_write_pending"] = True
        else:
            task.pop("_terminal_write_pending", None)
        if mtime_ns is not None:
            task["_mtime_ns"] = mtime_ns
            task["_mtime"] = mtime_ns / 1_000_000_000
        cls._refresh_derived_fields(task)
        task["_registry_revision"] = task.get("_registry_revision", 0) + 1

    @staticmethod
    def _refresh_derived_fields(task: Dict[str, Any]) -> None:
        task_name = str(task.get("name", "") or "")
        task_dir = str(task.get("dir", "") or "")
        if task_storage_scope(task_dir) == "remote":
            task_name = task["display_name"] = os.path.basename(task_dir)
        else:
            task.pop("display_name", None)
        preview_text, search_text = build_task_preview_and_search(
            task_kind=str(task.get("task_kind", TASK_KIND_CONFIG) or TASK_KIND_CONFIG),
            config=task.get("config", {}) or {},
            config_text=str(task.get("config_text", "") or ""),
            task_name=task_name,
            notes=str(task.get("notes", "") or ""),
        )
        task["preview_text"] = preview_text
        task["search_text"] = search_text

    def _rebuild_indexes_locked(self) -> None:
        self._invalidate_task_page_cache_locked()
        self._tasks_by_name = {task["name"]: task for task in self.tasks if task and task.get("name")}
        for name in self._search_view_cache.keys() - self._tasks_by_name.keys():
            self._search_view_cache.pop(name)
        self._failed_claim_ids.intersection_update(self._tasks_by_name)

    def _recompute_processing_flag_locked(self) -> None:
        """Sleep the scheduler when nothing is queued or running."""
        self.is_processing = bool(
            self._running_ids
            or any(
                task
                and str(normalize_task_status(task.get("status")) or "").strip().lower() == "queued"
                and task_storage_scope(task.get("dir", "")) != "remote"
                and (runner_location(task, self.runner_host) == "local" or not self._queue_owned_elsewhere(task))
                for task in self.tasks
            )
        )
