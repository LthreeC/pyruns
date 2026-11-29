"""Shared installation-level coordination for Pyruns updates and task starts."""

from __future__ import annotations

import errno
import json
import os
import secrets
import socket
import tempfile
import threading
import time
from typing import Any

from pyruns.utils.process_utils import get_process_create_time, is_pid_running
from pyruns.utils.runner_device import local_runner_device, record_runner_device


UPDATE_STATE_DIR_ENV = "PYRUNS_UPDATE_STATE_DIR"
UPDATE_REQUEST_FILENAME = "request.json"
UPDATE_INSTANCES_DIRNAME = "instances"
UPDATE_ACTIVITIES_DIRNAME = "activities"
# Versions 0.3.20 and 0.3.21 can leave this stage on disk.
ISOLATED_UPGRADE_STAGE = "staging-release"
UPDATE_ACTIVE_STAGES = frozenset({"draining", "updating", ISOLATED_UPGRADE_STAGE})
UPDATE_HEARTBEAT_SECONDS = 1.0
UPDATE_REQUEST_TIMEOUT_SECONDS = 180.0
UPDATE_MAX_JSON_BYTES = 64 * 1024
UPDATE_HANDOFF_GRACE_SECONDS = 60.0
UPDATE_RECOVERY_OWNER_EXITED = "owner-exited"
UPDATE_RECOVERY_OWNER_EXITED_ERROR = (
    "The update owner exited before coordination completed."
)
_ACTIVITY_CLOSE_JOIN_SECONDS = 0.05

_LOCAL_HOST = socket.gethostname().strip().lower() or "unknown"


class UpdateInProgressError(RuntimeError):
    """Raised when task submission races with an installation update."""


class UpdateCoordinationError(RuntimeError):
    """Raised when the shared update state cannot be read or changed safely."""


def coordination_state_dir(path: str | os.PathLike[str] | None = None) -> str:
    """Return the persistent state directory beside the installed package."""

    selected = path if path is not None else os.getenv(UPDATE_STATE_DIR_ENV)
    if selected:
        return os.path.abspath(os.path.expanduser(os.path.expandvars(os.fspath(selected))))
    from pyruns.update_release import installation_root

    return str(installation_root() / ".pyruns-update")


def _bounded_json(
    path: str,
    *,
    strict: bool = False,
    allow_missing: bool = False,
    missing_ok: bool = True,
) -> dict[str, Any] | None:
    """Read one bounded JSON object, optionally treating missing files as errors.

    ``request.json`` is allowed to be absent when no update is pending.  A
    record discovered by ``os.listdir`` is different: if it disappears before
    it can be read, the directory view may be stale (particularly on NFS), so
    callers can set ``missing_ok=False`` and fail closed.
    """

    try:
        with open(path, "rb") as handle:
            raw = handle.read(UPDATE_MAX_JSON_BYTES + 1)
    except FileNotFoundError as exc:
        if strict:
            parent = os.path.dirname(path) or "."
            try:
                os.stat(parent)
            except FileNotFoundError as parent_exc:
                if not allow_missing:
                    raise UpdateCoordinationError(
                        f"Could not access shared Pyruns update state directory: {parent}"
                    ) from parent_exc
            except OSError as parent_exc:
                raise UpdateCoordinationError(
                    f"Could not access shared Pyruns update state directory: {parent}"
                ) from parent_exc
            if not missing_ok:
                raise UpdateCoordinationError(
                    f"Could not read shared Pyruns update state: {path}"
                ) from exc
        return None
    except OSError as exc:
        if strict:
            raise UpdateCoordinationError(
                f"Could not read shared Pyruns update state: {path}"
            ) from exc
        return None
    if len(raw) > UPDATE_MAX_JSON_BYTES:
        if strict:
            raise UpdateCoordinationError(
                f"Shared Pyruns update state exceeds {UPDATE_MAX_JSON_BYTES} bytes: {path}"
            )
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        if strict:
            raise UpdateCoordinationError(
                f"Shared Pyruns update state is invalid: {path}"
            ) from exc
        return None
    if isinstance(payload, dict):
        return payload
    if strict:
        raise UpdateCoordinationError(
            f"Shared Pyruns update state is not a JSON object: {path}"
        )
    return None


def _coordination_write_is_denied(exc: OSError) -> bool:
    """Return whether storage is explicitly unavailable for writes."""

    return exc.errno in {errno.EACCES, errno.EPERM, errno.EROFS} or getattr(
        exc,
        "winerror",
        None,
    ) in {5, 19}


def _atomic_write_json(path: str, payload: dict[str, Any]) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    encoded = json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    if len(encoded) > UPDATE_MAX_JSON_BYTES:
        raise ValueError(f"Update state exceeds {UPDATE_MAX_JSON_BYTES} bytes")
    fd, temporary = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.",
        suffix=".tmp",
        dir=directory,
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = ""
    finally:
        # Failed writes reach finally before the path is cleared.
        if temporary:  # ty: ignore[redundant-condition]
            try:
                os.remove(temporary)
            except OSError:
                pass


def process_record(*, record_id: str, kind: str) -> dict[str, Any]:
    record = {
        "id": str(record_id),
        "kind": str(kind),
        "host": _LOCAL_HOST,
        "pid": os.getpid(),
        "process_create_time": get_process_create_time(os.getpid()),
        "heartbeat_at": time.time(),
    }
    record_runner_device(record)
    return record


def _record_owner_is_alive(record: dict[str, Any]) -> bool | None:
    if str(record.get("host", "") or "").lower() != _LOCAL_HOST:
        return None
    if (device := record.get("runner_device")) and device != local_runner_device():
        return None
    try:
        pid = int(record.get("pid", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    if pid <= 0 or not is_pid_running(pid):
        return False
    expected = record.get("process_create_time")
    if expected is None:
        return True
    try:
        expected_value = float(expected)
    except (TypeError, ValueError, OverflowError):
        return True
    actual = get_process_create_time(pid)
    return actual is None or abs(actual - expected_value) <= 0.01


class CoordinationStore:
    """Atomic JSON state shared by processes using one Pyruns installation."""

    def __init__(self, state_dir: str | os.PathLike[str] | None = None) -> None:
        self.state_dir = coordination_state_dir(state_dir)
        self.request_path = os.path.join(self.state_dir, UPDATE_REQUEST_FILENAME)
        self.instances_dir = os.path.join(self.state_dir, UPDATE_INSTANCES_DIRNAME)
        self.activities_dir = os.path.join(self.state_dir, UPDATE_ACTIVITIES_DIRNAME)

    def ensure(self) -> None:
        os.makedirs(self.instances_dir, exist_ok=True)
        os.makedirs(self.activities_dir, exist_ok=True)

    def read_request(
        self,
        *,
        strict: bool = True,
        allow_missing: bool = True,
    ) -> dict[str, Any] | None:
        return _bounded_json(
            self.request_path,
            strict=strict,
            allow_missing=allow_missing,
        )

    @staticmethod
    def request_is_active(request: dict[str, Any] | None) -> bool:
        return bool(request and str(request.get("stage", "")) in UPDATE_ACTIVE_STAGES)

    @staticmethod
    def request_is_isolated(request: dict[str, Any] | None) -> bool:
        return bool(request and (
            request.get("isolated") is True or request.get("stage") == ISOLATED_UPGRADE_STAGE
        ))

    def check_task_admission(self, *, allow_missing: bool = False) -> None:
        """Read the atomically published request without acquiring the update lock."""
        request = self.read_request(allow_missing=allow_missing)
        if (
            request is not None
            and self.request_is_active(request)
            and not self.request_is_isolated(request)
            and not self.request_is_stale(request)
        ):
            raise UpdateInProgressError(
                "Pyruns is updating; new tasks are disabled until every UI restarts."
            )

    @staticmethod
    def request_is_stale(request: dict[str, Any]) -> bool:
        if not CoordinationStore.request_is_active(request):
            return False
        owner_alive = _record_owner_is_alive(request)
        if owner_alive is True:
            # Keep the gate while its local owner is alive even if a
            # heartbeat write was delayed by a temporarily unavailable share.
            return False
        try:
            heartbeat = float(request.get("heartbeat_at", 0.0) or 0.0)
        except (TypeError, ValueError, OverflowError):
            return True
        if owner_alive is False:
            return heartbeat <= 0 or time.time() - heartbeat > UPDATE_HANDOFF_GRACE_SECONDS
        return heartbeat <= 0 or time.time() - heartbeat > UPDATE_REQUEST_TIMEOUT_SECONDS

    @staticmethod
    def expired_request_snapshot(request: dict[str, Any]) -> dict[str, Any]:
        """Report expiry without committing a change to the shared request."""
        result = {
            "ok": False,
            "previous_version": str(request.get("previous_version", "") or ""),
            "installed_version": str(request.get("previous_version", "") or ""),
            "exit_code": 1,
        }
        recovered = dict(request)
        recovered.update(
            {
                "stage": "completed",
                "heartbeat_at": time.time(),
                "completed_at": time.time(),
                "result": result,
                "error": UPDATE_RECOVERY_OWNER_EXITED_ERROR,
                "recovery_reason": UPDATE_RECOVERY_OWNER_EXITED,
            }
        )
        return recovered

    def record_path(self, group: str, record_id: str) -> str:
        if not record_id or any(char not in "0123456789abcdef" for char in record_id.lower()):
            raise ValueError("Invalid update coordination record id")
        directory = self.instances_dir if group == "instances" else self.activities_dir
        return os.path.join(directory, f"{record_id}.json")

    def write_record(self, group: str, record_id: str, payload: dict[str, Any]) -> None:
        self.ensure()
        _atomic_write_json(self.record_path(group, record_id), payload)

    def remove_record(self, group: str, record_id: str) -> None:
        try:
            os.remove(self.record_path(group, record_id))
        except FileNotFoundError:
            pass


class EnvironmentActivityLease:
    """Keep an updater away while a CLI submission or runner is active."""

    def __init__(
        self,
        kind: str,
        *,
        state_dir: str | os.PathLike[str] | None = None,
    ) -> None:
        self.store = CoordinationStore(state_dir)
        self.activity_id = secrets.token_hex(16)
        self.kind = str(kind)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._disabled = False

    def _payload(self) -> dict[str, Any]:
        return process_record(record_id=self.activity_id, kind=self.kind)

    def _remove_record_best_effort(self) -> None:
        try:
            self.store.remove_record("activities", self.activity_id)
        except OSError:
            pass

    def start(self) -> "EnvironmentActivityLease":
        if self._started:
            return self
        if self._disabled:
            return self
        try:
            try:
                self.store.write_record("activities", self.activity_id, self._payload())
            except OSError as exc:
                if not _coordination_write_is_denied(exc):
                    raise
                self.store.check_task_admission(allow_missing=True)
                self._disabled = True
                return self
            # The legacy updater publishes its gate before checking activities.
            # Register first so a concurrent updater or this submission sees
            # the other side before either proceeds.
            self.store.check_task_admission()
            self._thread = threading.Thread(
                target=self._heartbeat_loop,
                name="pyruns-activity-heartbeat",
                daemon=True,
            )
            self._thread.start()
        except BaseException:
            self._remove_record_best_effort()
            raise
        self._started = True
        return self

    def _heartbeat_loop(self) -> None:
        try:
            while not self._stop.wait(UPDATE_HEARTBEAT_SECONDS):
                try:
                    self.store.write_record("activities", self.activity_id, self._payload())
                except OSError:
                    pass
        finally:
            # Cleanup belongs to the heartbeat thread so a slow NFS/SMB write
            # cannot make the caller wait in ``close``.  If the process exits
            # while the filesystem is unavailable, the local PID check above
            # lets the next updater discard this record safely.
            self._remove_record_best_effort()

    def close(self) -> None:
        if self._disabled:
            return
        if not self._started:
            return
        self._stop.set()
        thread = self._thread
        self._started = False
        if thread is None:
            self._remove_record_best_effort()
        elif thread is not threading.current_thread():
            try:
                # A normal local heartbeat exits immediately.  Do not wait on
                # a network filesystem operation beyond this small bound.
                thread.join(timeout=_ACTIVITY_CLOSE_JOIN_SECONDS)
            except RuntimeError:
                # A thread that never started has no cleanup callback to run.
                self._remove_record_best_effort()

    def __enter__(self) -> "EnvironmentActivityLease":
        return self.start()

    def __exit__(self, *_args: Any) -> None:
        self.close()
