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
from contextlib import contextmanager
from typing import Any, Iterator

from pyruns.utils.process_utils import get_process_create_time, is_pid_running
from pyruns.utils.runner_device import local_runner_device, record_runner_device


UPDATE_STATE_DIR_ENV = "PYRUNS_UPDATE_STATE_DIR"
UPDATE_REQUEST_FILENAME = "request.json"
UPDATE_LOCK_FILENAME = "coordination.lock"
UPDATE_LOCK_GUARD_FILENAME = f"{UPDATE_LOCK_FILENAME}.guard"
UPDATE_INSTANCES_DIRNAME = "instances"
UPDATE_ACTIVITIES_DIRNAME = "activities"
# Versions 0.3.20 and 0.3.21 can leave this stage on disk.
ISOLATED_UPGRADE_STAGE = "staging-release"
UPDATE_ACTIVE_STAGES = frozenset({"draining", "updating", ISOLATED_UPGRADE_STAGE})
UPDATE_HEARTBEAT_SECONDS = 1.0
UPDATE_LEASE_TIMEOUT_SECONDS = 60.0
UPDATE_REQUEST_TIMEOUT_SECONDS = 180.0
UPDATE_LOCK_TIMEOUT_SECONDS = 20.0
UPDATE_LOCK_STALE_SECONDS = 30.0
UPDATE_LOCK_HEARTBEAT_SECONDS = 5.0
UPDATE_LOCK_POLL_SECONDS = 0.05
UPDATE_LOCK_PROTOCOL = 2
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


def _record_is_live(record: dict[str, Any], *, timeout: float) -> bool:
    owner_alive = _record_owner_is_alive(record)
    if owner_alive is True:
        # A local process identity is stronger than a heartbeat timestamp. A
        # transient NFS/SMB write failure must not let an active task vanish
        # from the update gate while its process is still running.
        return True
    try:
        heartbeat = float(record.get("heartbeat_at", 0.0) or 0.0)
    except (TypeError, ValueError, OverflowError):
        return False
    if owner_alive is False:
        return (
            str(record.get("phase", "") or "") == "handoff"
            and heartbeat > 0
            and time.time() - heartbeat <= UPDATE_HANDOFF_GRACE_SECONDS
        )
    return heartbeat > 0 and time.time() - heartbeat <= max(1.0, timeout)


class CoordinationStore:
    """Atomic JSON state shared by processes using one Pyruns installation."""

    def __init__(self, state_dir: str | os.PathLike[str] | None = None) -> None:
        self.state_dir = coordination_state_dir(state_dir)
        self.request_path = os.path.join(self.state_dir, UPDATE_REQUEST_FILENAME)
        self.lock_path = os.path.join(self.state_dir, UPDATE_LOCK_FILENAME)
        self.lock_guard_path = os.path.join(
            self.state_dir,
            UPDATE_LOCK_GUARD_FILENAME,
        )
        self.instances_dir = os.path.join(self.state_dir, UPDATE_INSTANCES_DIRNAME)
        self.activities_dir = os.path.join(self.state_dir, UPDATE_ACTIVITIES_DIRNAME)

    def ensure(self) -> None:
        os.makedirs(self.instances_dir, exist_ok=True)
        os.makedirs(self.activities_dir, exist_ok=True)

    @staticmethod
    def _lock_snapshot(path: str) -> tuple[tuple[int, int, int, int], bytes] | None:
        try:
            with open(path, "rb") as handle:
                stat = os.fstat(handle.fileno())
                content = handle.read(4096)
        except OSError:
            return None
        return (
            (int(stat.st_dev), int(stat.st_ino), int(stat.st_mtime_ns), int(stat.st_size)),
            content,
        )

    @staticmethod
    def _try_native_lock(fd: int) -> bool | None:
        """Try to hold an OS lock; return ``None`` when unsupported."""

        if os.name == "nt":
            try:
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError as exc:
                if getattr(exc, "winerror", None) in {33, 36, 158}:
                    return False
                if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    return False
                if exc.errno in {
                    errno.EINVAL,
                    errno.ENOLCK,
                    errno.ENOSYS,
                    errno.ENOTSUP,
                    errno.EOPNOTSUPP,
                }:
                    return None
                raise
            except ImportError:
                return None

        try:
            import fcntl
        except ImportError:
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                return False
            if exc.errno in {
                errno.EINVAL,
                errno.ENOLCK,
                errno.ENOSYS,
                errno.ENOTSUP,
                errno.EOPNOTSUPP,
            }:
                return None
            raise

    @staticmethod
    def _release_native_lock(fd: int, acquired: bool | None) -> None:
        if acquired is not True:
            return
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except (ImportError, OSError):
            pass

    @classmethod
    def _close_native_lock(cls, fd: int, acquired: bool | None) -> None:
        cls._release_native_lock(fd, acquired)
        try:
            os.close(fd)
        except OSError:
            pass

    @staticmethod
    def _set_non_inheritable(fd: int) -> None:
        try:
            os.set_inheritable(fd, False)
        except (AttributeError, OSError, ValueError):
            pass

    @staticmethod
    def _write_lock_owner_fd(fd: int, encoded: bytes) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        offset = 0
        while offset < len(encoded):
            written = os.write(fd, encoded[offset:])
            if written <= 0:
                raise OSError("Could not write update lock owner")
            offset += written
        os.fsync(fd)

    def _remove_owned_marker(self, owner_id: str) -> None:
        snapshot = self._lock_snapshot(self.lock_path)
        if snapshot is None:
            return
        owner = self._lock_owner(snapshot)
        if str(owner.get("id", "") or "") != str(owner_id):
            return
        self._quarantine_lock(self.lock_path, snapshot)

    @staticmethod
    def _quarantine_lock(
        path: str,
        expected: tuple[tuple[int, int, int, int], bytes],
    ) -> bool:
        if CoordinationStore._lock_snapshot(path) != expected:
            return False
        quarantine = f"{path}.stale-{os.getpid()}-{secrets.token_hex(8)}"
        try:
            os.replace(path, quarantine)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if CoordinationStore._lock_snapshot(quarantine) != expected:
            try:
                if not os.path.exists(path):
                    os.replace(quarantine, path)
            except OSError:
                pass
            return False
        try:
            os.remove(quarantine)
        except OSError:
            return False
        return True

    def _lock_heartbeat_path(self, owner_id: str) -> str | None:
        owner_id = str(owner_id or "").strip().lower()
        if not owner_id or any(char not in "0123456789abcdef" for char in owner_id):
            return None
        return os.path.join(self.state_dir, f"{UPDATE_LOCK_FILENAME}.{owner_id}.heartbeat")

    def _read_lock_heartbeat(self, owner: dict[str, Any]) -> float | None:
        owner_id = str(owner.get("id", "") or "")
        path = self._lock_heartbeat_path(owner_id)
        if path is None:
            return None
        payload = _bounded_json(path, strict=True)
        if not isinstance(payload, dict) or str(payload.get("id", "") or "") != owner_id:
            return None
        try:
            heartbeat = float(payload.get("heartbeat_at", 0.0) or 0.0)
        except (TypeError, ValueError, OverflowError):
            return None
        return heartbeat if heartbeat > 0 else None

    def _write_lock_heartbeat(self, owner_id: str) -> None:
        path = self._lock_heartbeat_path(owner_id)
        if path is None:
            return
        _atomic_write_json(
            path,
            {
                "id": str(owner_id),
                "heartbeat_at": time.time(),
            },
        )

    def _remove_lock_heartbeat(self, owner_id: str) -> None:
        path = self._lock_heartbeat_path(owner_id)
        if path is None:
            return
        try:
            os.remove(path)
        except OSError:
            pass

    @staticmethod
    def _lock_owner(snapshot: tuple[tuple[int, int, int, int], bytes]) -> dict[str, Any]:
        try:
            owner = json.loads(snapshot[1].decode("ascii"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return {}
        return owner if isinstance(owner, dict) else {}

    def _lock_is_stale(self, snapshot: tuple[tuple[int, int, int, int], bytes]) -> bool:
        """Return whether a marker is stale for diagnostic/legacy callers."""

        owner = self._lock_owner(snapshot)
        if owner:
            owner_alive = _record_owner_is_alive(owner)
            if owner_alive is not None:
                return not owner_alive
            heartbeat = self._read_lock_heartbeat(owner)
            if heartbeat is not None:
                return time.time() - heartbeat >= UPDATE_LOCK_STALE_SECONDS
        age = max(0.0, time.time() - snapshot[0][2] / 1_000_000_000)
        return age >= UPDATE_LOCK_STALE_SECONDS

    def _lock_reclaimable_without_native(
        self,
        snapshot: tuple[tuple[int, int, int, int], bytes],
    ) -> bool:
        owner = self._lock_owner(snapshot)
        if owner:
            owner_alive = _record_owner_is_alive(owner)
            if owner_alive is not None:
                return not owner_alive
            # Without a native lock there is no atomic way to distinguish a
            # remote crash from a delayed heartbeat. Preserve mutual exclusion.
            return False
        age = max(0.0, time.time() - snapshot[0][2] / 1_000_000_000)
        return age >= UPDATE_LOCK_STALE_SECONDS

    def _lock_reclaimable(
        self,
        snapshot: tuple[tuple[int, int, int, int], bytes],
        *,
        native_guard: bool,
    ) -> bool:
        owner = self._lock_owner(snapshot)
        if native_guard and owner.get("lock_protocol") == UPDATE_LOCK_PROTOCOL:
            # Every protocol-2 holder keeps the stable guard locked for its
            # whole critical section, so an existing marker is now orphaned.
            return True
        return self._lock_reclaimable_without_native(snapshot)

    def _acquire_native_guard(self, deadline: float) -> tuple[int | None, bool]:
        flags = os.O_CREAT | os.O_RDWR
        flags |= int(getattr(os, "O_BINARY", 0))
        flags |= int(getattr(os, "O_CLOEXEC", 0))
        fd = os.open(self.lock_guard_path, flags, 0o600)
        self._set_non_inheritable(fd)
        try:
            while True:
                acquired = self._try_native_lock(fd)
                if acquired is True:
                    # Windows byte locks cover an empty file too. Initialize
                    # only while owning the guard, so concurrent first users
                    # cannot write through another holder's byte lock.
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"\0")
                        os.fsync(fd)
                    return fd, True
                if acquired is None:
                    os.close(fd)
                    return None, False
                if time.monotonic() >= deadline:
                    raise UpdateCoordinationError(
                        "Timed out waiting for the shared Pyruns update lock."
                    )
                time.sleep(UPDATE_LOCK_POLL_SECONDS)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def _create_lock_marker(self, encoded: bytes) -> None:
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
        flags |= int(getattr(os, "O_BINARY", 0))
        flags |= int(getattr(os, "O_CLOEXEC", 0))
        fd = os.open(self.lock_path, flags, 0o600)
        self._set_non_inheritable(fd)
        try:
            self._write_lock_owner_fd(fd, encoded)
        except BaseException:
            try:
                fd_stat = os.fstat(fd)
                path_stat = os.stat(self.lock_path)
                owns_path = (
                    int(fd_stat.st_dev) == int(path_stat.st_dev)
                    and int(fd_stat.st_ino) == int(path_stat.st_ino)
                )
            except OSError:
                owns_path = False
            try:
                os.close(fd)
            except OSError:
                pass
            if owns_path:
                try:
                    os.remove(self.lock_path)
                except OSError:
                    pass
            raise
        else:
            os.close(fd)

    @contextmanager
    def locked(self, *, timeout: float = UPDATE_LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
        """Acquire the short-lived cross-process state mutex."""

        self.ensure()
        deadline = time.monotonic() + max(0.0, float(timeout))
        owner = process_record(record_id=secrets.token_hex(16), kind="lock")
        owner["acquired_at"] = time.time()
        owner_id = str(owner["id"])
        guard_fd, native_guard = self._acquire_native_guard(deadline)
        if native_guard:
            owner["lock_protocol"] = UPDATE_LOCK_PROTOCOL
        encoded = json.dumps(owner, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        marker_acquired = False
        heartbeat_stop = threading.Event()
        heartbeat_interval = max(0.1, float(UPDATE_LOCK_HEARTBEAT_SECONDS))

        def heartbeat() -> None:
            while not heartbeat_stop.wait(heartbeat_interval):
                try:
                    self._write_lock_heartbeat(owner_id)
                except (OSError, ValueError):
                    pass

        heartbeat_thread = threading.Thread(
            target=heartbeat,
            name="pyruns-coordination-lock-heartbeat",
            daemon=True,
        )
        try:
            while True:
                try:
                    self._create_lock_marker(encoded)
                except FileExistsError as exc:
                    snapshot = self._lock_snapshot(self.lock_path)
                    if (
                        snapshot is not None
                        and self._lock_reclaimable(
                            snapshot,
                            native_guard=native_guard,
                        )
                        and self._quarantine_lock(self.lock_path, snapshot)
                    ):
                        previous_owner_id = str(
                            self._lock_owner(snapshot).get("id", "") or ""
                        )
                        if previous_owner_id:
                            self._remove_lock_heartbeat(previous_owner_id)
                        continue
                    if time.monotonic() >= deadline:
                        raise UpdateCoordinationError(
                            "Timed out waiting for the shared Pyruns update lock."
                        ) from exc
                    time.sleep(UPDATE_LOCK_POLL_SECONDS)
                    continue
                marker_acquired = True
                break
            heartbeat_thread.start()
            yield
        finally:
            heartbeat_stop.set()
            if heartbeat_thread.ident is not None:
                heartbeat_thread.join(timeout=min(1.0, heartbeat_interval))
            if marker_acquired:
                self._remove_owned_marker(owner_id)
            self._remove_lock_heartbeat(owner_id)
            if guard_fd is not None:
                self._close_native_lock(guard_fd, native_guard)

    def read_request_locked(
        self,
        *,
        strict: bool = True,
        allow_missing: bool = False,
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
        request = self.read_request_locked(allow_missing=allow_missing)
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

    def recover_stale_request_locked(
        self,
        request: dict[str, Any],
    ) -> dict[str, Any]:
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
        _atomic_write_json(self.request_path, recovered)
        return recovered

    def current_request_locked(self, *, recover: bool = True) -> dict[str, Any] | None:
        request = self.read_request_locked()
        if request is not None and self.request_is_stale(request):
            return self.recover_stale_request_locked(request) if recover else None
        return request

    def active_request_locked(self, *, recover: bool = True) -> dict[str, Any] | None:
        request = self.current_request_locked(recover=recover)
        return request if self.request_is_active(request) else None

    def read_request(self) -> dict[str, Any] | None:
        """Read an atomic snapshot. Only repairing an expired operation needs a writer."""
        request = self.read_request_locked(allow_missing=True)
        if request is None or not self.request_is_stale(request):
            return request
        with self.locked():
            # A live owner may have renewed or replaced it since our read.
            return self.current_request_locked()

    def write_request_locked(self, request: dict[str, Any]) -> None:
        _atomic_write_json(self.request_path, request)

    def update_request_locked(self, request_id: str, **changes: Any) -> dict[str, Any] | None:
        request = self.read_request_locked()
        if request is None or str(request.get("request_id", "")) != str(request_id):
            return None
        updated = dict(request)
        updated.update(changes)
        _atomic_write_json(self.request_path, updated)
        return updated

    def resume_recovered_request_locked(
        self,
        request_id: str,
        owner_instance_id: str,
        **changes: Any,
    ) -> dict[str, Any] | None:
        """Resume only an auto-recovered request for its original updater."""

        request = self.read_request_locked()
        result = request.get("result") if request is not None else None
        recovery_reason = (
            str(request.get("recovery_reason", "") or "") if request else ""
        )
        recovered_for_owner_exit = bool(
            request
            and (
                (
                    recovery_reason == UPDATE_RECOVERY_OWNER_EXITED
                    and isinstance(result, dict)
                    and result.get("ok") is False
                )
                or (
                    not recovery_reason
                    and str(request.get("error", "") or "")
                    == UPDATE_RECOVERY_OWNER_EXITED_ERROR
                    and isinstance(result, dict)
                    and result.get("ok") is False
                )
            )
        )
        if (
            request is None
            or str(request.get("request_id", "") or "") != str(request_id)
            or str(request.get("owner_instance_id", "") or "")
            != str(owner_instance_id)
            or str(request.get("stage", "") or "") != "completed"
            or not recovered_for_owner_exit
        ):
            return None
        resumed = dict(request)
        for key in ("completed_at", "result", "error", "recovery_reason"):
            resumed.pop(key, None)
        resumed.update(changes)
        _atomic_write_json(self.request_path, resumed)
        return resumed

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

    def live_records_locked(self, group: str) -> list[dict[str, Any]]:
        directory = self.instances_dir if group == "instances" else self.activities_dir
        try:
            names = os.listdir(directory)
        except OSError as exc:
            raise UpdateCoordinationError(
                f"Could not list shared Pyruns {group} records."
            ) from exc
        live: list[dict[str, Any]] = []
        for name in names:
            if not name.endswith(".json"):
                continue
            path = os.path.join(directory, name)
            record = _bounded_json(path, strict=True, missing_ok=False)
            if record is not None and _record_is_live(
                record,
                timeout=UPDATE_LEASE_TIMEOUT_SECONDS,
            ):
                live.append(record)
                continue
            try:
                os.remove(path)
            except OSError:
                pass
        return live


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
