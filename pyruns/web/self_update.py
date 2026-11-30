"""Full-process Pyruns upgrade and UI restart helpers."""

from __future__ import annotations

import argparse
import http.client
import json
import logging
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from packaging.version import InvalidVersion, Version

from pyruns.update_coordination import (
    UPDATE_HEARTBEAT_SECONDS,
    CoordinationStore,
    EnvironmentActivityLease,
    UpdateCoordinationError,
    UpdateInProgressError,
    _coordination_write_is_denied,
    process_record,
)
from pyruns.update_release import (
    create_release_directory,
    current_release_root,
    discard_unpublished_release,
    module_command,
    publish_isolated_release,
    selected_release,
)
from pyruns.utils.process_utils import hidden_subprocess_kwargs


logger = logging.getLogger(__name__)
UI_PRODUCTION_RESTART_ENV = "PYRUNS_UI_PRODUCTION_RESTART"
UI_TOKEN_ENV = "PYRUNS_UI_TOKEN"
UI_UPDATE_RESULT_ENV = "PYRUNS_UI_UPDATE_RESULT"
PYPI_PROJECT_JSON_URL = "https://pypi.org/pypi/pyruns/json"
PYPI_CHECK_TIMEOUT_SECONDS = 5.0
PYPI_MAX_RESPONSE_BYTES = 1_048_576
INSTALLED_VERSION_CHECK_SECONDS = 5.0
SCHEDULED_OPERATION_RETRY_SECONDS = 10.0
SHARED_PROBE_WAIT_SECONDS = 1.0
SHARED_UPGRADE_PROBE_TIMEOUT_SECONDS = 5.0
SHARED_RETIREMENT_WAIT_SECONDS = 0.5
SHARED_COORDINATION_PENDING = "Shared Pyruns update coordination has not responded yet."
PIP_UPGRADE_TIMEOUT_SECONDS = 300.0
UPDATE_STATUS_REPORT_SECONDS = 5.0
COORDINATED_UPDATE_WAIT_SECONDS = 420.0
LOCAL_RELEASE_WAIT_SECONDS = 60.0
INSTALLED_VERSION_QUERY_TIMEOUT_SECONDS = 15.0
_WINDOWS_PROCESS_REPLACEMENT = os.name == "nt"


class ActiveTasksError(RuntimeError):
    """Raised when an upgrade is requested while tasks are still active."""

    def __init__(self, active_count: int) -> None:
        self.active_count = max(1, int(active_count))
        super().__init__(
            f"Pyruns can update or restart only while idle; {self.active_count} queued or running "
            f"task{'s' if self.active_count != 1 else ''} remain. "
            "Wait for them to finish, then retry. No update or restart has been scheduled."
        )


class UpdateCheckError(RuntimeError):
    """Raised when Pyruns cannot establish that every managed workspace is idle."""


def _retire_shared_record(retire: Callable[[], None]) -> None:
    """Give a compatibility heartbeat time to retire without delaying restart."""
    def run() -> None:
        try:
            retire()
        except (OSError, UpdateCoordinationError, ValueError) as exc:
            logger.debug("Could not retire the shared UI record: %s", exc)

    worker = threading.Thread(target=run, name="pyruns-update-retirement", daemon=True)
    try:
        worker.start()
        worker.join(timeout=SHARED_RETIREMENT_WAIT_SECONDS)
    except RuntimeError as exc:
        logger.debug("Could not start retirement of the shared UI record: %s", exc)


class LatestVersionCheckError(RuntimeError):
    """Raised when the latest published Pyruns version cannot be verified."""


def _reaches_upgrade_target(installed: str, previous: str, target: str) -> bool:
    try:
        version = Version(installed)
        return (not previous or version > Version(previous)) and (not target or version >= Version(target))
    except InvalidVersion:
        return False


class UiUpdateCoordinator:
    """Coordinate application updates across one shared installation."""

    def __init__(
        self,
        shutdown_callback: Callable[[], None],
        *,
        state_dir: str | None = None,
        shared: bool = False,
        current_version: str = "",
    ) -> None:
        self._shutdown_callback = shutdown_callback
        self._lock = threading.RLock()
        self._instance_lock = threading.Lock()
        self._upgrade_probe_lock = threading.Lock()
        self._shared_probe_at: float | None = None
        self._requested = False
        self._shutdown_triggered = False
        self._task_submissions = 0
        self._submission_revision = 0
        self._runtime: Any = None
        self._current_version = str(current_version or "")
        self._installed_version_value = self._current_version
        self._target_version = ""
        self._request_id = ""
        self._operation = "upgrade"
        self._scheduled_operation: dict[str, str] | None = None
        self._next_scheduled_check = 0.0
        self._instance_id = secrets.token_hex(16)
        self._store = CoordinationStore(state_dir) if shared else None
        self._coordination_error = ""
        self._coordination_degraded = False
        self._background_attach = False
        self._stop = threading.Event()
        self._monitor: threading.Thread | None = None
        self._version_monitor: threading.Thread | None = None
        self._next_version_check = 0.0
        self._next_shared_restart_check = 0.0

    @property
    def supported(self) -> bool:
        return True

    @property
    def coordination_issue(self) -> str:
        if self._store is None:
            return ""
        probe_at = self._shared_probe_at
        if probe_at is not None and time.monotonic() - probe_at >= SHARED_PROBE_WAIT_SECONDS:
            return SHARED_COORDINATION_PENDING
        return self._coordination_error

    @property
    def requested(self) -> bool:
        with self._lock:
            return self._requested

    @property
    def state(self) -> str:
        return self.operation_status()[0]

    def operation_status(self) -> tuple[str, dict[str, str] | None]:
        with self._lock:
            pending = self._scheduled_operation
            if self._requested:
                state = "restarting"
            elif pending is not None and not pending.get("error"):
                state = "waiting"
            else:
                state = "restart_required" if self.restart_required else "idle"
            return state, pending.copy() if pending is not None else None

    def system_status(self) -> tuple[str, bool, str, dict[str, str] | None]:
        """Read the version and operation status from the same local snapshot."""
        if not self._background_attach and not self.coordination_issue:
            self.refresh_installed_version()
        with self._lock:
            state, pending = self.operation_status()
            return self.installed_version, self.restart_required, state, pending

    def operation_response(self) -> dict[str, Any]:
        with self._lock:
            state, scheduled = self.operation_status()
            return {
                "state": state,
                "scheduled_operation": scheduled,
                "operation": self._operation if self._requested else None,
                "target_version": self._target_version,
            }

    def cancel_scheduled_operation(self, operation_id: str) -> bool:
        with self._lock:
            pending = self._scheduled_operation
            if (
                self._requested or pending is None or pending.get("error")
                or pending["id"] != operation_id
            ):
                return False
            self._scheduled_operation = None
            return True

    @property
    def installed_version(self) -> str:
        with self._lock:
            return self._installed_version_value or self._current_version

    @property
    def restart_required(self) -> bool:
        with self._lock:
            return bool(
                self._current_version
                and self._installed_version_value
                and self._installed_version_value != self._current_version
            )

    def refresh_installed_version(self, *, force: bool = False) -> str:
        """Refresh the on-disk distribution version without requesting a restart."""

        now = time.monotonic()
        with self._lock:
            if not force and now < self._next_version_check:
                return self._installed_version_value or self._current_version
            self._next_version_check = now + INSTALLED_VERSION_CHECK_SECONDS
        installed = self._installed_version(self._current_version)
        with self._lock:
            self._installed_version_value = installed
            return installed

    def installed_upgrade_version(self) -> str:
        if not self._current_version:
            return ""
        _, installed, _ = self._probe_upgrade(check_legacy=False)
        if _reaches_upgrade_target(installed, self._current_version, ""):
            return installed
        return ""

    @property
    def instance_id(self) -> str:
        return self._instance_id

    def _strict_active_count(self, *, restart_only: bool) -> int:
        with self._lock:
            if self._task_submissions:
                return self._task_submissions
        try:
            for name in (
                ("strict_restart_active_task_count", "strict_active_task_count")
                if restart_only else ("strict_active_task_count",)
            ):
                if callable(getattr(type(self._runtime), name, None)):
                    return max(0, int(getattr(self._runtime, name)()))
            return max(0, int(self._runtime.active_task_count()))
        except Exception as exc:
            detail = str(exc).strip() or type(exc).__name__
            raise UpdateCheckError(
                "Could not verify that every managed workspace is idle. "
                f"{detail[:1600]} "
                "Retry after task state settles; "
                "if this persists, check the reported workspace and file access."
            ) from exc

    def _serving_counts(self) -> tuple[int, int]:
        if getattr(self._runtime, "detached_task_runs", False):
            return 0, 0
        try:
            active = max(0, int(self._runtime.active_task_count()))
            restart_active = active
            if active and callable(getattr(type(self._runtime), "cached_restart_active_task_count", None)):
                restart_active = max(0, int(self._runtime.cached_restart_active_task_count()))
            return active, restart_active
        except Exception:
            # Another UI should not start replacing this process on a failed check.
            return 1, 1

    def _instance_payload(
        self,
        *,
        phase: str,
        active_count: int,
        restart_active_count: int | None = None,
        request_id: str = "",
    ) -> dict[str, Any]:
        payload = process_record(record_id=self._instance_id, kind="ui")
        payload.update(
            {
                "phase": str(phase),
                "active_count": max(0, int(active_count)),
                "request_id": str(request_id),
                "version": self._current_version,
            }
        )
        if restart_active_count is not None:
            payload["restart_active_count"] = max(0, int(restart_active_count))
        return payload

    def _write_instance(
        self,
        *,
        phase: str,
        active_count: int,
        restart_active_count: int | None = None,
        request_id: str = "",
    ) -> None:
        if self._store is None:
            return
        with self._instance_lock:
            # A monitor may finish I/O after its bounded join has expired.
            # Only the explicit handoff may publish once monitoring has stopped.
            if self._stop.is_set() and phase != "handoff":
                return
            self._store.write_record(
                "instances",
                self._instance_id,
                self._instance_payload(
                    phase=phase,
                    active_count=active_count,
                    restart_active_count=restart_active_count,
                    request_id=request_id,
                ),
            )

    def _join_request(self, request: dict[str, Any]) -> None:
        with self._lock:
            self._requested = True
            self._scheduled_operation = None
            self._request_id = str(request.get("request_id", "") or "")
            self._operation = str(request.get("operation", "upgrade") or "upgrade")
            self._target_version = str(request.get("target_version", "") or "")

    def attach(self, runtime: Any, *, background: bool = False) -> None:
        """Register a production UI and begin watching shared update state."""

        self._runtime = runtime
        if self._store is None or self._monitor is not None:
            return
        self._background_attach = background
        if background:
            # Keep reads of legacy requests off the server startup path.
            self._coordination_error = SHARED_COORDINATION_PENDING
            if self._current_version:
                self._version_monitor = threading.Thread(
                    target=self._version_monitor_loop,
                    name="pyruns-installed-version",
                    daemon=True,
                )
                self._version_monitor.start()
        else:
            self._register_shared_instance(self._store)
        if not self._coordination_degraded:
            self._start_monitor()

    def _observe_request(self) -> dict[str, Any] | None:
        if self._store is None:
            return None
        self._shared_probe_at = time.monotonic()
        try:
            return self._store.read_request()
        finally:
            self._shared_probe_at = None

    def _register_shared_instance(self, store: CoordinationStore) -> None:
        try:
            active_count, restart_active_count = self._serving_counts()
            if self._stop.is_set():
                return
            # Publish our own record before reading an older in-place gate.
            self._write_instance(phase="serving", active_count=active_count, restart_active_count=restart_active_count)
            request = self._observe_request()
            if store.request_is_isolated(request) or not store.request_is_active(request) or (
                request is not None and store.request_is_stale(request)
            ):
                request = None
            if request is not None:
                self._write_instance(
                    phase="draining", active_count=active_count, restart_active_count=restart_active_count,
                    request_id=str(request.get("request_id") or ""),
                )
        except (OSError, UpdateCoordinationError, ValueError) as exc:
            self._coordination_error = str(exc) or "Shared Pyruns update coordination is unavailable."
            if isinstance(exc, OSError) and _coordination_write_is_denied(exc):
                try:
                    request = store.read_request(
                        strict=True,
                        allow_missing=True,
                    )
                except UpdateCoordinationError:
                    request = None
                    self._coordination_error = (
                        "Shared update coordination could not be read safely."
                    )
                if (
                    request is not None
                    and store.request_is_active(request)
                ):
                    self._coordination_degraded = False
                elif self._coordination_error != (
                    "Shared update coordination could not be read safely."
                ):
                    self._coordination_degraded = True
        else:
            with self._lock:
                if self._stop.is_set() or (self._requested and not self._request_id):
                    return
                if request is not None:
                    self._join_request(request)
                self._coordination_error = ""

    def _start_monitor(self) -> None:
        if self._monitor is not None:
            return
        self._monitor = threading.Thread(
            target=self._monitor_loop,
            name="pyruns-update-monitor",
            daemon=True,
        )
        self._monitor.start()

    @contextmanager
    def task_start_guard(self, *, create_only: bool = False) -> Iterator[None]:
        """Prevent local submissions during shutdown and older in-place updates."""
        with self._lock:
            if self._requested:
                raise UpdateInProgressError("Pyruns is updating; new tasks are disabled until every UI restarts.")
            store = self._store if not create_only and not self._coordination_degraded else None
            self._task_submissions += 1
            self._submission_revision += 1
        try:
            if store is not None:
                try:
                    store.check_task_admission(allow_missing=True)
                except (OSError, UpdateCoordinationError, ValueError) as exc:
                    raise UpdateInProgressError(
                        "Could not check for an older Pyruns installation update."
                    ) from exc
            yield
        finally:
            with self._lock:
                self._task_submissions -= 1

    def prepare(self, runtime: Any, *, target_version: str = "", defer_if_busy: bool = False) -> bool:
        """Coordinate an installation upgrade and UI relaunch."""

        target_version = str(target_version or "").strip()
        if target_version:
            try:
                target = Version(target_version)
                current = Version(self._current_version) if self._current_version else None
            except InvalidVersion as exc:
                raise UpdateCheckError("The requested Pyruns target version is invalid.") from exc
            if current is not None and target <= current:
                raise UpdateCheckError("The requested Pyruns target version is not newer.")
        return self._prepare_operation(
            runtime,
            operation="upgrade",
            target_version=target_version,
            defer_if_busy=defer_if_busy,
        )

    def prepare_restart(self, runtime: Any, *, defer_if_busy: bool = False) -> bool:
        """Restart this UI with the version now visible on disk."""

        return self._prepare_operation(
            runtime,
            operation="restart",
            target_version="",
            defer_if_busy=defer_if_busy,
        )

    def _prepare_operation(
        self,
        runtime: Any,
        *,
        operation: str,
        target_version: str,
        defer_if_busy: bool,
    ) -> bool:
        with self._lock:
            if self._stop.is_set():
                raise UpdateCheckError("This Pyruns interface is already shutting down.")
            if operation == "restart" and self._requested and self._operation != "restart":
                raise UpdateCheckError("A Pyruns update is already in progress.")
            self._runtime = runtime
            pending = self._scheduled_operation
            if defer_if_busy and pending is not None and not pending.get("error"):
                if (operation, target_version) != (pending["operation"], pending["target_version"]):
                    raise UpdateCheckError("Cancel the scheduled Pyruns operation before scheduling another.")
                return False
        try:
            return self._admit_operation(operation, target_version)
        except ActiveTasksError as exc:
            if not defer_if_busy:
                raise
            with self._lock:
                if self._requested or self._stop.is_set() or self._scheduled_operation is not pending:
                    raise UpdateCheckError("The Pyruns update state changed. Retry the operation.") from exc
                self._scheduled_operation = {
                    "id": secrets.token_hex(16),
                    "operation": operation,
                    "target_version": target_version,
                }
                self._next_scheduled_check = time.monotonic() + SCHEDULED_OPERATION_RETRY_SECONDS
                self._start_monitor()
                return False

    def _admit_operation(
        self, operation: str, target_version: str, *, scheduled: dict[str, str] | None = None,
    ) -> bool:
        """Probe shared files without holding the lock for local UI state."""
        with self._lock:
            requested = self._requested
            if requested and operation == "restart" and self._operation != "restart":
                raise UpdateCheckError("A Pyruns update is already in progress.")
        if requested:
            return self._strict_active_count(restart_only=True) == 0
        if operation == "upgrade":
            request, installed, legacy_active = self._probe_upgrade()
            if legacy_active and request is not None:
                with self._lock:
                    if not self._can_accept_operation(scheduled):
                        return False
                    self._join_request(request)
                return self._strict_active_count(restart_only=False) == 0
            if _reaches_upgrade_target(installed, self._current_version, target_version):
                operation, target_version = "restart", installed
            elif request is not None and request.get("stage") == "completed":
                result = request.get("result")
                if isinstance(result, dict) and result.get("ok") is True:
                    installed = str(result.get("installed_version") or "")
                    if _reaches_upgrade_target(installed, self._current_version, target_version):
                        operation, target_version = "restart", installed
        return self._prepare_local_operation(operation, target_version, scheduled=scheduled)

    def _probe_upgrade(self, *, check_legacy: bool = True) -> tuple[dict[str, Any] | None, str, bool]:
        """Read installation state without letting a stuck probe monopolize Update."""
        if not self._upgrade_probe_lock.acquire(blocking=False):
            raise UpdateCheckError("The shared installation check is still in progress. Try again shortly.")
        outcome: Future[tuple[dict[str, Any] | None, str, bool]] = Future()

        def probe() -> None:
            try:
                store = self._store if check_legacy else None
                request = self._read_update_request(store) if store is not None else None
                legacy_active = (
                    store is not None and request is not None and store.request_is_active(request)
                    and not store.request_is_isolated(request) and not store.request_is_stale(request)
                )
                installed = "" if legacy_active else self.refresh_installed_version(force=True)
                outcome.set_result((request, installed, legacy_active))
            except BaseException as exc:
                outcome.set_exception(exc)
            finally:
                self._upgrade_probe_lock.release()

        try:
            threading.Thread(target=probe, name="pyruns-upgrade-probe", daemon=True).start()
        except RuntimeError as exc:
            self._upgrade_probe_lock.release()
            raise UpdateCheckError("Could not start the shared installation check.") from exc
        try:
            return outcome.result(timeout=SHARED_UPGRADE_PROBE_TIMEOUT_SECONDS)
        except FutureTimeout as exc:
            raise UpdateCheckError("The shared installation check timed out. Try again when storage responds.") from exc

    @staticmethod
    def _read_update_request(store: CoordinationStore) -> dict[str, Any] | None:
        # Old versions may still be updating the base install in place. Treat
        # their gate as read-only and let the existing updater finish.
        try:
            return store.read_request(allow_missing=True)
        except (OSError, UpdateCoordinationError) as exc:
            raise UpdateCheckError(str(exc)) from exc

    def _retry_scheduled_operation(self, serving_counts: tuple[int, int] | None = None) -> None:
        with self._lock:
            pending = self._scheduled_operation
            now = time.monotonic()
            if (
                self._stop.is_set() or pending is None
                or pending.get("error") or now < self._next_scheduled_check
            ):
                return
            operation = pending["operation"]
            target_version = pending["target_version"]
            self._next_scheduled_check = now + SCHEDULED_OPERATION_RETRY_SECONDS
            if serving_counts is not None and serving_counts[1] > 0:
                return
        try:
            ready = self._admit_operation(operation, target_version, scheduled=pending)
        except ActiveTasksError:
            return
        except (UpdateCheckError, InvalidVersion) as exc:
            with self._lock:
                if self._scheduled_operation is pending:
                    pending["error"] = str(exc)
            return
        if ready:
            self.trigger_shutdown()

    def trigger_shutdown(self) -> None:
        """Ask Uvicorn to finish after the update response has been sent."""

        with self._lock:
            if self._shutdown_triggered or self._stop.is_set():
                return
            self._shutdown_triggered = True
        try:
            self._shutdown_callback()
        except BaseException:
            with self._lock:
                self._shutdown_triggered = False
            raise

    @staticmethod
    def _installed_version(fallback: str) -> str:
        return selected_release(fallback)[0]

    def _drain_once(self) -> None:
        active_count = self._strict_active_count(restart_only=self._operation == "restart")
        self._write_instance(
            phase="draining",
            active_count=active_count,
            request_id=self._request_id,
        )
        if active_count == 0:
            self.trigger_shutdown()

    def _can_accept_operation(self, scheduled: dict[str, str] | None) -> bool:
        if self._stop.is_set():
            raise UpdateCheckError("This Pyruns interface is already shutting down.")
        return not self._requested and (scheduled is None or self._scheduled_operation is scheduled)

    def _prepare_local_operation(
        self,
        operation: str,
        target_version: str,
        *,
        scheduled: dict[str, str] | None = None,
        request_id: str = "",
        automatic: bool = False,
    ) -> bool:
        with self._lock:
            revision = self._submission_revision
        active_count = self._strict_active_count(restart_only=True)
        if active_count:
            raise ActiveTasksError(active_count)
        with self._lock:
            if not self._can_accept_operation(scheduled):
                return False
            pending = self._scheduled_operation
            if automatic and pending is not None and not pending.get("error"):
                return False
            if revision != self._submission_revision or self._task_submissions:
                raise ActiveTasksError(max(1, self._task_submissions))
            self._requested = True
            self._scheduled_operation = None
            self._operation = operation
            self._target_version = target_version
            self._request_id = request_id
            return True

    def _restart_after_shared_completion(self, installed: str) -> bool:
        """Join a successful shared update this UI missed while it was serving."""

        if self._store is None:
            return False
        with self._lock:
            now = time.monotonic()
            scheduled = self._scheduled_operation
            if (
                self._requested or self._stop.is_set() or now < self._next_shared_restart_check
                or (scheduled is not None and not scheduled.get("error"))
            ):
                return False
            self._next_shared_restart_check = now + SCHEDULED_OPERATION_RETRY_SECONDS
        version, release = selected_release(self._current_version)
        published = release is not None and version == installed
        request = None if published else self._observe_request()
        request_id = ""
        if not published:
            if request is None or request.get("stage") != "completed" or not request.get("request_id"):
                return False
            result = request.get("result")
            if not isinstance(result, dict) or result.get("ok") is not True or result.get("installed_version") != installed:
                return False
            request_id = str(request["request_id"])
        try:
            return self._prepare_local_operation("restart", installed, request_id=request_id, automatic=True)
        except (ActiveTasksError, UpdateCheckError):
            return False

    def _monitor_tick(self) -> None:
        if self._store is None:
            self._retry_scheduled_operation()
            return
        with self._lock:
            restart_scheduled = (self._scheduled_operation or {}).get("operation") == "restart"
        if restart_scheduled:
            self._retry_scheduled_operation()
        with self._lock:
            if self._stop.is_set() or (self._requested and not self._request_id):
                return
            observed = (self._requested, self._request_id)
        store = self._store
        current = self._observe_request()
        if current is not None and store.request_is_stale(current):
            current = self._observe_request() if observed[0] and observed[1] == current.get("request_id") else None
            if current is not None and store.request_is_stale(current):
                current = store.expired_request_snapshot(current)
        with self._lock:
            # The snapshot cannot overwrite an operation accepted during I/O.
            if self._stop.is_set() or observed != (self._requested, self._request_id):
                return
            request = current if self._store.request_is_active(current) else None
            if store.request_is_isolated(request):
                request = None
            if request is not None:
                self._join_request(request)
            elif self._requested and not self._shutdown_triggered:
                # Missing/stale NFS reads are not proof that pip stopped.
                if current is not None and current.get("request_id") == self._request_id and current.get("stage") == "completed":
                    self._requested = False
                    self._request_id = ""
                    self._target_version = ""
        if request is not None:
            self._drain_once()
            return

        serving_counts = self._serving_counts()
        self._write_instance(
            phase="serving",
            active_count=serving_counts[0],
            restart_active_count=serving_counts[1],
        )
        if self._current_version:
            installed = self.installed_version if self._background_attach else self.refresh_installed_version()
            if (
                installed != self._current_version and not serving_counts[1]
                and self._restart_after_shared_completion(installed)
            ):
                self.trigger_shutdown()
                return
        self._retry_scheduled_operation(serving_counts)

    def _version_monitor_loop(self) -> None:
        # Loading a complete release does not depend on the legacy request probe.
        while not self._stop.is_set():
            try:
                installed = self.refresh_installed_version()
                if _reaches_upgrade_target(installed, self._current_version, ""):
                    version, release = selected_release(self._current_version)
                    if release is not None and version == installed:
                        if self._restart_after_shared_completion(installed):
                            self.trigger_shutdown()
            except (OSError, RuntimeError, TypeError, ValueError):
                pass
            if self._stop.wait(INSTALLED_VERSION_CHECK_SECONDS):
                return

    def _monitor_loop(self) -> None:
        try:
            if self._background_attach and self._store is not None:
                self._register_shared_instance(self._store)
                if self._coordination_degraded:
                    return
            while not self._stop.wait(UPDATE_HEARTBEAT_SECONDS):
                try:
                    self._monitor_tick()
                except (OSError, RuntimeError, TypeError, ValueError) as exc:
                    self._coordination_error = str(exc) or "Shared update coordination became unavailable."
                else:
                    self._coordination_error = ""
        finally:
            if self._background_attach and not self._request_id:
                self._remove_instance()

    def _retire_instance(self, request_id: str = "") -> None:
        """Keep retirement ordered with heartbeat writes without waiting on shared I/O."""
        if self._store is None:
            return

        def retire() -> None:
            if request_id:
                self._write_instance(phase="handoff", active_count=0, request_id=request_id)
            else:
                self._remove_instance()

        _retire_shared_record(retire)

    def handoff(self) -> dict[str, Any]:
        """Stop monitoring and leave a waiter/updater lease for process replacement."""

        if self._request_id:
            self._stop_monitor()
            self._retire_instance(self._request_id)
        else:
            self.close()
        return {
            "role": "follower" if self._request_id else "owner",
            "operation": self._operation,
            "request_id": self._request_id,
            "instance_id": self._instance_id,
            "state_dir": self._store.state_dir if self._store is not None else "",
            "target_version": self._target_version,
        }

    def _stop_monitor(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        deadline = time.monotonic() + 2.0
        for monitor in (self._monitor, self._version_monitor):
            if monitor is not None and monitor is not threading.current_thread():
                monitor.join(timeout=max(0.0, deadline - time.monotonic()))
        self._monitor = None
        self._version_monitor = None

    def quiesce(self) -> None:
        """Stop background checks before the owning runtime is shut down."""

        self._stop_monitor()

    def close(self) -> None:
        self._stop_monitor()
        if not self._background_attach or self._request_id:
            self._retire_instance()

    def _remove_instance(self) -> None:
        if self._store is not None:
            try:
                with self._instance_lock:
                    self._store.remove_record("instances", self._instance_id)
            except (OSError, UpdateCoordinationError, ValueError):
                pass


def check_latest_version(current_version: str) -> dict[str, Any]:
    """Read PyPI's bounded project metadata and compare PEP 440 versions."""

    request = urllib.request.Request(
        PYPI_PROJECT_JSON_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": f"pyruns/{current_version} update-check",
        },
    )
    try:
        with urllib.request.urlopen(  # nosec B310 - the target is a fixed HTTPS URL
            request,
            timeout=PYPI_CHECK_TIMEOUT_SECONDS,
        ) as response:
            content_length = response.headers.get("Content-Length")
            if content_length is not None and int(content_length) > PYPI_MAX_RESPONSE_BYTES:
                raise LatestVersionCheckError("PyPI returned an unexpectedly large response.")
            raw = response.read(PYPI_MAX_RESPONSE_BYTES + 1)
    except LatestVersionCheckError:
        raise
    except (OSError, TimeoutError, ValueError, urllib.error.URLError, http.client.HTTPException) as exc:
        raise LatestVersionCheckError(
            "Could not check PyPI for a newer Pyruns release. Check the network and try again."
        ) from exc

    if len(raw) > PYPI_MAX_RESPONSE_BYTES:
        raise LatestVersionCheckError("PyPI returned an unexpectedly large response.")
    try:
        payload = json.loads(raw.decode("utf-8"))
        latest_version = str(payload["info"]["version"]).strip()
        current = Version(str(current_version))
        latest = Version(latest_version)
    except (
        KeyError,
        TypeError,
        UnicodeError,
        ValueError,
        InvalidVersion,
        RecursionError,
    ) as exc:
        raise LatestVersionCheckError("PyPI returned invalid Pyruns version metadata.") from exc
    if not latest_version:
        raise LatestVersionCheckError("PyPI returned invalid Pyruns version metadata.")
    return {
        "current_version": str(current_version),
        "latest_version": latest_version,
        "update_available": latest > current,
    }


def read_update_result(*, running_version: str = "") -> dict[str, Any] | None:
    """Read the bounded result passed from the one-shot updater process."""

    raw = str(os.getenv(UI_UPDATE_RESULT_ENV, "") or "")
    if not raw or len(raw) > 8_192:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
        return None
    try:
        exit_code = int(payload.get("exit_code", 1))
    except (TypeError, ValueError, OverflowError):
        return None
    result = {
        "ok": payload["ok"],
        "previous_version": str(payload.get("previous_version", "") or ""),
        "installed_version": str(payload.get("installed_version", "") or ""),
        "exit_code": exit_code,
    }
    if isinstance(payload.get("error"), str) and payload["error"]:
        result["error"] = payload["error"][-1024:]
    if payload.get("operation") == "restart":
        result["operation"] = "restart"
    if result["ok"] and running_version and result["installed_version"] != running_version:
        expected = result["installed_version"]
        result.update(
            ok=False,
            installed_version=running_version,
            exit_code=1,
            error=f"This host started Pyruns {running_version} after the shared update reported {expected}.",
        )
    return result


def _replace_current_process(command: list[str], environment: dict[str, str]) -> None:
    """Run a replacement interpreter without losing its inherited terminal."""

    if _WINDOWS_PROCESS_REPLACEMENT:
        # Windows has no reliable in-place exec here; waiting keeps `pyr ui`
        # attached to the replacement process and preserves its terminal output.
        try:
            exit_code = subprocess.call(
                command,
                env=environment,
                stdin=sys.stdin,
                stdout=sys.stdout,
                stderr=sys.stderr,
                **hidden_subprocess_kwargs(),
            )
        except OSError as exc:
            raise RuntimeError(f"Could not start the replacement Pyruns process: {exc}") from exc
        raise SystemExit(exit_code)
    if threading.active_count() > 1:
        # Linux exec waits for every old thread. A disk worker still alive
        # after shutdown may be inside an uninterruptible NFS call.
        with subprocess.Popen(command, env=environment, start_new_session=True) as child:
            def forward(signum, _frame):
                child.send_signal(signum)

            previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
            try:
                result = child.wait()
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
        raise SystemExit(result if result >= 0 else 128 - result)
    os.execve(sys.executable, command, environment)


def replace_process_with_updater(
    *,
    port: int,
    token: str,
    previous_version: str,
    request_id: str = "",
    instance_id: str = "",
    state_dir: str = "",
    restart_only: bool = False,
    installed_version: str = "",
    target_version: str = "",
) -> None:
    """Replace the current UI process so package files are no longer in use."""

    command = module_command(
        "pyruns.web.self_update",
        "--port",
        str(int(port)),
        "--previous-version",
        str(previous_version),
        release=current_release_root(),
    )
    if request_id:
        command.extend(["--request-id", str(request_id)])
    if instance_id:
        command.extend(["--instance-id", str(instance_id)])
    if state_dir:
        command.extend(["--state-dir", str(state_dir)])
    if restart_only:
        command.append("--restart-only")
    if installed_version:
        command.extend(["--installed-version", str(installed_version)])
    if target_version:
        command.extend(["--target-version", str(target_version)])
    environment = os.environ.copy()
    environment[UI_TOKEN_ENV] = str(token)
    message = (
        "[pyruns] Shared Pyruns files changed; restarting every idle UI."
        if restart_only
        else "[pyruns] Starting the Pyruns upgrade."
    )
    print(message, flush=True)
    _replace_current_process(command, environment)


def replace_process_with_waiter(
    *,
    port: int,
    token: str,
    previous_version: str,
    request_id: str,
    instance_id: str,
    state_dir: str,
    target_version: str = "",
) -> None:
    """Replace a stopped follower UI with a package-independent update waiter."""

    command = module_command(
        "pyruns.web.self_update",
        "--wait",
        "--port",
        str(int(port)),
        "--previous-version",
        str(previous_version),
        "--request-id",
        str(request_id),
        "--instance-id",
        str(instance_id),
        "--state-dir",
        str(state_dir),
        release=current_release_root(),
    )
    if target_version:
        command.extend(["--target-version", target_version])
    environment = os.environ.copy()
    environment[UI_TOKEN_ENV] = str(token)
    print("[pyruns] Waiting for the shared Pyruns installation to finish updating.", flush=True)
    _replace_current_process(command, environment)


def _query_installed_version(fallback: str) -> str:
    command = [
        sys.executable,
        "-c",
        "from importlib.metadata import version; print(version('pyruns'))",
    ]
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=INSTALLED_VERSION_QUERY_TIMEOUT_SECONDS,
            **hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return fallback
    version_text = str(completed.stdout or "").strip()
    return version_text if completed.returncode == 0 and version_text else fallback


def _query_staged_version(root: Path) -> str:
    if not (root / "pyruns" / "web" / "static" / "index.html").is_file():
        raise ValueError("The staged package has no Web UI.")
    completed = subprocess.run(
        [
            sys.executable, "-I", "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from pyruns import __version__; "
            "import pyruns.update_release, pyruns.web.app, pyruns.cli.detached_runner; "
            "print(__version__)",
            str(root),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=INSTALLED_VERSION_QUERY_TIMEOUT_SECONDS,
        **hidden_subprocess_kwargs(),
    )
    if completed.returncode:
        raise ValueError(completed.stderr.strip()[-1024:] or "The staged Pyruns package cannot start.")
    return completed.stdout.strip()


def _install_pyruns(target_version: str, install_root: Path | None) -> tuple[int, str]:
    target = str(Version(target_version)) if target_version else ""
    requirement = f"pyruns>={target}" if target else "pyruns"
    options = ["--no-input", "--disable-pip-version-check"]
    destination = ["--upgrade"] if install_root is None else ["--target", str(install_root), "--ignore-installed"]
    install = ["install", *destination, *options]
    environment = {**os.environ, "PIP_USER": "0"} if install_root is not None else None
    started = time.monotonic()

    def run(arguments: list[str]) -> tuple[int, str]:
        command = [sys.executable, "-m", "pip", *arguments]
        remaining = PIP_UPGRADE_TIMEOUT_SECONDS - (time.monotonic() - started)
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, PIP_UPGRADE_TIMEOUT_SECONDS)
        print(f"[pyruns] Running: {subprocess.list2cmdline(command)}", flush=True)
        # A file keeps error output bounded in memory and avoids waiting for
        # inherited pipe handles in pip's build children after a timeout.
        with tempfile.TemporaryFile() as error_log:
            completed = subprocess.run(
                command,
                check=False,
                timeout=remaining,
                stderr=error_log,
                env=environment,
                **hidden_subprocess_kwargs(),
            )
            error_log.seek(0, os.SEEK_END)
            error_log.seek(max(0, error_log.tell() - 8192))
            stderr = error_log.read().decode("utf-8", errors="replace").strip()
        if stderr:
            print(stderr, file=sys.stderr, flush=True)
        return completed.returncode, stderr if completed.returncode else ""

    code, detail = run([*install, requirement])
    missing = f"ERROR: No matching distribution found for {requirement}"
    if not code or not target or missing not in detail.splitlines():
        return code, detail

    # Limit the public index to the application wheel. The subsequent install
    # resolves its dependencies with the site's original pip configuration.
    print(f"[pyruns] Configured pip sources lack Pyruns {target}. Fetching its wheel from PyPI.", flush=True)
    with tempfile.TemporaryDirectory(prefix="pyruns-update-wheel-", ignore_cleanup_errors=True) as directory:
        code, detail = run([
            "download", *options, "--no-deps", "--only-binary=:all:", "--no-cache-dir",
            "--index-url", "https://pypi.org/simple", "--dest", directory, f"pyruns=={target}",
        ])
        if code:
            return code, f"Could not fetch the Pyruns {target} wheel from PyPI. {detail[-800:]}".rstrip()
        wheels = list(Path(directory).glob("pyruns-*.whl"))
        if len(wheels) != 1:
            return 1, f"pip did not download the expected Pyruns {target} wheel."
        return run([*install, str(wheels[0])])


def run_pip_upgrade(
    previous_version: str,
    *,
    target_version: str = "",
    install_root: Path | None = None,
) -> dict[str, Any]:
    """Run the requested pip operation and return a relaunch-safe result."""

    try:
        exit_code, error = _install_pyruns(target_version, install_root)
    except subprocess.TimeoutExpired:
        exit_code = 124
        error = f"pip did not finish within {PIP_UPGRADE_TIMEOUT_SECONDS:g} seconds."
        print(
            f"[pyruns] pip did not finish within {PIP_UPGRADE_TIMEOUT_SECONDS:g} seconds; "
            "restarting the available version.",
            file=sys.stderr,
            flush=True,
        )
    except OSError as exc:
        exit_code = 1
        error = f"Could not start pip: {exc}"
        print(f"[pyruns] Could not start pip: {exc}", file=sys.stderr, flush=True)

    installed_version = previous_version
    if install_root is None:
        installed_version = _query_installed_version(previous_version)
    elif exit_code == 0:
        try:
            installed_version = _query_staged_version(install_root)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            exit_code = 1
            error = str(exc)
    try:
        previous = Version(str(previous_version))
        installed = Version(str(installed_version))
        target = Version(str(target_version)) if target_version else None
        reached_target = installed > previous and (target is None or installed >= target)
    except InvalidVersion:
        reached_target = False
    ok = exit_code == 0 and reached_target
    if ok:
        print(f"[pyruns] Pyruns upgrade completed: {installed_version}", flush=True)
    elif exit_code == 0:
        expected = (
            f"at least {target_version}"
            if target_version
            else f"newer than {previous_version}"
        )
        print(
            f"[pyruns] pip completed, but installed Pyruns {installed_version}; expected {expected}.",
            file=sys.stderr,
            flush=True,
        )
    else:
        print(
            f"[pyruns] Pyruns upgrade failed with exit code {exit_code}; restarting the available version.",
            file=sys.stderr,
            flush=True,
        )
    result = {
        "ok": ok,
        "previous_version": str(previous_version),
        "installed_version": installed_version,
        "exit_code": exit_code,
    }
    if error:
        result["error"] = error[-1024:]
    return result


def _coordinated_instance_payload(
    *,
    instance_id: str,
    request_id: str,
    phase: str,
    version: str,
) -> dict[str, Any]:
    payload = process_record(record_id=instance_id, kind="ui")
    payload.update(
        {
            "phase": str(phase),
            "active_count": 0,
            "request_id": str(request_id),
            "version": str(version),
        }
    )
    return payload


def _visible_upgrade_result(
    previous_version: str, target_version: str, *, published_only: bool = False,
) -> dict[str, Any] | None:
    """Reuse a release already available in this installation."""
    if not target_version:
        return None
    try:
        installed, release = selected_release("")
    except OSError:
        return None
    if published_only and release is None:
        return None
    if not _reaches_upgrade_target(installed, previous_version, target_version):
        return None
    return {
        "ok": True,
        "previous_version": previous_version,
        "installed_version": installed,
        "exit_code": 0,
    }


def run_isolated_update(previous_version: str, *, target_version: str = "") -> dict[str, Any]:
    """Install into a private directory and publish without any shared request."""
    available = _visible_upgrade_result(previous_version, target_version or previous_version)
    if available is not None:
        return available
    staging = create_release_directory()
    try:
        result = run_pip_upgrade(previous_version, target_version=target_version, install_root=staging)
        if result["ok"]:
            available = _visible_upgrade_result(previous_version, result["installed_version"])
            if available is not None:
                return available
            publish_isolated_release(staging, result["installed_version"])
        return result
    finally:
        discard_unpublished_release(staging)


def wait_for_coordinated_update(
    *,
    state_dir: str,
    request_id: str,
    instance_id: str,
    previous_version: str,
    target_version: str = "",
) -> dict[str, Any]:
    """Keep a follower lease alive until completion and local release visibility."""

    store = CoordinationStore(state_dir)
    deadline = time.monotonic() + COORDINATED_UPDATE_WAIT_SECONDS
    next_report = time.monotonic() + UPDATE_STATUS_REPORT_SECONDS
    next_release_check = 0.0
    release_deadline: float | None = None
    while True:
        now = time.monotonic()
        if target_version and now >= next_release_check:
            next_release_check = now + UPDATE_HEARTBEAT_SECONDS
            # Only a complete, published release can bypass an older in-place update.
            visible = _visible_upgrade_result(previous_version, target_version, published_only=True)
            if visible is not None:
                result = visible
                break
        request = None
        try:
            request = store.read_request(allow_missing=True)
        except (OSError, UpdateCoordinationError, ValueError):
            pass
        if request is not None and request.get("request_id") != request_id:
            request = None
        if request is not None:
            if not target_version:
                target_version = str(request.get("target_version", "") or "")
                if target_version:
                    next_release_check = time.monotonic() + UPDATE_HEARTBEAT_SECONDS
                    visible = _visible_upgrade_result(previous_version, target_version, published_only=True)
                    if visible is not None:
                        result = visible
                        break
            try:
                store.write_record(
                    "instances", instance_id, _coordinated_instance_payload(
                        instance_id=instance_id, request_id=request_id,
                        phase="waiting", version=previous_version,
                    ),
                )
            except (OSError, UpdateCoordinationError, ValueError):
                pass
        if request is not None and store.request_is_isolated(request) and store.request_is_stale(request):
            # Confirm the observation without repairing the writer's record.
            try:
                request = store.read_request(allow_missing=True)
            except (OSError, UpdateCoordinationError, ValueError):
                request = None
            if request is not None and request.get("request_id") != request_id:
                request = None
            if request is not None and store.request_is_isolated(request) and store.request_is_stale(request):
                request = store.expired_request_snapshot(request)
        if request is not None and request.get("stage") == "completed":
            raw_result = request.get("result")
            if isinstance(raw_result, dict) and isinstance(raw_result.get("ok"), bool):
                try:
                    exit_code = int(raw_result.get("exit_code", 1))
                except (TypeError, ValueError, OverflowError):
                    exit_code = 1
                result = {
                    "ok": bool(raw_result["ok"]),
                    "previous_version": str(
                        raw_result.get("previous_version", previous_version) or previous_version
                    ),
                    "installed_version": str(
                        raw_result.get("installed_version", previous_version) or previous_version
                    ),
                    "exit_code": exit_code,
                }
                error = raw_result.get("error") or request.get("error")
                if isinstance(error, str) and error:
                    result["error"] = error[-1024:]
            else:
                result = {
                    "ok": False,
                    "previous_version": str(previous_version),
                    "installed_version": str(previous_version),
                    "exit_code": 1,
                }
            if not result["ok"]:
                break
            # Seeing the completion marker on NFS does not prove this client
            # can see the updated package metadata yet.
            expected = result["installed_version"]
            isolated = store.request_is_isolated(request) or current_release_root() is not None
            installed = selected_release("")[0] if isolated else _query_installed_version("")
            if installed and installed == expected:
                break
            now = time.monotonic()
            if release_deadline is None:
                release_deadline = min(deadline, now + LOCAL_RELEASE_WAIT_SECONDS)
                print(f"[pyruns] Waiting for this host to see Pyruns {expected} on disk.", flush=True)
            if now >= release_deadline:
                result.update(
                    ok=False,
                    installed_version=installed or previous_version,
                    exit_code=124,
                    error=f"This host could not verify Pyruns {expected} on disk after the shared update.",
                )
                break
            time.sleep(min(UPDATE_HEARTBEAT_SECONDS, release_deadline - now))
            continue
        now = time.monotonic()
        if now >= (release_deadline if release_deadline is not None else deadline):
            print(
                f"[pyruns] Shared Pyruns update did not finish within "
                f"{COORDINATED_UPDATE_WAIT_SECONDS:g} seconds; restarting the available version.",
                file=sys.stderr,
                flush=True,
            )
            result = {
                "ok": False,
                "previous_version": str(previous_version),
                "installed_version": _query_installed_version(previous_version),
                "exit_code": 124,
            }
            break
        if now >= next_report:
            print("[pyruns] Still waiting for the shared Pyruns update to finish.", flush=True)
            next_report = now + UPDATE_STATUS_REPORT_SECONDS
        time.sleep(0.2)
    _retire_shared_record(lambda: store.remove_record("instances", instance_id))
    return result


def relaunch_ui(*, port: int, token: str, result: dict[str, Any]) -> None:
    """Replace the updater with a clean interpreter running the installed UI."""

    expected = str(result.get("installed_version") or "")
    visible, release = selected_release(expected or str(result.get("previous_version") or ""))
    if (result.get("operation") == "restart" and not expected) or (
        result.get("ok") and expected and _reaches_upgrade_target(visible, expected, "")
    ):
        result = {**result, "installed_version": visible}
    command = module_command(
        "pyruns.web.app",
        "--port",
        str(int(port)),
        "--no-browser",
        release=release,
    )
    environment = os.environ.copy()
    environment[UI_PRODUCTION_RESTART_ENV] = "1"
    environment[UI_TOKEN_ENV] = str(token)
    environment[UI_UPDATE_RESULT_ENV] = json.dumps(result, ensure_ascii=True)
    _replace_current_process(command, environment)


def _coordination_failure_result(previous_version: str, error: str = "") -> dict[str, Any]:
    result = {
        "ok": False,
        "previous_version": str(previous_version),
        "installed_version": _query_installed_version(previous_version),
        "exit_code": 1,
    }
    if error:
        result["error"] = error[-1024:]
    return result


def restart_ui_after_handoff(
    *,
    port: int,
    token: str,
    previous_version: str,
    request_id: str,
    instance_id: str,
    state_dir: str,
    installed_version: str,
) -> None:
    """Finish a restart in loaded code, then launch the on-disk version."""

    if not request_id:
        print("[pyruns] Restarting this Pyruns interface.", flush=True)
        result = {
            "ok": True,
            "previous_version": previous_version,
            "installed_version": installed_version,
            "exit_code": 0,
            "operation": "restart",
        }
        # An update handoff carries a target that may still be syncing to disk.
        if installed_version:
            deadline = time.monotonic() + LOCAL_RELEASE_WAIT_SECONDS
            reported_wait = False
            while True:
                visible, _ = selected_release(previous_version)
                result["installed_version"] = visible
                if visible == installed_version or _reaches_upgrade_target(visible, "", installed_version):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    result.update(
                        ok=False,
                        exit_code=124,
                        error=f"This host could not verify Pyruns {installed_version} on disk after the shared update.",
                    )
                    break
                if not reported_wait:
                    print(f"[pyruns] Waiting for this host to see Pyruns {installed_version} on disk.", flush=True)
                    reported_wait = True
                time.sleep(min(UPDATE_HEARTBEAT_SECONDS, remaining))
        relaunch_ui(port=port, token=token, result=result)
        return

    print("[pyruns] Waiting for the older shared Pyruns update to finish.", flush=True)
    try:
        result = wait_for_coordinated_update(
            state_dir=state_dir, request_id=request_id, instance_id=instance_id,
            previous_version=previous_version, target_version=installed_version,
        )
    except Exception as exc:
        result = _coordination_failure_result(previous_version, str(exc))
    relaunch_ui(port=port, token=token, result=result)


def _parse_args(args: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m pyruns.web.self_update")
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--previous-version", required=True)
    parser.add_argument("--request-id", default="")
    parser.add_argument("--instance-id", default="")
    parser.add_argument("--state-dir", default="")
    parser.add_argument("--wait", action="store_true")
    parser.add_argument("--restart-only", action="store_true")
    parser.add_argument("--installed-version", default="")
    parser.add_argument("--target-version", default="")
    return parser.parse_args(args)


def main(args: list[str] | None = None) -> int:
    options = _parse_args(list(sys.argv[1:] if args is None else args))
    token = str(os.environ.pop(UI_TOKEN_ENV, "") or "")
    if not token:
        token = secrets.token_urlsafe(32)
    os.environ.pop(UI_PRODUCTION_RESTART_ENV, None)
    os.environ.pop(UI_UPDATE_RESULT_ENV, None)
    try:
        coordinated = bool(
            options.request_id
            and options.instance_id
            and options.state_dir
        )
        if options.wait and not coordinated:
            raise UpdateCoordinationError(
                "A shared update waiter requires request, instance, and state identifiers."
            )
        if options.wait:
            result = wait_for_coordinated_update(
                state_dir=options.state_dir, request_id=options.request_id, instance_id=options.instance_id,
                previous_version=options.previous_version, target_version=options.target_version,
            )
        elif options.restart_only:
            result = {
                "ok": True,
                "previous_version": str(options.previous_version),
                "installed_version": str(
                    options.installed_version or options.previous_version
                ),
                "exit_code": 0,
            }
        else:
            # Register for older versions that still upgrade the base package
            # in place. Modern installations can stage concurrently.
            with EnvironmentActivityLease("isolated-updater", state_dir=options.state_dir or None):
                result = run_isolated_update(
                    options.previous_version,
                    target_version=str(options.target_version or ""),
                )
    except Exception as exc:
        result = _visible_upgrade_result(options.previous_version, options.target_version, published_only=True)
        if result is None:
            print(f"[pyruns] Update coordination failed: {exc}", file=sys.stderr, flush=True)
            result = _coordination_failure_result(options.previous_version, str(exc))
    relaunch_ui(port=options.port, token=token, result=result)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
