"""Task creation helpers for turning configs or shell scripts into disk-backed tasks."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import stat
import time
from typing import Any, Dict, List, Sequence

from omegaconf import DictConfig, OmegaConf

from pyruns._config import (
    RUN_LOGS_DIR,
    TASK_KIND_CONFIG,
    TASK_KIND_SHELL,
    TASK_KIND_TO_CONFIG_FILENAME,
)
from pyruns.utils import get_logger, get_now_str
from pyruns.utils.info_io import (
    existing_workspace_script,
    load_script_info,
    run_slot_count,
    save_task_info,
    update_task_metadata,
    validate_task_name,
    validate_tasks_root,
)
from pyruns.utils.process_utils import get_process_create_time, is_pid_running
from pyruns.utils.lock_owner import RELEASED_LOCK_SUFFIX, mark_json_lock_released, parse_json_lock_owner
from pyruns.utils.native_lock import LOCK_PROTOCOL, NativeFileGuard
from pyruns.utils.shell_runtime import get_shell_config_filename_for_workspace
from pyruns.utils.temp_paths import create_inherited_temp_dir
from pyruns.utils.task_storage import new_task_root, visible_task_roots
from pyruns.utils.task_files import (
    build_task_preview_and_search,
    is_known_task_kind,
    normalize_task_kind,
    write_task_payload,
)

logger = get_logger(__name__)

_TASK_NAME_LOCK_PREFIX = ".pyruns-create-"
_TASK_NAME_LOCK_SUFFIX = ".lock"
_TASK_NAME_GUARD_FILENAME = ".pyruns-create.lock.guard"
_TASK_NAME_LOCK_OWNER_HOST = socket.gethostname().lower()
_TASK_NAME_LOCK_RELEASE_ATTEMPTS = 15
_TASK_NAME_LOCK_RELEASE_RETRY_DELAY_SEC = 0.02


class _TaskCreationRollbackConflict(RuntimeError):
    """Raised when a published task is no longer safe for batch rollback."""


def _resolve_requested_task_kind(task_kind: str) -> str:
    """Normalize task-kind input and reject unsupported values."""

    requested_kind = str(task_kind or TASK_KIND_CONFIG).strip().lower()
    if not is_known_task_kind(requested_kind):
        raise ValueError(f"Unsupported task kind: {task_kind}")
    return normalize_task_kind(requested_kind)


def _config_without_ui_metadata(config: Dict[str, Any] | DictConfig) -> DictConfig:
    """Return a mapping config without generator-only metadata keys."""

    if isinstance(config, DictConfig):
        raw = OmegaConf.to_container(config, resolve=False)
    else:
        raw = dict(config or {})
    if not isinstance(raw, dict):
        raise ValueError("Configuration root must be a mapping")
    cleaned = {
        key: value
        for key, value in raw.items()
        if not str(key).startswith("_meta")
    }
    # TaskGenerator is also a public Python API and historically accepted
    # date/datetime values. Keep those objects in the OmegaConf tree until the
    # payload/API serialization boundary converts them to supported values.
    normalized = OmegaConf.create(cleaned, flags={"allow_objects": True})
    if not isinstance(normalized, DictConfig):
        raise ValueError("Configuration root must be a mapping")
    return normalized


def create_task_object(
    task_dir: str,
    name: str,
    *,
    task_kind: str = TASK_KIND_CONFIG,
    config: Dict[str, Any] | DictConfig | None = None,
    config_text: str = "",
    config_file: str | None = None,
) -> Dict[str, Any]:
    """Build the in-memory representation used by TaskManager and the UI."""

    normalized_kind = _resolve_requested_task_kind(task_kind)
    resolved_config_file = config_file or TASK_KIND_TO_CONFIG_FILENAME[normalized_kind]
    normalized_config = _config_without_ui_metadata(config or {})
    preview_text, search_text = build_task_preview_and_search(
        task_kind=normalized_kind,
        config=normalized_config,
        config_text=config_text,
        task_name=name,
    )
    return {
        "dir": task_dir,
        "name": name,
        "status": "pending",
        "config": normalized_config,
        "config_text": config_text if normalized_kind == TASK_KIND_SHELL else "",
        "config_file": resolved_config_file,
        "task_kind": normalized_kind,
        "log": "",
        "progress": 0.0,
        "created_at": get_now_str(),
        "env": {},
        "pinned": False,
        "start_times": [],
        "finish_times": [],
        "pids": [],
        "pid_create_times": [],
        "run_statuses": [],
        "durations": [],
        "exit_codes": [],
        "source_states": [],
        "run_environments": [],
        "records": [],
        "tracks": [],
        "notes": "",
        "preview_text": preview_text,
        "search_text": search_text,
    }


class TaskGenerator:
    """Create one or many task folders under the workspace tasks directory."""

    def __init__(self, root_dir: str | None = None):
        if root_dir is None:
            from pyruns._config import ROOT_DIR, TASKS_DIR
            from pyruns.utils.settings import load_settings

            root_dir = new_task_root(os.path.join(ROOT_DIR, TASKS_DIR), load_settings(ROOT_DIR)["task_storage"])

        self.root_dir = root_dir
        self._visible_roots = visible_task_roots(root_dir)
        self._reservation_root = self._visible_roots[0]
        if self._reservation_root != self.root_dir:
            validate_tasks_root(self._reservation_root)
            os.makedirs(self._reservation_root, exist_ok=True)
        validate_tasks_root(self.root_dir)
        os.makedirs(self.root_dir, exist_ok=True)
        validate_tasks_root(self.root_dir)

    @staticmethod
    def _path_identity(path: str) -> tuple[int, int] | None:
        """Return a stable directory identity for guarded rollback."""

        try:
            value = os.lstat(path)
        except FileNotFoundError:
            return None
        return int(value.st_dev), int(value.st_ino)

    @classmethod
    def task_directory_identity(cls, path: str) -> tuple[int, int] | None:
        """Return a task-directory identity for guarded cross-component moves."""

        return cls._path_identity(path)

    def _remove_private_task_dir(
        self,
        task_dir: str,
        *,
        expected_identity: tuple[int, int],
    ) -> bool:
        """Remove one direct child created by this generator without following links."""

        try:
            validate_tasks_root(self.root_dir)
        except ValueError:
            logger.warning("Refusing to clean through an unsafe tasks root: %s", self.root_dir)
            return False
        root = os.path.abspath(self.root_dir)
        target = os.path.abspath(task_dir)
        if os.path.normcase(os.path.dirname(target)) != os.path.normcase(root):
            logger.warning("Refusing to clean task path outside tasks root: %s", task_dir)
            return False
        if not os.path.lexists(target):
            return True

        identity = self._path_identity(target)
        if identity != expected_identity:
            logger.warning("Refusing to clean task path whose identity changed: %s", task_dir)
            return False

        try:
            is_junction = getattr(os.path, "isjunction", lambda _path: False)
            if os.path.islink(target):
                os.unlink(target)
            elif is_junction(target):
                os.rmdir(target)
            elif identity is not None and stat.S_ISDIR(os.lstat(target).st_mode):
                shutil.rmtree(target)
            else:
                os.unlink(target)
        except FileNotFoundError:
            return True
        return not os.path.lexists(target)

    def _cleanup_private_task_dir(
        self,
        task_dir: str,
        *,
        expected_identity: tuple[int, int],
    ) -> None:
        """Best-effort cleanup that preserves the original creation failure."""

        try:
            removed = self._remove_private_task_dir(
                task_dir,
                expected_identity=expected_identity,
            )
        except OSError as exc:
            logger.warning("Could not clean incomplete task directory %s: %s", task_dir, exc)
            return
        if not removed:
            logger.warning("Could not safely clean incomplete task directory %s", task_dir)

    def _rollback_created_batch_task(
        self,
        task_dir: str,
        *,
        expected_identity: tuple[int, int],
    ) -> bool:
        """Tombstone and remove a task only while it is still unused batch output."""

        rollback_token = secrets.token_hex(16)

        def _mark_for_rollback(info: Dict[str, Any]) -> None:
            status = str(info.get("status", "pending") or "pending").lower()
            if (
                # Check ownership while holding the metadata lock, before a
                # replacement at the same path can receive our tombstone.
                self._path_identity(task_dir) != expected_identity
                or status != "pending"
                or str(info.get("runner_id", "") or "")
                or run_slot_count(info) != 0
            ):
                raise _TaskCreationRollbackConflict(
                    "task was replaced, started or changed before batch rollback"
                )
            info["status"] = "cancelled"
            info["_creation_rollback"] = rollback_token

        try:
            updated = update_task_metadata(task_dir, _mark_for_rollback)
        except (OSError, TypeError, ValueError, _TaskCreationRollbackConflict) as exc:
            logger.warning("Preserving task that is unsafe to roll back %s: %s", task_dir, exc)
            return False
        if updated.get("_creation_rollback") != rollback_token:
            logger.warning("Preserving task whose rollback marker changed: %s", task_dir)
            return False
        try:
            return self._remove_private_task_dir(
                task_dir,
                expected_identity=expected_identity,
            )
        except OSError as exc:
            logger.warning("Could not remove rolled-back task directory %s: %s", task_dir, exc)
            return False

    def _task_name_lock_path(self, task_name: str) -> str:
        return os.path.join(
            self._reservation_root,
            f"{_TASK_NAME_LOCK_PREFIX}{task_name}{_TASK_NAME_LOCK_SUFFIX}",
        )

    @staticmethod
    def _task_name_lock_snapshot(
        lock_path: str,
    ) -> tuple[tuple[int, int, int, int], bytes] | None:
        try:
            with open(lock_path, "rb") as handle:
                info = os.fstat(handle.fileno())
                content = handle.read(4096)
        except OSError:
            return None
        return (
            (int(info.st_dev), int(info.st_ino), int(info.st_mtime_ns), int(info.st_size)),
            content,
        )

    @staticmethod
    def _task_name_lock_owner(content: bytes) -> Dict[str, Any] | None:
        return parse_json_lock_owner(content)

    @classmethod
    def _task_name_lock_is_stale(
        cls,
        snapshot: tuple[tuple[int, int, int, int], bytes],
    ) -> bool:
        owner = cls._task_name_lock_owner(snapshot[1])
        if owner is None or owner.get("lock_protocol") != LOCK_PROTOCOL:
            return False
        if snapshot[1].endswith(RELEASED_LOCK_SUFFIX):
            return True
        if owner["host"].lower() != _TASK_NAME_LOCK_OWNER_HOST:
            return False

        pid = owner["pid"]
        if not is_pid_running(pid):
            return True
        expected = owner.get("process_create_time")
        if expected is None:
            return False
        try:
            expected_value = float(expected)
        except (TypeError, ValueError, OverflowError):
            return False
        actual = get_process_create_time(pid)
        return bool(actual is not None and abs(actual - expected_value) > 0.01)

    def _quarantine_task_name_lock(
        self,
        lock_path: str,
        expected: tuple[tuple[int, int, int, int], bytes],
    ) -> bool:
        validate_tasks_root(self._reservation_root)
        if self._task_name_lock_snapshot(lock_path) != expected:
            return False
        quarantine_path = (
            f"{lock_path}.stale-{os.getpid()}-{secrets.token_hex(8)}"
        )
        try:
            os.replace(lock_path, quarantine_path)
        except FileNotFoundError:
            return True
        except OSError:
            return False

        if self._task_name_lock_snapshot(quarantine_path) != expected:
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

    def _remove_stale_task_name_lock(self, lock_path: str) -> bool:
        snapshot = self._task_name_lock_snapshot(lock_path)
        return bool(
            snapshot is not None
            and self._task_name_lock_is_stale(snapshot)
            and self._quarantine_task_name_lock(lock_path, snapshot)
        )

    def _try_reserve_task_name(
        self,
        task_name: str,
    ) -> tuple[str, int, tuple[int, int]] | None:
        """Atomically reserve one candidate name across Pyruns processes."""

        validate_tasks_root(self.root_dir)
        with self._task_name_guard():
            return self._reserve_task_name_locked(task_name)

    def _task_name_guard(self) -> NativeFileGuard:
        # Only namespace edits are serialized; building different tasks may
        # proceed concurrently while their individual reservations stay live.
        validate_tasks_root(self._reservation_root)
        return NativeFileGuard(
            os.path.join(self._reservation_root, _TASK_NAME_GUARD_FILENAME),
            self._reservation_root, label="Task name reservation guard",
        )

    def _reserve_task_name_locked(self, task_name: str) -> tuple[str, int, tuple[int, int]] | None:
        if any(os.path.lexists(os.path.join(root, task_name)) for root in self._visible_roots if root != self.root_dir):
            return None
        lock_path = self._task_name_lock_path(task_name)
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
        flags |= int(getattr(os, "O_BINARY", 0))
        flags |= int(getattr(os, "O_CLOEXEC", 0))
        while True:
            try:
                fd = os.open(lock_path, flags, 0o600)
                break
            except FileExistsError:
                if self._remove_stale_task_name_lock(lock_path):
                    continue
                snapshot = self._task_name_lock_snapshot(lock_path)
                owner = self._task_name_lock_owner(snapshot[1]) if snapshot else None
                if owner is None or owner.get("lock_protocol") != LOCK_PROTOCOL:
                    logger.warning(
                        "Task name reservation belongs to an older or different runtime: %s. "
                        "Let it finish; for an abandoned reservation, recover from its original "
                        "runtime or remove only this .lock file after confirming all writers "
                        "have stopped. Keep the .guard file.", lock_path,
                    )
                return None

        identity: tuple[int, int] | None = None
        try:
            lock_stat = os.fstat(fd)
            identity = int(lock_stat.st_dev), int(lock_stat.st_ino)
            payload = json.dumps(
                {
                    "host": _TASK_NAME_LOCK_OWNER_HOST,
                    "pid": os.getpid(),
                    "process_create_time": get_process_create_time(os.getpid()),
                    "token": secrets.token_hex(16),
                    "lock_protocol": LOCK_PROTOCOL,
                },
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("ascii")
            offset = 0
            while offset < len(payload):
                written = os.write(fd, payload[offset:])
                if written <= 0:
                    raise OSError(f"Could not write task name reservation: {lock_path}")
                offset += written
            os.fsync(fd)
            return lock_path, fd, identity
        except BaseException:
            try:
                os.close(fd)
            finally:
                if identity is not None and self._path_identity(lock_path) == identity:
                    try:
                        os.unlink(lock_path)
                    except OSError:
                        pass
            raise

    def _reservation_is_owned(
        self,
        reservation: tuple[str, int, tuple[int, int]],
    ) -> bool:
        lock_path, _fd, identity = reservation
        try:
            validate_tasks_root(self._reservation_root)
            return self._path_identity(lock_path) == identity
        except (OSError, ValueError):
            return False

    def _release_task_name_reservation(
        self,
        reservation: tuple[str, int, tuple[int, int]],
    ) -> None:
        """Release only the reservation file opened by this generator."""

        lock_path, fd, identity = reservation
        guard = self._task_name_guard()
        fd_closed = False
        try:
            try:
                guard.acquire()
            except (OSError, ValueError) as exc:
                # A task may already be published. Finish through the original
                # descriptor and leave cleanup to a later guarded contender;
                # never replace a successful creation with a cleanup failure.
                logger.warning("Deferring task name reservation cleanup %s: %s", lock_path, exc)
            try:
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) == identity:
                    mark_json_lock_released(fd)
            except OSError:
                pass
            finally:
                try:
                    os.close(fd)
                except OSError as exc:
                    logger.warning("Could not close task name reservation %s: %s", lock_path, exc)
                fd_closed = True
                if guard.acquired:
                    self._remove_task_name_reservation(lock_path, identity)
        finally:
            try:
                if not fd_closed:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            finally:
                guard.close()

    def _remove_task_name_reservation(self, lock_path: str, identity: tuple[int, int]) -> None:
        for attempt in range(_TASK_NAME_LOCK_RELEASE_ATTEMPTS):
            try:
                validate_tasks_root(self._reservation_root)
                if self._path_identity(lock_path) != identity:
                    logger.warning("Refusing to remove replaced task reservation: %s", lock_path)
                    return
                os.unlink(lock_path)
                return
            except FileNotFoundError:
                return
            except PermissionError as exc:
                # A Windows reader may deny deletion after our fd closes.
                # Recheck the directory and file identity on every attempt.
                if attempt >= _TASK_NAME_LOCK_RELEASE_ATTEMPTS - 1:
                    logger.warning("Could not remove task name reservation %s: %s", lock_path, exc)
                    return
                time.sleep(_TASK_NAME_LOCK_RELEASE_RETRY_DELAY_SEC * (attempt + 1))
            except (OSError, ValueError) as exc:
                logger.warning("Could not remove task name reservation %s: %s", lock_path, exc)
                return

    def reserve_exact_task_name(
        self,
        task_name: str,
    ) -> tuple[str, int, tuple[int, int]] | None:
        """Reserve one exact final task name without choosing a suffix.

        Restore uses the same reservation namespace as normal task creation so
        two Pyruns processes cannot both publish the same direct child under
        ``tasks/``. The caller must release a successful reservation.
        """

        name_error = validate_task_name(task_name)
        if name_error:
            raise ValueError(name_error)
        validate_tasks_root(self.root_dir)
        task_dir = os.path.join(self.root_dir, task_name)
        if os.path.lexists(task_dir):
            return None
        reservation = self._try_reserve_task_name(task_name)
        if reservation is None:
            return None
        if os.path.lexists(task_dir):
            self._release_task_name_reservation(reservation)
            return None
        return reservation

    def owns_task_name_reservation(
        self,
        reservation: tuple[str, int, tuple[int, int]],
    ) -> bool:
        """Return whether a previously acquired exact-name reservation is intact."""

        return self._reservation_is_owned(reservation)

    def release_task_name_reservation(
        self,
        reservation: tuple[str, int, tuple[int, int]],
    ) -> None:
        """Release a reservation returned by :meth:`reserve_exact_task_name`."""

        self._release_task_name_reservation(reservation)

    def _resolve_script_path(self) -> str:
        """Best-effort lookup of the source script from workspace metadata."""

        workspace_dir = os.path.dirname(self.root_dir)
        script_info = load_script_info(workspace_dir)
        script_path = str(script_info.get("script_path", "") or "")
        return existing_workspace_script(workspace_dir, script_path)

    @staticmethod
    def _clean_task_config(config: Dict[str, Any] | DictConfig) -> DictConfig:
        """Remove UI-only metadata while retaining an OmegaConf container."""

        return _config_without_ui_metadata(config)

    def create_task(
        self,
        name_prefix: str,
        config: Dict[str, Any] | DictConfig | None = None,
        *,
        exact_name: bool = False,
        config_text: str = "",
        group_index: str = "",
        task_kind: str = TASK_KIND_CONFIG,
        config_file: str | None = None,
        task_metadata: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        """Create one task folder with task metadata, task payload, and ``run_logs/``."""

        timestamp = get_now_str()
        base_name = str(name_prefix) if name_prefix else ""
        if not base_name:
            base_name = f"task_{timestamp}"

        base_folder_name = f"{base_name}_{group_index}" if group_index else base_name
        name_error = validate_task_name(base_folder_name)
        if name_error:
            raise ValueError(name_error)

        normalized_kind = _resolve_requested_task_kind(task_kind)
        resolved_config_file = config_file or TASK_KIND_TO_CONFIG_FILENAME[normalized_kind]
        clean_config = self._clean_task_config(config or {})
        clean_config_text = str(config_text or "")
        metadata = dict(task_metadata or {})
        script_path = self._resolve_script_path()

        validate_tasks_root(self.root_dir)
        attempt = 0
        while True:
            if attempt == 0:
                folder_name = base_folder_name
            elif attempt == 1:
                folder_name = f"{base_folder_name}_{int(time.time() * 1000)}"
            else:
                folder_name = f"{base_folder_name}_{int(time.time() * 1000)}_{attempt - 1}"

            name_error = validate_task_name(folder_name)
            if name_error:
                raise ValueError(name_error)
            task_dir = os.path.join(self.root_dir, folder_name)
            reservation = self._try_reserve_task_name(folder_name)
            if reservation is None:
                if exact_name:
                    raise ValueError(
                        f"Task name '{base_folder_name}' already exists or is being created"
                    )
                attempt += 1
                continue

            staging_dir = ""
            staging_identity: tuple[int, int] | None = None
            try:
                if os.path.lexists(task_dir):
                    if exact_name:
                        raise ValueError(
                            f"Task name '{base_folder_name}' already exists or is being created"
                        )
                    attempt += 1
                    continue

                staging_dir = str(
                    create_inherited_temp_dir(".pyruns-task-", parent=self.root_dir)
                )
                staging_identity = self._path_identity(staging_dir)
                if staging_identity is None:
                    raise OSError(f"Could not verify private task directory: {staging_dir}")
                task_obj = create_task_object(
                    task_dir,
                    folder_name,
                    task_kind=normalized_kind,
                    config=clean_config,
                    config_text=clean_config_text,
                    config_file=resolved_config_file,
                )
                task_obj.update(metadata)

                task_info: Dict[str, Any] = {
                    "name": task_obj["name"],
                    "status": task_obj["status"],
                    "progress": task_obj["progress"],
                    "created_at": task_obj["created_at"],
                    "pinned": task_obj["pinned"],
                    "task_kind": normalized_kind,
                    "config_file": resolved_config_file,
                    "start_times": [],
                    "finish_times": [],
                    "pids": [],
                    "durations": [],
                    "exit_codes": [],
                    "source_states": [],
                    "run_environments": [],
                    "records": [],
                    "tracks": [],
                }
                task_info.update(metadata)
                if script_path:
                    task_info["script"] = script_path

                save_task_info(staging_dir, task_info)
                write_task_payload(
                    staging_dir,
                    task_kind=normalized_kind,
                    config_file=resolved_config_file,
                    config=clean_config,
                    config_text=clean_config_text,
                )
                os.makedirs(os.path.join(staging_dir, RUN_LOGS_DIR), exist_ok=False)
                validate_tasks_root(self.root_dir)
                if self._path_identity(staging_dir) != staging_identity:
                    raise OSError(f"Private task directory identity changed: {staging_dir}")
                if not self._reservation_is_owned(reservation):
                    if exact_name:
                        raise ValueError(
                            f"Task name '{base_folder_name}' already exists or is being created"
                        )
                    attempt += 1
                    continue

                # The final task name remains absent until every required artifact exists.
                # The exclusive name reservation prevents another Pyruns creator from
                # introducing this target during the final check/rename interval.
                if os.path.lexists(task_dir):
                    if exact_name:
                        raise ValueError(
                            f"Task name '{base_folder_name}' already exists or is being created"
                        )
                    attempt += 1
                    continue
                try:
                    os.rename(staging_dir, task_dir)
                except OSError as exc:
                    if os.path.lexists(task_dir):
                        if exact_name:
                            raise ValueError(
                                f"Task name '{base_folder_name}' already exists or is being created"
                            ) from exc
                        attempt += 1
                        continue
                    raise
                staging_dir = ""

                logger.debug("Created task '%s' at %s", folder_name, task_dir)
                return task_obj
            finally:
                if staging_dir and staging_identity is not None:
                    self._cleanup_private_task_dir(
                        staging_dir,
                        expected_identity=staging_identity,
                    )
                self._release_task_name_reservation(reservation)

    def create_tasks(
        self,
        configs: Sequence[Dict[str, Any] | DictConfig],
        name_prefix: str,
        task_kind: str = TASK_KIND_CONFIG,
    ) -> List[Dict[str, Any]]:
        """Create many config tasks, appending ``i-of-n`` suffixes when needed."""

        total = len(configs)
        normalized_kind = _resolve_requested_task_kind(task_kind)
        tasks: List[Dict[str, Any]] = []
        created: List[tuple[str, tuple[int, int]]] = []
        try:
            for index, config in enumerate(configs, start=1):
                group_index = f"{index}-of-{total}" if total > 1 else ""
                task = self.create_task(
                    name_prefix,
                    config,
                    group_index=group_index,
                    task_kind=normalized_kind,
                )
                tasks.append(task)
                identity = self._path_identity(task["dir"])
                if identity is None:
                    raise OSError(f"Could not verify created task directory: {task['dir']}")
                created.append((task["dir"], identity))
        except BaseException:
            for task_dir, identity in reversed(created):
                self._rollback_created_batch_task(
                    task_dir,
                    expected_identity=identity,
                )
            raise
        return tasks

    def create_shell_task(
        self,
        name_prefix: str,
        shell_text: str,
        *,
        exact_name: bool = False,
        command_mode: str = 'shell',
        command_argv: List[str] | None = None,
        workdir: str | None = None,
        shell_executable: str | None = None,
        shell_kind: str | None = None,
        env: Dict[str, str] | None = None,
        script_path: str | None = None,
    ) -> Dict[str, Any]:
        """Create a single shell task backed by one shell-native payload file."""

        config_file = get_shell_config_filename_for_workspace(os.path.dirname(self.root_dir))
        metadata: Dict[str, Any] = {
            'command_mode': str(command_mode or 'shell'),
            'env': {str(key): str(value) for key, value in (env or {}).items()},
        }
        if command_argv is not None:
            metadata['cmd'] = [str(part) for part in command_argv]
        if workdir:
            metadata['workdir'] = os.path.abspath(workdir)
        if shell_executable:
            metadata['shell_executable'] = str(shell_executable)
        if shell_kind:
            metadata['shell_kind'] = str(shell_kind)
        if script_path:
            metadata['script'] = os.path.abspath(script_path)
        return self.create_task(
            name_prefix,
            config=None,
            exact_name=exact_name,
            config_text=shell_text,
            task_kind=TASK_KIND_SHELL,
            config_file=config_file,
            task_metadata=metadata,
        )
