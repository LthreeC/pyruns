"""Independent Pyruns writers must keep each other's committed changes."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from pyruns._config import SETTINGS_FILENAME, TASK_INFO_FILENAME
from pyruns.utils import info_io, revision_file, settings
from pyruns.utils.revision_file import RevisionFile


_WRITER = """
import sys
import time
from pathlib import Path
from pyruns.utils import info_io, settings
from pyruns.utils.revision_file import RevisionFile

root, kind, key = sys.argv[1:]
ready = Path(root) / ("ready-" + key)
original = RevisionFile._publish
def publish(file, head, data):
    if not ready.exists():
        ready.touch()
        deadline = time.monotonic() + 8
        while len(list(Path(root).glob('ready-*'))) < 2:
            if time.monotonic() >= deadline:
                raise TimeoutError('concurrent writer never attempted publication')
            time.sleep(0.01)
    return original(file, head, data)
RevisionFile._publish = publish

if kind == 'settings':
    settings.save_setting_for_root(root, key, {'ui_port': 8234, 'conda_env': 'train'}[key])
elif kind == 'task':
    info_io.update_task_metadata(root, lambda current: current.update({key: 1234}))
else:
    from pyruns.core.task_manager import TaskManager
    manager = TaskManager(root, lazy_scan=None, owns_task_lifecycle=False)
    claim = manager._claim_gpu_devices({'dir': str(Path(root) / key)}, 1, (0, 1))
    print('reserved' if claim else 'busy')
"""


def _run_writers(root, kind, keys):
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", _WRITER, str(root), kind, key],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for key in keys
    ]
    output = []
    try:
        for process in processes:
            stdout, stderr = process.communicate(timeout=15)
            assert process.returncode == 0, stderr
            output.append(stdout.strip())
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
    return output


@pytest.mark.parametrize("kind", ["settings", "task"])
def test_independent_writers_merge_the_same_starting_revision(tmp_path, kind):
    if kind == "settings":
        path = tmp_path / SETTINGS_FILENAME
        path.write_text("log_level: DEBUG\n", encoding="utf-8")
        keys = ("ui_port", "conda_env")
        filename = path.name
    else:
        info_io.save_task_info(str(tmp_path), {"status": "running", "run_index": 1, "_attempt_id": "live"})
        keys = ("lease_until", "cancel_requested_at")
        filename = f".{TASK_INFO_FILENAME}"

    old_guard = tmp_path / f"{filename}.lock.guard"
    old_guard.write_bytes(b"legacy guard")
    _run_writers(tmp_path, kind, keys)
    assert old_guard.read_bytes() == b"legacy guard"
    assert not (tmp_path / f"{filename}.lock").exists()
    if kind == "settings":
        result = settings.read_settings(str(tmp_path))
        assert (result["ui_port"], result["conda_env"], result["log_level"]) == (8234, "train", "DEBUG")
    else:
        result = info_io.load_task_metadata(str(tmp_path), raise_error=True)
        assert (result["lease_until"], result["cancel_requested_at"], result["_attempt_id"]) == (1234, 1234, "live")


def test_two_processes_cannot_reserve_the_same_gpu_bundle(tmp_path):
    for name in ("first", "second"):
        info_io.save_task_info(str(tmp_path / name), {"name": name, "status": "queued"})
    assert sorted(_run_writers(tmp_path, "gpu", ("first", "second"))) == ["busy", "reserved"]
    assert not list(tmp_path.glob("*.lock*"))


def test_interrupted_writer_keeps_a_complete_settings_revision(tmp_path):
    root = str(tmp_path)
    path = tmp_path / SETTINGS_FILENAME
    path.write_text("log_level: DEBUG\n", encoding="utf-8")
    code = """
import os, sys
from pyruns.utils import info_io, settings

info_io._replace_with_retry = lambda *_: os._exit(43)
settings.save_setting_for_root(sys.argv[1], 'ui_port', 8234)
"""
    result = subprocess.run(
        [sys.executable, "-c", code, root], timeout=12, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 43, result.stderr
    assert path.read_text(encoding="utf-8") == "log_level: DEBUG\n"
    assert settings.read_settings(root)["ui_port"] == 8234
    settings.save_setting_for_root(root, "conda_env", "train")
    result = settings.read_settings(root)
    assert (result["ui_port"], result["conda_env"]) == (8234, "train")
    revisions = Path(str(path) + ".revisions")
    assert len(list(revisions.glob("current-*"))) == 1
    assert not list(revisions.glob("draft-*"))


def test_writer_retries_when_the_reference_is_newer_than_the_visible_task(tmp_path, monkeypatch):
    task_dir = str(tmp_path)
    info_io.save_task_info(task_dir, {"status": "running", "run_index": 1})
    path = tmp_path / TASK_INFO_FILENAME
    stale = path.read_bytes(), path.stat()
    info_io.update_task_metadata(task_dir, lambda current: current.update(cancel_requested_at="requested"))
    real_read = RevisionFile._read
    responses = iter([stale])

    def read(file, filename):
        if filename == str(path):
            observed = next(responses, None)
            if observed is not None:
                return observed
        return real_read(file, filename)

    monkeypatch.setattr(RevisionFile, "_read", read)
    info_io.update_task_metadata(task_dir, lambda current: current.update(lease_until=1234))
    result = info_io.load_task_metadata(task_dir, raise_error=True)
    assert (result["cancel_requested_at"], result["lease_until"]) == ("requested", 1234)


def test_rename_error_with_one_stale_listing_keeps_the_committed_draft(tmp_path, monkeypatch):
    task_dir = str(tmp_path)
    info_io.save_task_info(task_dir, {"status": "running", "run_index": 1})
    info_io.update_task_metadata(task_dir, lambda info: info.update(notes="initial"))
    move, read_head = revision_file._move_revision, RevisionFile._head
    stale_names: list[str] = []

    def delayed_move(source, target, *, replace=True):
        move(source, target, replace=replace)
        if not replace:
            stale_names.append(os.path.basename(source))
            raise FileNotFoundError(source)

    monkeypatch.setattr(revision_file, "_move_revision", delayed_move)
    monkeypatch.setattr(RevisionFile, "_head", lambda file: stale_names.pop() if stale_names else read_head(file))
    info_io.update_task_metadata(task_dir, lambda info: info["records"][0].update(value=1))

    assert info_io.load_task_metadata(task_dir)["records"] == [{"value": 1}]
    assert not list(Path(task_dir, f"{TASK_INFO_FILENAME}.revisions").glob("draft-*"))
