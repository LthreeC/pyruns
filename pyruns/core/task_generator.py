"""Task creation helpers for turning configs or shell scripts into disk-backed tasks."""

from __future__ import annotations

import os
import secrets
import shutil
import stat
import time
from typing import Any, Dict, List, Sequence

from omegaconf import DictConfig, OmegaConf

from pyruns._config import (
    RUN_LOGS_DIR,
    STAGED_TASK_PREFIX,
    TASK_KIND_CONFIG,
    TASK_KIND_SHELL,
    TASK_KIND_TO_CONFIG_FILENAME,
)
from pyruns.utils import get_logger, get_now_str
from pyruns.utils.file_boundary import extended_io_path
from pyruns.utils.info_io import (
    existing_workspace_script,
    load_script_info,
    run_slot_count,
    save_staged_task_info,
    update_task_metadata,
    validate_task_name,
    validate_tasks_root,
)
from pyruns.utils.shell_runtime import get_shell_config_filename_for_workspace
from pyruns.utils.temp_paths import create_inherited_temp_dir
from pyruns.utils.task_storage import new_task_root, publish_task_directory, visible_task_roots
from pyruns.utils.task_files import (
    build_task_preview_and_search,
    is_known_task_kind,
    normalize_task_kind,
    write_task_payload,
)

logger = get_logger(__name__)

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
        # Empty means inherit the project Runtime GPU Queue default.
        "gpu_queue": None,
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
        common_root = self._visible_roots[0]
        if common_root != root_dir:
            validate_tasks_root(common_root)
            if not os.path.isdir(common_root):
                os.makedirs(common_root, exist_ok=True)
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
        root = extended_io_path(os.path.abspath(self.root_dir))
        target = extended_io_path(os.path.abspath(task_dir))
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
                # Recheck ownership each time the metadata edit is attempted.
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
        duplicate = f"Task name '{base_folder_name}' already exists"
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
            candidates = [os.path.join(root, folder_name) for root in self._visible_roots]
            if any(os.path.lexists(path) for path in candidates):
                if exact_name:
                    raise ValueError(duplicate)
                attempt += 1
                continue

            staging_dir = ""
            staging_identity: tuple[int, int] | None = None
            try:
                # Staging includes a random directory and temporary filenames
                # that can exceed MAX_PATH even for a short final task name.
                # Keep the public task path in its normal, portable spelling.
                staging_dir = str(create_inherited_temp_dir(
                    STAGED_TASK_PREFIX, parent=extended_io_path(self.root_dir),
                ))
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

                save_staged_task_info(staging_dir, task_info)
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
                try:
                    if any(path != task_dir and os.path.lexists(path) for path in candidates):
                        raise FileExistsError(task_dir)
                    publish_task_directory(staging_dir, task_dir, identity=staging_identity)
                except FileExistsError as exc:
                    if exact_name:
                        raise ValueError(duplicate) from exc
                    attempt += 1
                    continue
                staging_dir = ""
                task_obj["task_identity"] = f"{staging_identity[0]}:{staging_identity[1]}"

                logger.debug("Created task '%s' at %s", folder_name, task_dir)
                return task_obj
            finally:
                if staging_dir and staging_identity is not None:
                    self._cleanup_private_task_dir(
                        staging_dir,
                        expected_identity=staging_identity,
                    )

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
                if identity is None or task["task_identity"] != f"{identity[0]}:{identity[1]}":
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
