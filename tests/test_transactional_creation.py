"""Failure-atomicity regression tests for task and launcher metadata creation."""

from __future__ import annotations

import json
import multiprocessing
import os
import queue
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import pyruns
import pyruns.core.task_generator as task_generator_module
import pyruns.launcher as launcher
import pyruns.utils.info_io as info_io
from pyruns.cli import commands
from pyruns._config import (
    CONFIG_DEFAULT_FILENAME,
    CONFIG_FILENAME,
    DEFAULT_ROOT_NAME,
    SCRIPT_INFO_FILENAME,
)
from pyruns.core.task_generator import TaskGenerator
from pyruns.core.task_manager import TaskManager
from pyruns.utils.file_boundary import extended_io_path


def _task_file_contents(task_dir):
    return {
        path.name: path.read_bytes()
        for path in task_dir.iterdir()
        if path.is_file() and path.name != ".task_info.json.lock.guard"
    }


def _create_task_in_process(tasks_root, value, exact_name, barrier, result_queue):
    """Make both creators reach the filesystem rename for the same target."""
    original = os.rename

    def synchronize_publish(source, destination):
        if Path(destination).name == "process":
            barrier.wait(timeout=10)
        return original(source, destination)

    os.rename = synchronize_publish
    try:
        task = TaskGenerator(root_dir=tasks_root).create_task("process", {"value": value}, exact_name=exact_name)
        result_queue.put(("ok", task["name"], value))
    except ValueError as exc:
        result_queue.put(("conflict", str(exc), value))
    except BaseException as exc:
        result_queue.put(("error", repr(exc), value))


def test_create_task_is_complete_before_atomic_publish(tmp_path, monkeypatch):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))
    real_rename = os.rename
    observed: dict[str, Path] = {}

    def inspect_publish(source, destination):
        source_path = Path(source)
        destination_path = Path(destination)
        if source_path.name.startswith(".pyruns-task-"):
            assert source_path.parent.samefile(tasks_root)
            assert destination_path == tasks_root / "alpha"
            assert not destination_path.exists()
            assert (source_path / "task_info.json").is_file()
            assert (source_path / CONFIG_FILENAME).is_file()
            assert (source_path / "run_logs").is_dir()
            assert set(source_path.iterdir()) == {
                source_path / "task_info.json", source_path / CONFIG_FILENAME, source_path / "run_logs",
            }
            observed["source"] = source_path
            observed["destination"] = destination_path
        return real_rename(source, destination)

    monkeypatch.setattr(task_generator_module.os, "rename", inspect_publish)

    task = generator.create_task("alpha", {"value": 1})

    assert observed["destination"] == Path(task["dir"])
    assert not observed["source"].exists()
    saved_info = json.loads(
        (Path(task["dir"]) / "task_info.json").read_text(encoding="utf-8")
    )
    assert saved_info["name"] == "alpha"
    assert list(tasks_root.iterdir()) == [Path(task["dir"])]


def test_nested_device_tasks_keep_short_public_paths_and_publish_both_payloads(tmp_path):
    # Only the temporary staging files exceed the traditional 260 characters.
    root = tmp_path / ("x" * max(1, 166 - len(str(tmp_path)))) / "_pyruns_" / "_shell_" / "tasks-workstation-123456789abc"
    generator = TaskGenerator(root_dir=str(root))
    shell = generator.create_shell_task("shell", "echo hello", exact_name=True)
    config = generator.create_task("config", {"seed": 42}, exact_name=True)
    assert shell["dir"] == str(root / "shell")
    assert config["dir"] == str(root / "config")
    assert (root / "shell" / shell["config_file"]).read_text(encoding="utf-8") == "echo hello"
    assert yaml.safe_load((root / "config" / CONFIG_FILENAME).read_text(encoding="utf-8")) == {"seed": 42}
    assert {p.name for p in root.iterdir()} == {"shell", "config"}


def test_concurrent_creators_choose_distinct_names_at_publish(tmp_path, monkeypatch):
    tasks_root = tmp_path / "tasks"
    generators = [
        TaskGenerator(root_dir=str(tasks_root)),
        TaskGenerator(root_dir=str(tasks_root)),
    ]
    barrier = threading.Barrier(2)
    original = os.rename

    def synchronize_publish(source, destination):
        if Path(destination).name == "same":
            barrier.wait(timeout=5)
        return original(source, destination)

    monkeypatch.setattr(os, "rename", synchronize_publish)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(generators[index].create_task, "same", {"value": index})
            for index in range(2)
        ]
        tasks = [future.result(timeout=10) for future in futures]

    assert len({task["name"] for task in tasks}) == 2
    assert "same" in {task["name"] for task in tasks}
    persisted_values = {
        yaml.safe_load(
            (Path(task["dir"]) / CONFIG_FILENAME).read_text(encoding="utf-8")
        )["value"]
        for task in tasks
    }
    assert persisted_values == {0, 1}
    assert {path.name for path in tasks_root.iterdir()} == {task["name"] for task in tasks}


def test_existing_empty_target_is_not_replaced_by_a_creator(tmp_path):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))
    empty_target = tasks_root / "alpha"
    empty_target.mkdir()

    with pytest.raises(ValueError, match="already exists"):
        generator.create_shell_task("alpha", "echo exact\n", exact_name=True)
    task = generator.create_task("alpha", {"value": 1})

    assert empty_target.is_dir()
    assert list(empty_target.iterdir()) == []
    assert task["name"].startswith("alpha_")
    assert Path(task["dir"]).is_dir()


@pytest.mark.parametrize("exact_name", [False, True])
def test_processes_publish_same_name_without_overwrite(tmp_path, exact_name):
    if os.name == "nt":
        pytest.skip("process-creation regression runs in POSIX environments")

    tasks_root = tmp_path / "tasks"
    TaskGenerator(root_dir=str(tasks_root))
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    result_queue = context.Queue()
    processes = [
        context.Process(
            target=_create_task_in_process,
            args=(str(tasks_root), value, exact_name, barrier, result_queue),
        )
        for value in (1, 2)
    ]

    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=15)
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        assert [process.exitcode for process in processes] == [0, 0]
        results = [result_queue.get(timeout=2) for _ in processes]
    except queue.Empty as exc:
        pytest.fail(f"concurrent creator did not report a result: {exc}")
    finally:
        result_queue.close()
        result_queue.join_thread()

    successes = {name: value for status, name, value in results if status == "ok"}
    if exact_name:
        assert len(successes) == 1 and "process" in successes
        assert ("conflict", "Task name 'process' already exists", 3 - successes["process"]) in results
    else:
        assert len(successes) == 2 and "process" in successes
        assert set(successes.values()) == {1, 2}
    assert {path.name for path in tasks_root.iterdir()} == set(successes)
    for name, value in successes.items():
        task_dir = tasks_root / name
        assert yaml.safe_load((task_dir / CONFIG_FILENAME).read_text(encoding="utf-8")) == {"value": value}
        assert info_io.load_task_metadata(str(task_dir))["name"] == name


def test_create_task_failure_removes_private_staging_directory(tmp_path, monkeypatch):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))

    def fail_payload(task_dir, **_kwargs):
        (Path(task_dir) / "partial-payload").write_text("partial", encoding="utf-8")
        raise RuntimeError("payload failed")

    monkeypatch.setattr(task_generator_module, "write_task_payload", fail_payload)

    with pytest.raises(RuntimeError, match="payload failed"):
        generator.create_task("broken", {"value": 1})

    assert list(tasks_root.iterdir()) == []


def test_task_scan_ignores_transactional_staging_directories(tmp_path):
    tasks_root = tmp_path / "tasks"
    tasks_root.mkdir()
    (tasks_root / ".pyruns-task-incomplete").mkdir()

    manager = TaskManager(tasks_dir=str(tasks_root), lazy_scan=False)
    try:
        assert manager.list_tasks() == []
    finally:
        manager.shutdown()


def test_task_scan_rejects_link_alias_to_another_task(tmp_path):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))
    victim = generator.create_task("victim", {"value": 1})
    alias = tasks_root / "alias"
    try:
        alias.symlink_to(Path(victim["dir"]), target_is_directory=True)
    except (NotImplementedError, OSError):
        pytest.skip("directory symlinks are unavailable")

    manager = TaskManager(tasks_dir=str(tasks_root), lazy_scan=False)
    try:
        assert [task["name"] for task in manager.list_tasks()] == ["victim"]
        with pytest.raises(ValueError, match="must not be a symlink"):
            info_io.update_task_info(str(alias), lambda info: info.update({"pinned": True}))
        assert info_io.load_task_info(victim["dir"], raise_error=True)["pinned"] is False
    finally:
        manager.shutdown()


def test_bootstrap_rejects_linked_config_default_without_touching_target(tmp_path):
    script = tmp_path / "train.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    custom = tmp_path / "custom.yaml"
    custom.write_text("value: replacement\n", encoding="utf-8")
    workspace = Path(launcher.workspace_root_for_script(str(script)))
    workspace.mkdir(parents=True)
    victim = tmp_path / "victim.yaml"
    victim.write_text("value: keep\n", encoding="utf-8")
    config_default = workspace / "config_default.yaml"
    try:
        config_default.symlink_to(victim)
    except (NotImplementedError, OSError):
        pytest.skip("file symlinks are unavailable")

    with pytest.raises(ValueError, match="must not be a symlink"):
        launcher.bootstrap_workspace(str(script), custom_yaml=str(custom))

    assert victim.read_text(encoding="utf-8") == "value: keep\n"
    assert config_default.is_symlink()


def test_ensure_config_default_rejects_simulated_reparse_file(tmp_path, simulate_reparse):
    config_default = tmp_path / "config_default.yaml"
    config_default.write_text("value: keep\n", encoding="utf-8")
    simulate_reparse(config_default)

    with pytest.raises(ValueError, match="regular file"):
        pyruns.ensure_config_default(str(tmp_path))

    assert config_default.read_text(encoding="utf-8") == "value: keep\n"


def test_ensure_config_default_rejects_simulated_reparse_workspace(tmp_path, simulate_reparse):
    workspace = tmp_path / DEFAULT_ROOT_NAME / "train"
    workspace.mkdir(parents=True)
    simulate_reparse(workspace)

    with pytest.raises(ValueError, match="Managed workspace path must not contain"):
        pyruns.ensure_config_default(str(workspace))
    assert not (workspace / CONFIG_DEFAULT_FILENAME).exists()


def test_delete_rejects_reparse_trash_before_mutating_task(tmp_path, simulate_reparse):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))
    task = generator.create_task("keep", {"value": 1})
    trash = tasks_root / ".trash"
    trash.mkdir()
    simulate_reparse(trash)
    manager = TaskManager(tasks_dir=str(tasks_root), lazy_scan=False)
    try:
        with pytest.raises(ValueError, match="reparse point"):
            manager.delete_tasks(["keep"])
        assert Path(task["dir"]).is_dir()
        assert info_io.load_task_info(task["dir"], raise_error=True)["status"] == "pending"
    finally:
        manager.shutdown()


def test_delete_uses_exact_unique_trash_destination_without_nesting(tmp_path, monkeypatch):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))
    task = generator.create_task("alpha", {"value": 1})
    trash = tasks_root / ".trash"
    trash.mkdir()
    (trash / "alpha").mkdir()
    first_conflict = trash / "alpha_2026-08-09_12-00-00_aaaaaaaa"
    first_conflict.mkdir()
    sentinel = first_conflict / "keep.txt"
    sentinel.write_text("do not nest here", encoding="utf-8")
    suffixes = iter(("aaaaaaaa", "bbbbbbbb"))

    monkeypatch.setattr(
        "pyruns.core.task_manager.get_now_str",
        lambda: "2026-08-09_12-00-00",
    )
    monkeypatch.setattr(
        "pyruns.core.task_manager.uuid.uuid4",
        lambda: SimpleNamespace(hex=next(suffixes)),
    )

    manager = TaskManager(tasks_dir=str(tasks_root), lazy_scan=False)
    try:
        assert manager.delete_tasks(["alpha"]) == ["alpha"]
    finally:
        manager.shutdown()

    destination = trash / "alpha_2026-08-09_12-00-00_bbbbbbbb"
    assert destination.is_dir()
    assert (destination / "task_info.json").is_file()
    assert sentinel.read_text(encoding="utf-8") == "do not nest here"
    assert not (first_conflict / "alpha").exists()
    assert not Path(task["dir"]).exists()


def test_restore_rejects_invalid_metadata_before_moving(tmp_path):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))
    generator.create_task("broken", {"value": 1})
    manager = TaskManager(tasks_dir=str(tasks_root), lazy_scan=False)
    try:
        assert manager.delete_tasks(["broken"]) == ["broken"]
        trash_entry = tasks_root / ".trash" / "broken"
        (trash_entry / "task_info.json").unlink()

        with pytest.raises(commands.CliError, match="invalid task metadata"):
            commands.cmd_restore(
                SimpleNamespace(json_output=False),
                SimpleNamespace(tasks=["broken"]),
                manager,
            )

        assert trash_entry.is_dir()
        assert not (tasks_root / "broken").exists()
    finally:
        manager.shutdown()


@pytest.mark.parametrize("started", [False, True])
def test_batch_restore_rolls_back_only_unused_tasks(tmp_path, monkeypatch, started):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))
    generator.create_task("first", {"value": 1})
    generator.create_task("second", {"value": 2})
    manager = TaskManager(tasks_dir=str(tasks_root), lazy_scan=False)
    try:
        assert manager.delete_tasks(["first", "second"]) == ["first", "second"]
        real_rename = os.rename

        def fail_second_restore(source, destination):
            source_path = Path(source)
            if source_path.parent.name == ".trash" and source_path.name == "second":
                if started:
                    info_io.update_task_metadata(str(tasks_root / "first"), lambda info: info.update(
                        status="running", run_index=1, runner_id="remote:1234:active",
                        runner_host="remote", lease_until=9_999_999_999.0,
                    ))
                raise PermissionError("second restore blocked")
            return real_rename(source, destination)

        monkeypatch.setattr(commands.os, "rename", fail_second_restore)

        with pytest.raises(commands.CliError, match="second restore blocked"):
            commands.cmd_restore(
                SimpleNamespace(json_output=False),
                SimpleNamespace(tasks=["first", "second"]),
                manager,
            )

        assert (tasks_root / ".trash" / "second").is_dir()
        assert not (tasks_root / "second").exists()
        if started:
            assert not (tasks_root / ".trash" / "first").exists()
            assert info_io.load_task_metadata(str(tasks_root / "first"))["runner_id"] == "remote:1234:active"
        else:
            assert (tasks_root / ".trash" / "first").is_dir()
            assert not (tasks_root / "first").exists()
    finally:
        manager.shutdown()


def test_restore_preserves_task_created_at_publish_boundary(tmp_path, monkeypatch):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))
    generator.create_task("alpha", {"value": "restored"})
    manager = TaskManager(tasks_dir=str(tasks_root), lazy_scan=False)
    created_during_restore: list[dict] = []
    try:
        assert manager.delete_tasks(["alpha"]) == ["alpha"]
        real_rename = os.rename
        injected = False

        def create_at_publish_boundary(source, destination):
            nonlocal injected
            source_path = Path(source)
            if source_path.parent.name == ".trash" and source_path.name == "alpha" and not injected:
                injected = True
                created_during_restore.append(generator.create_task("alpha", {"value": "new"}))
            return real_rename(source, destination)

        monkeypatch.setattr(commands.os, "rename", create_at_publish_boundary)

        with pytest.raises(commands.CliError, match="an active task has that name"):
            commands.cmd_restore(
                SimpleNamespace(json_output=False),
                SimpleNamespace(tasks=["alpha"]),
                manager,
            )

        assert len(created_during_restore) == 1
        assert Path(created_during_restore[0]["dir"]) == tasks_root / "alpha"
        assert yaml.safe_load((tasks_root / "alpha" / CONFIG_FILENAME).read_text(encoding="utf-8"))["value"] == "new"
        restored = tasks_root / ".trash" / "alpha" / CONFIG_FILENAME
        assert yaml.safe_load(restored.read_text(encoding="utf-8"))["value"] == "restored"
    finally:
        manager.shutdown()


def test_create_task_publish_failure_removes_private_staging_directory(tmp_path, monkeypatch):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))

    def fail_publish(_source, _destination):
        raise PermissionError("publish blocked")

    monkeypatch.setattr(task_generator_module.os, "rename", fail_publish)

    with pytest.raises(PermissionError, match="publish blocked"):
        generator.create_task("blocked", {"value": 1})

    assert list(tasks_root.iterdir()) == []


def test_create_recovers_if_rename_succeeded_before_server_reported_error(tmp_path, monkeypatch):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))
    real_rename = os.rename

    def publish_then_error(source, destination):
        real_rename(source, destination)
        raise FileNotFoundError("source disappeared during the retried rename")

    monkeypatch.setattr(os, "rename", publish_then_error)
    task = generator.create_task("published", {"value": 1}, exact_name=True)

    assert list(tasks_root.iterdir()) == [Path(task["dir"])]
    assert info_io.load_task_metadata(task["dir"])["name"] == task["name"]


def test_batch_failure_rolls_back_only_tasks_created_by_batch(tmp_path, monkeypatch):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))
    existing = tasks_root / "batch_1-of-3"
    existing.mkdir()
    sentinel = existing / "keep.txt"
    sentinel.write_text("existing task", encoding="utf-8")

    real_write_payload = task_generator_module.write_task_payload
    calls = 0

    def fail_second_payload(task_dir, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("second task failed")
        return real_write_payload(task_dir, **kwargs)

    monkeypatch.setattr(task_generator_module, "write_task_payload", fail_second_payload)

    with pytest.raises(RuntimeError, match="second task failed"):
        generator.create_tasks([{"value": 1}, {"value": 2}, {"value": 3}], "batch")

    assert list(tasks_root.iterdir()) == [existing]
    assert sentinel.read_text(encoding="utf-8") == "existing task"


def test_batch_failure_preserves_an_earlier_task_started_by_another_runner(
    tmp_path,
    monkeypatch,
):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))
    real_write_payload = task_generator_module.write_task_payload
    calls = 0

    def start_first_then_fail_second(task_dir, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            published = [
                path
                for path in tasks_root.iterdir()
                if path.is_dir() and not path.name.startswith(".")
            ]
            assert len(published) == 1

            def mark_started(info):
                info.update(
                    {
                        "status": "running",
                        "run_index": 1,
                        "runner_id": "other-host:4242:token",
                        "runner_host": "other-host",
                        "lease_until": 9_999_999_999.0,
                    }
                )

            info_io.update_task_info(str(published[0]), mark_started)
            raise RuntimeError("second task failed after first started")
        return real_write_payload(task_dir, **kwargs)

    monkeypatch.setattr(
        task_generator_module,
        "write_task_payload",
        start_first_then_fail_second,
    )

    with pytest.raises(RuntimeError, match="second task failed after first started"):
        generator.create_tasks([{"value": 1}, {"value": 2}], "batch")

    published = [
        path
        for path in tasks_root.iterdir()
        if path.is_dir() and not path.name.startswith(".")
    ]
    assert len(published) == 1
    preserved = info_io.load_task_info(str(published[0]), raise_error=True)
    assert preserved["status"] == "running"
    assert preserved["runner_id"] == "other-host:4242:token"
    assert "_creation_rollback" not in preserved
    assert list(tasks_root.iterdir()) == published


@pytest.mark.parametrize("replace_at", ["before_rollback", "before_metadata_update"])
def test_batch_failure_does_not_mutate_replacement_task(tmp_path, monkeypatch, replace_at):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(root_dir=str(tasks_root))
    replacement_generator = TaskGenerator(root_dir=str(tasks_root))
    original_write_payload = task_generator_module.write_task_payload
    original_update = task_generator_module.update_task_metadata
    first_task_dir = tasks_root / "batch_1-of-2"
    moved_task_dir = tasks_root / "moved-original"
    replacement_bytes = {}
    calls = 0

    def replace_first_task():
        first_task_dir.rename(moved_task_dir)
        replacement_generator.create_task(
            first_task_dir.name, {"value": "replacement"}, exact_name=True,
            task_metadata={"notes": "created by another caller"},
        )
        replacement_bytes.update(_task_file_contents(first_task_dir))

    def fail_second_payload(task_dir, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            if replace_at == "before_rollback":
                replace_first_task()
            raise RuntimeError("second task failed")
        return original_write_payload(task_dir, **kwargs)

    def update_after_replacement(task_dir, updater):
        if replace_at == "before_metadata_update":
            replace_first_task()
        return original_update(task_dir, updater)

    monkeypatch.setattr(task_generator_module, "write_task_payload", fail_second_payload)
    monkeypatch.setattr(task_generator_module, "update_task_metadata", update_after_replacement)
    with pytest.raises(RuntimeError, match="second task failed"):
        generator.create_tasks([{"value": 1}, {"value": 2}], "batch")

    assert replacement_bytes
    assert _task_file_contents(first_task_dir) == replacement_bytes
    assert info_io.load_task_info(str(first_task_dir), raise_error=True)["status"] == "pending"
    assert info_io.load_task_info(str(moved_task_dir), raise_error=True)["status"] == "pending"
    assert {path.name for path in tasks_root.iterdir()} == {first_task_dir.name, moved_task_dir.name}


@pytest.mark.parametrize("operation, phase, copy_marker", [
    ("rename", "before_begin", False), ("rename", "after_begin", False),
    ("rename", "before_finish", False), ("rename", "before_finish", True),
    ("delete", "before_begin", False), ("delete", "after_begin", False),
])
def test_directory_operation_preserves_replacement_task(
    tmp_path, monkeypatch, operation, phase, copy_marker,
):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(str(tasks_root))
    generator.create_task("original", {"value": "original"}, exact_name=True)
    manager = TaskManager(str(tasks_root), lazy_scan=False, owns_task_lifecycle=False)
    replacement_dir = tasks_root / ("renamed" if phase == "before_finish" else "original")
    preserved_dir = tasks_root / "preserved-original"
    replacement_bytes = {}
    method_name = "_finish_namespace_operation" if phase == "before_finish" else "_begin_namespace_operation"
    original_method = getattr(manager, method_name)

    def replace_task():
        replacement_dir.rename(preserved_dir)
        if copy_marker:
            shutil.copytree(
                extended_io_path(str(preserved_dir)), extended_io_path(str(replacement_dir)),
            )
        else:
            generator.create_task(replacement_dir.name, {"value": "replacement"}, exact_name=True)
        # An external producer may use different JSON formatting; a rejected
        # action must leave its bytes untouched as well as preserve its fields.
        info_path = replacement_dir / "task_info.json"
        info_path.write_text(json.dumps(json.loads(info_path.read_text(encoding="utf-8"))), encoding="utf-8")
        replacement_bytes.update(_task_file_contents(replacement_dir))

    def replace_around_operation(*args, **kwargs):
        if phase == "after_begin":
            result = original_method(*args, **kwargs)
            replace_task()
            return result
        replace_task()
        return original_method(*args, **kwargs)

    monkeypatch.setattr(manager, method_name, replace_around_operation)
    try:
        if operation == "rename":
            assert manager.rename_task("original", "renamed")[0] is False
        else:
            assert manager.delete_tasks(["original"]) == []
        assert replacement_dir.is_dir()
        assert _task_file_contents(replacement_dir) == replacement_bytes
        assert (preserved_dir / CONFIG_FILENAME).read_text(encoding="utf-8") == "value: original\n"
        other_path = tasks_root / ("original" if phase == "before_finish" else "renamed")
        assert not other_path.exists()
    finally:
        manager.shutdown()


@pytest.mark.parametrize("phase", ["after_begin", "before_finish"])
def test_rename_preserves_directory_claimed_by_another_operation(tmp_path, monkeypatch, phase):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(str(tasks_root))
    generator.create_task("original", {"value": "original"}, exact_name=True)
    manager = TaskManager(str(tasks_root), lazy_scan=False, owns_task_lifecycle=False)
    claimed_dir = tasks_root / ("original" if phase == "after_begin" else "renamed")
    method_name = "_begin_namespace_operation" if phase == "after_begin" else "_finish_namespace_operation"
    original_method = getattr(manager, method_name)
    claimed_bytes = []

    def change_owner():
        def update(info):
            info["_namespace_operation"]["token"] = "another-operation"
        info_io.update_task_metadata(str(claimed_dir), update)
        claimed_bytes.append((claimed_dir / "task_info.json").read_bytes())

    def change_operation_owner(*args, **kwargs):
        if phase == "after_begin":
            token = original_method(*args, **kwargs)
            change_owner()
            return token
        change_owner()
        return original_method(*args, **kwargs)

    monkeypatch.setattr(manager, method_name, change_operation_owner)
    try:
        assert manager.rename_task("original", "renamed")[0] is False
        assert claimed_dir.is_dir()
        assert (claimed_dir / "task_info.json").read_bytes() == claimed_bytes[0]
        other_path = tasks_root / ("renamed" if phase == "after_begin" else "original")
        assert not other_path.exists()
    finally:
        manager.shutdown()


@pytest.mark.parametrize("occupied", ["empty_directory", "new_task"])
def test_rename_rollback_preserves_reoccupied_original_path(tmp_path, monkeypatch, occupied):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(str(tasks_root))
    generator.create_task("original", {"value": "original"}, exact_name=True)
    manager = TaskManager(str(tasks_root), lazy_scan=False, owns_task_lifecycle=False)
    original_dir = tasks_root / "original"
    replacement_bytes = {}

    def occupy_original_then_fail(*args, **kwargs):
        if occupied == "empty_directory":
            original_dir.mkdir()
        else:
            generator.create_task("original", {"value": "new task"}, exact_name=True)
            replacement_bytes.update({
                path.name: path.read_bytes() for path in original_dir.iterdir() if path.is_file()
            })
        raise OSError("metadata commit failed")

    monkeypatch.setattr(manager, "_finish_namespace_operation", occupy_original_then_fail)
    try:
        ok, message = manager.rename_task("original", "renamed")
        assert original_dir.is_dir()
        assert {path.name: path.read_bytes() for path in original_dir.iterdir() if path.is_file()} == replacement_bytes
        assert (tasks_root / "renamed" / CONFIG_FILENAME).read_text(encoding="utf-8") == "value: original\n"
        assert ok is False and "rollback" in message.lower()
    finally:
        manager.shutdown()


def test_rename_metadata_failure_rolls_back_owned_directory(tmp_path, monkeypatch):
    tasks_root = tmp_path / "tasks"
    generator = TaskGenerator(str(tasks_root))
    task = generator.create_task("original", {"value": "original"}, exact_name=True)
    manager = TaskManager(str(tasks_root), lazy_scan=False, owns_task_lifecycle=False)
    original_bytes = (Path(task["dir"]) / "task_info.json").read_bytes()

    def fail_metadata_commit(*args, **kwargs):
        raise OSError("metadata commit failed")

    monkeypatch.setattr(manager, "_finish_namespace_operation", fail_metadata_commit)
    try:
        assert manager.rename_task("original", "renamed") == (False, "metadata commit failed")
        assert not (tasks_root / "renamed").exists()
        assert (Path(task["dir"]) / "task_info.json").read_bytes() == original_bytes
    finally:
        manager.shutdown()


def test_task_generator_rejects_symlinked_tasks_root_before_writing(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    linked_root = tmp_path / "linked-tasks"
    try:
        linked_root.symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError):
        pytest.skip("directory symlinks are unavailable")

    with pytest.raises(ValueError, match="must not be a symlink"):
        TaskGenerator(root_dir=str(linked_root))

    assert list(outside.iterdir()) == []


def test_script_info_replace_failure_preserves_previous_file(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script_info = workspace / SCRIPT_INFO_FILENAME
    original = '{"script_name": "old"}\n'
    script_info.write_text(original, encoding="utf-8")

    def fail_replace(_source, _destination):
        raise PermissionError("replace blocked")

    monkeypatch.setattr(info_io, "_replace_with_retry", fail_replace)

    with pytest.raises(PermissionError, match="replace blocked"):
        launcher._write_script_info(str(workspace), {"script_name": "new"})

    assert script_info.read_text(encoding="utf-8") == original
    assert list(workspace.glob(f".{SCRIPT_INFO_FILENAME}.*.tmp")) == []


def test_repeated_cli_shell_bootstrap_performs_no_workspace_writes(tmp_path, monkeypatch):
    project = str(tmp_path / "_pyruns_")
    root = launcher.bootstrap_shell_workspace(project)

    def unexpected_write(*args, **kwargs):
        pytest.fail(f"unexpected write on reopen: {args}")

    monkeypatch.setattr(os, "mkdir", unexpected_write)
    monkeypatch.setattr(os, "replace", unexpected_write)
    monkeypatch.setattr(os, "fsync", unexpected_write)
    assert launcher.bootstrap_shell_workspace(project) == root


def test_template_import_replace_failure_preserves_previous_file(tmp_path, monkeypatch):
    project_root = tmp_path / "_pyruns_"
    workspace = project_root / "train"
    workspace.mkdir(parents=True)
    marker = workspace / CONFIG_DEFAULT_FILENAME
    marker.write_text("old", encoding="utf-8")
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def record_fsync(fd):
        fsync_calls.append(fd)
        return real_fsync(fd)

    def fail_replace(source, destination):
        assert Path(source).parent == workspace
        assert Path(destination) == marker
        assert Path(source).read_text(encoding="utf-8") == "train"
        raise PermissionError("replace blocked")

    monkeypatch.setattr(launcher.os, "fsync", record_fsync)
    monkeypatch.setattr(launcher.os, "replace", fail_replace)

    with pytest.raises(PermissionError, match="replace blocked"):
        launcher._write_if_changed(str(marker), b"train")

    assert fsync_calls
    assert marker.read_text(encoding="utf-8") == "old"
    assert list(workspace.glob(f".{CONFIG_DEFAULT_FILENAME}.*.tmp")) == []


@pytest.mark.parametrize("metadata_kind", ["script_info", "template"])
def test_workspace_metadata_fsyncs_parent_after_atomic_replace(
    tmp_path,
    monkeypatch,
    metadata_kind,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    synced: list[str] = []

    monkeypatch.setattr(
        launcher,
        "_fsync_parent_directory",
        lambda path: synced.append(path),
    )

    if metadata_kind == "script_info":
        launcher._write_script_info(str(workspace), {"script_name": "train"})
        target = workspace / SCRIPT_INFO_FILENAME
        assert json.loads(target.read_text(encoding="utf-8"))["script_name"] == "train"
    else:
        target = workspace / CONFIG_DEFAULT_FILENAME
        launcher._write_if_changed(str(target), b"train")
        assert target.read_text(encoding="utf-8") == "train"

    assert len(synced) == 1
    assert Path(synced[0]) == target
