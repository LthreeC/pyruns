"""Shared-workspace readers must converge after a worker exits."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pyruns.core import task_manager as manager_module
from pyruns.core.task_generator import TaskGenerator
from pyruns.core.task_manager import TaskManager
from pyruns.utils.info_io import load_task_metadata, update_task_metadata
from pyruns.utils import run_result
from pyruns.utils.process_utils import get_process_create_time, hidden_subprocess_kwargs
from pyruns.utils.runner_device import local_runner_device, local_runner_host


@pytest.fixture
def shared_run(tmp_path, monkeypatch):
    monkeypatch.setattr(TaskManager, "_scheduler_loop", lambda self: None)
    tasks = tmp_path / "tasks"
    task = TaskGenerator(root_dir=str(tasks)).create_task("shared", {"value": 1})
    update_task_metadata(task["dir"], lambda info: info.update(
        status="running", run_index=1, run_statuses=["running"],
        start_times=["2026-11-14_00-00-00"], finish_times=[""],
        pids=[987654321], pid_create_times=[1000.0],
        runner_host="worker-host", runner_id="worker-host:987654320:token", runner_device=local_runner_device(),
        lease_until=time.time() - 60, _attempt_id="attempt-one",
        run_attempt_ids=["attempt-one"],
    ))
    readers = []

    def reader(host="observer-host", reconcile=True, *, watcher=False):
        manager = TaskManager(tasks_dir=str(tasks), lazy_scan=True,
                              owns_task_lifecycle=False, reconcile_unowned_running=reconcile,
                              read_only_refresh=watcher, watch_task_changes=watcher)
        manager.runner_host = host
        manager.scan_disk()
        readers.append(manager)
        return manager

    yield task["dir"], reader
    for manager in readers:
        manager.shutdown()


@pytest.mark.parametrize("initial_status", ["running", "queued"])
@pytest.mark.parametrize("final_status", ["completed", "cancelled", "failed"])
def test_active_reader_observes_completion_with_cached_attributes(
    shared_run, monkeypatch, initial_status, final_status,
):
    task_dir, reader = shared_run
    update_task_metadata(task_dir, lambda info: info.update(status=initial_status))
    manager = reader()
    old_stat = os.stat(os.path.join(task_dir, "task_info.json"))
    old_signature = manager._tasks_by_name["shared"]["_info_signature"]
    update_task_metadata(task_dir, lambda info: info.update(
        status=final_status, run_statuses=[final_status], finish_times=["2026-11-14_00-00-01"],
    ))
    monkeypatch.setattr(manager, "_probe_refresh_task", lambda *_args, **_kwargs: (
        old_stat, old_signature, False, None,
    ))
    monkeypatch.setattr(manager, "_stat_signature", lambda _stat: old_signature)

    assert manager.refresh_from_disk() is True
    assert manager.get_task("shared")["status"] == final_status
    assert reader("another-observer").get_task("shared")["status"] == final_status
    assert manager.active_task_count() == 0


def test_expired_local_cancellation_recovers_to_cancelled(shared_run, monkeypatch):
    task_dir, reader = shared_run
    update_task_metadata(task_dir, lambda info: info.update(cancel_requested_at="2026-11-14_00-00-01"))
    monkeypatch.setattr(manager_module, "process_identity_matches", lambda *_: False)

    manager = reader("worker-host")

    assert manager.get_task("shared")["status"] == "cancelled"
    assert load_task_metadata(task_dir)["run_statuses"] == ["cancelled"]
    assert reader().get_task("shared")["status"] == "cancelled"


@pytest.mark.parametrize("pids", [[], [987654321]], ids=["before-spawn", "after-child-exit"])
def test_mutable_refresh_keeps_a_live_local_runner_after_lease_expiry(shared_run, pids):
    task_dir, reader = shared_run
    update_task_metadata(task_dir, lambda info: info.update(
        runner_id=f"worker-host:{os.getpid()}:active", pids=pids,
    ))
    path = Path(task_dir, "task_info.json")
    before = path.read_bytes()

    assert reader("worker-host").get_task("shared")["status"] == "running"
    assert path.read_bytes() == before


def test_mutable_refresh_waits_when_an_interrupted_launch_has_no_child_pid(shared_run):
    task_dir, reader = shared_run
    update_task_metadata(task_dir, lambda info: info.update(pids=[], pid_create_times=[]))
    path = Path(task_dir, "task_info.json")
    before = path.read_bytes()

    assert reader("worker-host").get_task("shared")["status"] == "running"
    assert path.read_bytes() == before


@pytest.mark.parametrize("read_failure", ["permission", "transient"], ids=["unknown-start-time", "retry-reads-start-time"])
def test_process_inspection_failure_is_not_a_terminal_result(shared_run, monkeypatch, read_failure):
    task_dir, reader = shared_run
    if read_failure == "permission":
        update_task_metadata(task_dir, lambda info: info.update(pid_create_times=[None]))

        def may_not_inspect(pid):
            if pid == 987654321:
                raise PermissionError("cannot inspect this process")
            return False

        monkeypatch.setattr(manager_module, "pid_exists", may_not_inspect)
    else:
        monkeypatch.setattr(manager_module, "pid_exists", lambda pid: pid == 987654321)
        monkeypatch.setattr(manager_module, "process_identity_matches", lambda *_: False)
        monkeypatch.setattr(manager_module, "get_process_create_time", lambda _pid: 1000.0)
    path = Path(task_dir, "task_info.json")
    before = path.read_bytes()

    assert reader("worker-host").get_task("shared")["status"] == "running"
    assert path.read_bytes() == before


@pytest.mark.parametrize("cancelled", [False, True])
def test_local_watcher_publishes_orphan_after_real_process_exits(tmp_path, cancelled):
    tasks = tmp_path / "tasks"
    task = TaskGenerator(root_dir=str(tasks)).create_task("shared", {"value": 1})
    log = Path(task["dir"], "run_logs", "run1.log")
    log.parent.mkdir(exist_ok=True)
    host = local_runner_host()
    with log.open("wb") as output, subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read(); print('kept the original output')"],
        stdin=subprocess.PIPE, stdout=output, **hidden_subprocess_kwargs(),
    ) as child:
        watcher = None
        try:
            created = get_process_create_time(child.pid)
            assert created is not None
            update_task_metadata(task["dir"], lambda info: info.update(
                status="running", run_index=1, run_statuses=["running"], start_times=["2026-11-14_00-00-00"],
                pids=[child.pid], pid_create_times=[created], runner_host=host, runner_device=local_runner_device(),
                runner_id=f"{host}:987654321:old-runner", _attempt_id="local-attempt", lease_until=time.time() - 60,
                **({"cancel_requested_at": "2026-11-14_00-00-01"} if cancelled else {}),
            ))
            from pyruns.web.runtime import PyrunsRuntime

            watcher = PyrunsRuntime(str(tmp_path))
            watcher.detached_task_runs = True
            assert watcher.list_tasks().items[0]["status"] == "running"
            assert load_task_metadata(task["dir"])["status"] == "running"
            assert child.poll() is None

            child.communicate(timeout=4)
            assert child.returncode == 0
            # A normal read detects the lost process even without a connected task event stream.
            watcher.list_tasks(force_refresh=True)
            expected_status = "cancelled" if cancelled else "failed"
            deadline = time.monotonic() + 6
            while True:
                finished = load_task_metadata(task["dir"])
                if finished["status"] == expected_status:
                    break
                assert time.monotonic() < deadline, finished["status"]
                time.sleep(0.05)
            assert finished["run_statuses"] == [expected_status]
            assert finished["pids"] == [child.pid]
            assert finished["exit_codes"] == [None] and finished["finish_times"] == [""]
            assert log.read_bytes().splitlines() == [b"kept the original output"]
            peer = TaskManager(tasks_dir=str(tasks), lazy_scan=None, owns_task_lifecycle=False, read_only_refresh=True)
            try:
                peer.runner_host = "observer-host"
                peer.scan_disk()
                assert peer.get_task("shared")["status"] == expected_status
            finally:
                peer.shutdown()
        finally:
            if child.poll() is None:
                child.kill()
            if watcher is not None:
                watcher.shutdown()


@pytest.mark.parametrize("cause", [
    "foreign-host", "foreign-device", "live-runner", "unknown-pid", "unverified-live-pid", "current-lease",
])
def test_watcher_does_not_finalize_an_unverified_attempt(shared_run, cause):
    task_dir, reader = shared_run
    host = "observer-host" if cause == "foreign-host" else "worker-host"
    changes = {
        "foreign-host": {},
        "foreign-device": {"runner_device": "different-device"},
        "live-runner": {"runner_id": f"worker-host:{os.getpid()}:still-present"},
        "unknown-pid": {"pids": [], "pid_create_times": []},
        "unverified-live-pid": {"pids": [os.getpid()], "pid_create_times": [None]},
        "current-lease": {"lease_until": time.time() + 60},
    }[cause]
    update_task_metadata(task_dir, lambda info: info.update(changes))
    path = Path(task_dir, "task_info.json")
    before = path.read_bytes()

    manager = reader(host, watcher=True)
    manager._publish_next_local_recovery()

    assert manager.get_task("shared")["status"] == "running"
    assert path.read_bytes() == before


def test_watcher_can_recover_a_missing_child_pid_without_a_create_time(shared_run):
    task_dir, reader = shared_run
    update_task_metadata(task_dir, lambda info: info.update(pid_create_times=[None]))

    manager = reader("worker-host", watcher=True)
    manager._publish_next_local_recovery()

    assert load_task_metadata(task_dir)["status"] == "failed"


def test_watcher_rechecks_attempt_during_recovery_write(shared_run, monkeypatch):
    task_dir, reader = shared_run
    manager = reader("worker-host", watcher=True)
    path = Path(task_dir, "task_info.json")
    replacement = []

    def rerun_then_update(directory, updater, **kwargs):
        update_task_metadata(directory, lambda info: info.update(
            _attempt_id="replacement", run_attempt_ids=["replacement"], notes="new notes",
        ))
        replacement.append(path.read_bytes())
        return update_task_metadata(directory, updater, **kwargs)

    monkeypatch.setattr(manager_module, "update_task_metadata", rerun_then_update)
    manager._publish_next_local_recovery()

    assert replacement and path.read_bytes() == replacement[0]
    assert load_task_metadata(task_dir)["status"] == "running"


def test_watcher_does_not_treat_a_reused_child_pid_as_the_old_run(shared_run):
    task_dir, reader = shared_run
    update_task_metadata(task_dir, lambda info: info.update(pids=[os.getpid()]))
    manager = reader("worker-host", watcher=True)

    manager._publish_next_local_recovery()

    assert load_task_metadata(task_dir)["status"] == "failed"


def _finished_result(info, status="completed"):
    return {
        "run_index": info["run_index"], "runner_id": info["runner_id"],
        "attempt_id": info.get("_attempt_id", ""), "status": status,
        "start_time": "2026-11-14_00-00-00", "finish_time": "2026-11-14_00-00-01",
        "pid": 987654321, "pid_create_time": 1000.0,
        "duration_seconds": 1.0, "exit_code": 0 if status == "completed" else -15,
    }


def test_watcher_prefers_a_worker_result_that_appears_after_discovery(shared_run):
    task_dir, reader = shared_run
    manager = reader("worker-host", watcher=True)
    run_result.write_run_result(task_dir, _finished_result(load_task_metadata(task_dir)))

    manager._publish_next_local_recovery()

    finished = load_task_metadata(task_dir)
    assert finished["status"] == "completed" and finished["exit_codes"] == [0]
    assert finished["finish_times"] == ["2026-11-14_00-00-01"]


def test_watcher_publishes_an_existing_local_result_while_runner_finishes(shared_run):
    task_dir, reader = shared_run
    update_task_metadata(task_dir, lambda info: info.update(
        runner_id=f"worker-host:{os.getpid()}:finalizing", lease_until=time.time() + 60,
    ))
    run_result.write_run_result(task_dir, _finished_result(load_task_metadata(task_dir)))

    peer = reader(watcher=True)
    peer._publish_next_local_recovery()
    assert peer.get_task("shared")["status"] == "completed"
    assert load_task_metadata(task_dir)["status"] == "running"

    owner = reader("worker-host", watcher=True)
    owner._publish_next_local_recovery()
    finished = load_task_metadata(task_dir)
    assert finished["status"] == "completed" and finished["exit_codes"] == [0]
    assert finished["finish_times"] == ["2026-11-14_00-00-01"]


def test_watcher_retries_a_temporarily_unwritable_recovery(shared_run, monkeypatch):
    task_dir, reader = shared_run
    manager = reader("worker-host", watcher=True)

    def temporarily_unwritable(*_args, **_kwargs):
        raise TimeoutError("shared disk busy")

    with monkeypatch.context() as patch:
        patch.setattr(manager_module, "update_task_metadata", temporarily_unwritable)
        manager._publish_next_local_recovery()
        assert load_task_metadata(task_dir)["status"] == "running"

    manager._publish_next_local_recovery()
    assert manager.get_task("shared")["status"] == load_task_metadata(task_dir)["status"] == "failed"


@pytest.mark.parametrize("status", ["completed", "cancelled", "failed"])
def test_remote_reader_replays_result_without_local_pid_checks(shared_run, monkeypatch, status):
    task_dir, reader = shared_run
    update_task_metadata(task_dir, lambda info: info.update(
        lease_until=time.time() + 60, _gpu_assignment={"gpu_ids": [0]}, _scheduled_env={"CUDA_VISIBLE_DEVICES": "0"},
    ))
    run_result.write_run_result(task_dir, _finished_result(load_task_metadata(task_dir), status))
    monkeypatch.setattr(manager_module, "process_identity_matches", lambda *_: pytest.fail("remote PID probe"))
    monkeypatch.setattr(manager_module, "is_pid_running", lambda *_: pytest.fail("remote PID probe"))

    manager = reader(reconcile=False)

    assert manager.get_task("shared")["status"] == status
    current = load_task_metadata(task_dir)
    assert current["run_statuses"] == [status]
    assert current["exit_codes"] == [0 if status == "completed" else -15]
    assert current["durations"] == [1.0]
    assert "runner_id" not in current
    assert "_gpu_assignment" not in current
    assert "_scheduled_env" not in current
    assert reader("second-host").get_task("shared")["status"] == status


def test_result_replay_obeys_durable_cancel_request(shared_run):
    task_dir, reader = shared_run
    run_result.write_run_result(task_dir, _finished_result(load_task_metadata(task_dir)))
    update_task_metadata(task_dir, lambda info: info.update(cancel_requested_at="2026-11-14_00-00-01"))
    assert reader().get_task("shared")["status"] == "cancelled"


@pytest.mark.parametrize("change", ["attempt", "runner", "run_index"])
def test_stale_result_cannot_finalize_a_new_execution(shared_run, change):
    task_dir, reader = shared_run
    run_result.write_run_result(task_dir, _finished_result(load_task_metadata(task_dir)))
    updates = {
        "attempt": {"_attempt_id": "attempt-two", "run_attempt_ids": ["attempt-two"]},
        "runner": {"runner_id": "new-runner"},
        "run_index": {"run_index": 2, "run_statuses": ["completed", "running"]},
    }
    update_task_metadata(task_dir, lambda info: info.update(updates[change]))
    assert reader().get_task("shared")["status"] == "running"


def test_replay_rechecks_attempt_under_lock(shared_run, monkeypatch):
    task_dir, _reader = shared_run
    before = load_task_metadata(task_dir)
    run_result.write_run_result(task_dir, _finished_result(before))
    original_update = run_result.update_task_metadata

    def replace_before_lock(task_dir, updater, **kwargs):
        original_update(task_dir, lambda info: info.update(_attempt_id="replacement", notes="new notes"))
        return original_update(task_dir, updater, **kwargs)

    monkeypatch.setattr(run_result, "update_task_metadata", replace_before_lock)
    current, recovered = run_result.recover_run_result(task_dir, before)
    assert recovered is False
    assert current["status"] == "running"
    assert current["_attempt_id"] == "replacement"
    assert current["notes"] == "new notes"


def test_failed_result_replay_keeps_shared_status_then_retries(shared_run, monkeypatch):
    task_dir, reader = shared_run
    run_result.write_run_result(task_dir, _finished_result(load_task_metadata(task_dir)))
    original_update = run_result.update_task_metadata

    def busy_metadata(*_args, **_kwargs):
        raise TimeoutError("metadata busy")

    monkeypatch.setattr(run_result, "update_task_metadata", busy_metadata)
    manager = reader()
    assert manager.get_task("shared")["status"] == load_task_metadata(task_dir)["status"] == "running"
    assert "metadata busy" in manager.get_task("shared")["_load_error"]

    monkeypatch.setattr(run_result, "update_task_metadata", original_update)
    assert manager.refresh_from_disk() is True
    assert manager.get_task("shared")["status"] == "completed"
    assert manager.get_task("shared")["_load_error"] == ""


@pytest.mark.skipif(os.name == "nt", reason="POSIX shared filesystem locking")
def test_posix_reader_recovers_abandoned_peer_metadata_lock(shared_run):
    import hashlib
    import sys
    from pathlib import Path

    task_dir, reader = shared_run
    peer_domain = hashlib.blake2b(
        "\0".join((os.name, sys.platform, "worker-host", "")).encode(), digest_size=16,
    ).hexdigest()
    run_result.write_run_result(task_dir, _finished_result(load_task_metadata(task_dir)))
    Path(task_dir, ".task_info.json.lock").write_text(f"123 1 worker-host 1 guard-v2:{peer_domain}")
    assert reader().get_task("shared")["status"] == "completed"
