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
SHARED_UPGRADE_PROBE_TIMEOUT_SECONDS = 5.0
PIP_UPGRADE_TIMEOUT_SECONDS = 300.0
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


class UpdateInProgressError(RuntimeError):
    """A task submission raced with this UI's restart."""


class LatestVersionCheckError(RuntimeError):
    """Raised when the latest published Pyruns version cannot be verified."""


def _reaches_upgrade_target(installed: str, previous: str, target: str) -> bool:
    try:
        version = Version(installed)
        return (not previous or version > Version(previous)) and (not target or version >= Version(target))
    except InvalidVersion:
        return False


class UiUpdateCoordinator:
    """Manage this UI process and watch for complete published releases."""

    def __init__(
        self,
        shutdown_callback: Callable[[], None],
        *,
        current_version: str = "",
    ) -> None:
        self._shutdown_callback = shutdown_callback
        self._lock = threading.RLock()
        self._upgrade_probe_lock = threading.Lock()
        self._requested = False
        self._shutdown_triggered = False
        self._task_submissions = 0
        self._submission_revision = 0
        self._runtime: Any = None
        self._current_version = str(current_version or "")
        self._installed_version_value = self._current_version
        self._target_version = ""
        self._operation = "upgrade"
        self._scheduled_operation: dict[str, str] | None = None
        self._stop = threading.Event()
        self._retry_monitor: threading.Thread | None = None
        self._version_monitor: threading.Thread | None = None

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

    def refresh_installed_version(self) -> tuple[str, Path | None]:
        installed, release = selected_release(self._current_version)
        with self._lock:
            self._installed_version_value = installed
        return installed, release

    def installed_upgrade_version(self) -> str:
        if not self._current_version:
            return ""
        installed = self._probe_upgrade()
        if _reaches_upgrade_target(installed, self._current_version, ""):
            return installed
        return ""

    def _strict_active_count(self) -> int:
        with self._lock:
            if self._task_submissions:
                return self._task_submissions
        try:
            for name in ("strict_restart_active_task_count", "strict_active_task_count"):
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

    def attach(self, runtime: Any) -> None:
        """Watch installed releases off the server startup and request paths."""
        self._runtime = runtime
        if not self._current_version or self._version_monitor is not None:
            return
        self._version_monitor = threading.Thread(
            target=self._version_monitor_loop, name="pyruns-installed-version", daemon=True,
        )
        self._version_monitor.start()

    def _start_retry_monitor(self) -> None:
        if self._retry_monitor is not None:
            return
        self._retry_monitor = threading.Thread(
            target=self._retry_monitor_loop,
            name="pyruns-scheduled-restart",
            daemon=True,
        )
        self._retry_monitor.start()

    @contextmanager
    def task_start_guard(self) -> Iterator[None]:
        """Keep this UI alive until local submissions have finished handing off."""
        with self._lock:
            if self._requested or self._stop.is_set():
                raise UpdateInProgressError("This Pyruns interface is restarting and new tasks are disabled.")
            self._task_submissions += 1
            self._submission_revision += 1
        try:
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
                self._start_retry_monitor()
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
            return self._strict_active_count() == 0
        if operation == "upgrade":
            installed = self._probe_upgrade()
            if _reaches_upgrade_target(installed, self._current_version, target_version):
                operation, target_version = "restart", installed
        return self._prepare_local_operation(operation, target_version, scheduled=scheduled)

    def _probe_upgrade(self) -> str:
        """Read installation state without letting a stuck probe monopolize Update."""
        if not self._upgrade_probe_lock.acquire(blocking=False):
            raise UpdateCheckError("The shared installation check is still in progress. Try again shortly.")
        outcome: Future[str] = Future()

        def probe() -> None:
            try:
                outcome.set_result(self.refresh_installed_version()[0])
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
        except (OSError, RuntimeError, ValueError) as exc:
            raise UpdateCheckError(f"Could not read the Pyruns installation: {exc}") from exc

    def _retry_scheduled_operation(self) -> None:
        with self._lock:
            pending = self._scheduled_operation
            if self._stop.is_set() or pending is None or pending.get("error"):
                return
            operation = pending["operation"]
            target_version = pending["target_version"]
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
        automatic: bool = False,
    ) -> bool:
        with self._lock:
            revision = self._submission_revision
        active_count = self._strict_active_count()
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
            return True

    def _check_published_release(self) -> None:
        installed, release = self.refresh_installed_version()
        # A manual pip install can still be in progress. Only an atomically
        # published directory is safe to follow automatically.
        if self._stop.is_set() or release is None or not _reaches_upgrade_target(installed, self._current_version, ""):
            return
        try:
            ready = self._prepare_local_operation("restart", installed, automatic=True)
        except (ActiveTasksError, UpdateCheckError):
            return
        if ready:
            self.trigger_shutdown()

    def _version_monitor_loop(self) -> None:
        while not self._stop.is_set() and not self.requested:
            try:
                self._check_published_release()
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                logger.debug("Could not check for a published Pyruns release: %s", exc)
            if self._stop.wait(INSTALLED_VERSION_CHECK_SECONDS):
                return

    def _retry_monitor_loop(self) -> None:
        # Delayed local restarts must still run when the release scan stalls.
        while not self._stop.wait(SCHEDULED_OPERATION_RETRY_SECONDS):
            self._retry_scheduled_operation()
            with self._lock:
                if not self._scheduled_operation or self._scheduled_operation.get("error"):
                    self._retry_monitor = None
                    return

    def handoff(self) -> dict[str, str]:
        self.close()
        return {"operation": self._operation, "target_version": self._target_version}

    def close(self) -> None:
        """Stop background checks without waiting indefinitely for storage."""
        if self._stop.is_set():
            return
        self._stop.set()
        deadline = time.monotonic() + 2.0
        for monitor in (self._retry_monitor, self._version_monitor):
            if monitor is not None and monitor is not threading.current_thread():
                monitor.join(timeout=max(0.0, deadline - time.monotonic()))
        self._retry_monitor = None
        self._version_monitor = None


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
    if target_version:
        command.extend(["--target-version", str(target_version)])
    environment = os.environ.copy()
    environment[UI_TOKEN_ENV] = str(token)
    print("[pyruns] Starting the Pyruns upgrade.", flush=True)
    _replace_current_process(command, environment)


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


def _install_pyruns(target_version: str, install_root: Path) -> tuple[int, str]:
    target = str(Version(target_version)) if target_version else ""
    requirement = f"pyruns>={target}" if target else "pyruns"
    options = ["--no-input", "--disable-pip-version-check"]
    install = ["install", "--target", str(install_root), "--ignore-installed", *options]
    environment = {**os.environ, "PIP_USER": "0"}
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
    install_root: Path,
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
    if exit_code == 0:
        try:
            installed_version = _query_staged_version(install_root)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            exit_code = 1
            error = str(exc)
    ok = exit_code == 0 and _reaches_upgrade_target(installed_version, previous_version, target_version)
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


def restart_ui_after_handoff(
    *,
    port: int,
    token: str,
    previous_version: str,
    installed_version: str,
) -> None:
    """Finish a restart in loaded code, then launch the on-disk version."""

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
            time.sleep(min(1.0, remaining))
    relaunch_ui(port=port, token=token, result=result)


def _parse_args(args: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m pyruns.web.self_update", allow_abbrev=False)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--previous-version", required=True)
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
        result = run_isolated_update(options.previous_version, target_version=options.target_version)
    except Exception as exc:
        result = _visible_upgrade_result(options.previous_version, options.target_version, published_only=True)
        if result is None:
            print(f"[pyruns] Update failed: {exc}", file=sys.stderr, flush=True)
            result = {
                "ok": False,
                "previous_version": options.previous_version,
                "installed_version": options.previous_version,
                "exit_code": 1,
                "error": str(exc)[-1024:],
            }
    relaunch_ui(port=options.port, token=token, result=result)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
