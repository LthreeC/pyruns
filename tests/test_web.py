import json
import http.client
import http.cookiejar
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlencode
from unittest.mock import MagicMock, patch

import pytest
import psutil
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from pyruns import __version__
from pyruns._config import (
    CONFIG_DEFAULT_FILENAME,
    CONFIG_FILENAME,
    DEFAULT_TASK_SUMMARY_SEARCH_TEXT_CHARS,
    ENV_KEY_CLI_TERMINAL_RUNTIME,
    ENV_KEY_ROOT,
    ENV_KEY_RUN_ATTEMPT_ID,
    ENV_KEY_RUN_INDEX,
    SCRIPT_INFO_FILENAME,
    SHELL_CONFIG_FILENAME,
    SHELL_WORKSPACE_NAME,
    TASKS_DIR,
    TASK_INFO_FILENAME,
    TASK_KIND_CONFIG,
    TASK_KIND_SHELL,
    WORKSPACE_KIND_SCRIPT,
    WORKSPACE_KIND_SHELL,
)
from pyruns.core.executor import _build_command, _prepare_env, _resolve_python_runtime
from pyruns.core.task_manager import TaskManager, active_task_run_index
from pyruns.utils.runner_device import local_runner_device
from pyruns.utils.config_utils import save_yaml
from pyruns.utils.events import log_emitter
from pyruns.utils.info_io import get_log_entries, load_task_info, save_task_info, update_task_info
from pyruns.utils.process_utils import get_process_create_time, hidden_subprocess_kwargs
from pyruns.web.app import create_app as _create_app
from pyruns.web.runtime import (
    PyrunsRuntime,
    TaskEnvConflictError,
    TaskGpuQueueConflictError,
    TaskNotesConflictError,
    parse_global_env_text,
)

WEB_APP = Path(__file__).resolve().parents[1] / "pyruns" / "web" / "app.py"


@pytest.fixture
def log_stream_idle(monkeypatch):
    """Signal after the log tailer has applied a read and waits for more work."""
    import asyncio
    from pyruns.web import app as app_mod

    idle = threading.Event()
    original_wait = asyncio.wait_for

    async def wait_for(awaitable, timeout):
        task = asyncio.current_task()
        if (timeout == app_mod.LOG_STREAM_TAIL_INTERVAL_SEC
                and task.get_coro().__name__ == "tail_log_file"):
            asyncio.get_running_loop().call_soon(idle.set)
        return await original_wait(awaitable, timeout)

    monkeypatch.setattr(asyncio, "wait_for", wait_for)
    return idle


def _receive_stream_data(websocket):
    """Existing assertions consume log data; health frames are checked separately."""
    while True:
        message = websocket.receive_json()
        if message.get("task_name") and message.get("type") in {"ready", "heartbeat"}:
            continue
        return message


def _watch_log_stream_initialization(runtime: PyrunsRuntime) -> threading.Event:
    """Signal when this runtime finishes the stream's initial metadata read."""
    initialized = threading.Event()
    original_get_logs = runtime.get_task_logs

    def tracked_get_logs(*args, **kwargs):
        payload = original_get_logs(*args, **kwargs)
        if kwargs.get("tail_lines") == 0:
            initialized.set()
        return payload

    runtime.get_task_logs = tracked_get_logs
    return initialized


class _TestClientScope:
    """Normalize the client address omitted by older Starlette TestClients."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in {"http", "websocket"} and scope.get("client") is None:
            scope = {**scope, "client": ("testclient", 50000)}
        await self.app(scope, receive, send)


def create_app(runtime=None, **kwargs):
    """Create an app with the ASGI test-client bypass enabled explicitly."""

    kwargs.setdefault("allow_test_client_bypass", True)
    app = _create_app(runtime, **kwargs)
    app.add_middleware(_TestClientScope)
    return app


def test_web_package_lazy_exports_public_api():
    import pyruns.web as web
    from pyruns.web.app import create_app, main
    from pyruns.web.runtime import PyrunsRuntime

    assert web.PyrunsRuntime is PyrunsRuntime
    assert web.create_app is create_app
    assert web.main is main
    with pytest.raises(AttributeError):
        web.not_a_public_export


def test_web_app_version_matches_package_version():
    app = create_app(_RouteRuntime())

    assert app.version == __version__


def test_browser_workspace_greeting_defers_template_scan(tmp_path, monkeypatch):
    runtime = PyrunsRuntime(str(tmp_path))
    calls = []
    monkeypatch.setattr(runtime, "list_templates", lambda: calls.append(1) or [{"value": "old", "label": "Old"}])
    try:
        client = TestClient(create_app(runtime))
        assert client.get("/api/workspace", headers={"X-Pyruns-Include-Templates": "false"}).json()["templates"] == []
        assert not calls
        assert client.get("/api/workspace").json()["templates"][0]["value"] == "old"
        assert calls == [1]
    finally:
        runtime.shutdown()


def test_system_info_exposes_instance_and_disables_updates_without_coordinator(monkeypatch):
    from pyruns.web import self_update

    monkeypatch.delenv(self_update.UI_UPDATE_RESULT_ENV, raising=False)
    client = TestClient(create_app(_RouteRuntime()))

    info = client.get("/api/system/info")
    check = client.get("/api/system/update/check")
    update = client.post("/api/system/update")
    restart = client.post("/api/system/restart")

    assert info.status_code == 200
    assert info.json()["version"] == __version__
    assert info.json()["instance_id"]
    assert info.json()["update_supported"] is False
    assert info.json()["restart_supported"] is False
    assert info.json()["update_state"] == "unavailable"
    assert info.json()["installed_version"] == __version__
    assert info.json()["restart_required"] is False
    assert info.json()["last_update"] is None
    assert check.status_code == 503
    assert update.status_code == 503
    assert restart.status_code == 503


def test_system_update_check_reports_latest_pypi_version(monkeypatch):
    from pyruns.web.self_update import UiUpdateCoordinator, check_latest_version

    monkeypatch.setattr(
        "pyruns.web.app.check_latest_version",
        lambda current: {
            "current_version": current,
            "latest_version": "0.4.0",
            "update_available": True,
        },
    )
    coordinator = UiUpdateCoordinator(lambda: None)
    client = TestClient(create_app(_RouteRuntime(), update_coordinator=coordinator))

    response = client.get("/api/system/update/check")

    assert response.status_code == 200
    assert response.json() == {
        "current_version": __version__,
        "latest_version": "0.4.0",
        "update_available": True,
    }

    def fail_check(*_args, **_kwargs):
        raise http.client.IncompleteRead(b'{"info":')

    monkeypatch.setattr("pyruns.web.app.check_latest_version", check_latest_version)
    monkeypatch.setattr("pyruns.web.self_update.urllib.request.urlopen", fail_check)
    failed = client.get("/api/system/update/check")
    assert failed.status_code == 503
    assert "Check the network and try again" in failed.json()["detail"]


def test_blocked_update_check_does_not_block_manual_restart(monkeypatch):
    from pyruns.web import self_update

    runtime = _RouteRuntime({"active_task_count": 0})
    coordinator = self_update.UiUpdateCoordinator(lambda: None, current_version=__version__)
    release = threading.Event()

    def blocked_version(fallback):
        assert release.wait(5)
        return fallback, None

    monkeypatch.setattr(self_update, "selected_release", blocked_version)
    monkeypatch.setattr(self_update, "SHARED_UPGRADE_PROBE_TIMEOUT_SECONDS", 0.1)
    client = TestClient(create_app(runtime, update_coordinator=coordinator))
    try:
        response = client.get("/api/system/update/check")
        assert response.status_code == 503 and "timed out" in response.json()["detail"]
        repeated = client.get("/api/system/update/check")
        assert repeated.status_code == 503 and "in progress" in repeated.json()["detail"]
        assert client.post("/api/system/restart").status_code == 202
    finally:
        release.set()
        coordinator.close()


def test_system_update_requires_idle_runtime_then_gates_task_starts():
    from pyruns.web.self_update import UiUpdateCoordinator

    shutdowns = []
    runtime = _RouteRuntime(
        {
            "active_task_count": 0,
            "start_task": {"name": "alpha", "status": "running"},
        }
    )
    coordinator = UiUpdateCoordinator(lambda: shutdowns.append("shutdown"))
    client = TestClient(create_app(runtime, update_coordinator=coordinator))
    target_version = __version__

    response = client.post(
        "/api/system/update",
        json={"target_version": target_version},
    )
    start = client.post("/api/tasks/alpha/run")
    info = client.get("/api/system/info")

    assert response.status_code == 202
    assert response.json()["state"] == "restarting"
    assert shutdowns == ["shutdown"]
    assert start.status_code == 503
    assert "new tasks are disabled" in start.json()["detail"]
    assert info.json()["update_supported"] is True
    assert info.json()["update_state"] == "restarting"
    assert coordinator.handoff()["target_version"] == target_version


@pytest.mark.parametrize("installed", ["0.3.0", "0.4.0"])
def test_system_restart_is_available_with_or_without_new_files(monkeypatch, installed):
    from pyruns.web.self_update import UiUpdateCoordinator

    shutdowns = []
    runtime = _RouteRuntime({"active_task_count": 0})
    coordinator = UiUpdateCoordinator(
        lambda: shutdowns.append("shutdown"),
        current_version="0.3.0",
    )
    monkeypatch.setattr("pyruns.web.self_update.selected_release", lambda _fallback: (installed, None))
    coordinator.refresh_installed_version()
    client = TestClient(create_app(runtime, update_coordinator=coordinator))

    info = client.get("/api/system/info")

    assert info.status_code == 200
    assert info.json()["version"] == __version__
    assert info.json()["installed_version"] == installed
    assert info.json()["restart_supported"] is True
    assert info.json()["restart_required"] is (installed != "0.3.0")
    assert info.json()["update_state"] == ("restart_required" if installed != "0.3.0" else "idle")
    assert coordinator.requested is False
    assert shutdowns == []

    response = client.post("/api/system/restart")

    assert response.status_code == 202
    assert response.json()["state"] == "restarting"
    assert response.json()["operation"] == "restart"
    assert response.json()["target_version"] == ""
    assert coordinator.requested is True
    assert shutdowns == ["shutdown"]


def test_system_update_check_offers_visible_shared_release_without_pypi(tmp_path, monkeypatch):
    from pyruns.web.self_update import UiUpdateCoordinator

    runtime = _RouteRuntime({"active_task_count": 0})
    coordinator = UiUpdateCoordinator(
        lambda: None, current_version=__version__,
    )
    monkeypatch.setattr(coordinator, "_start_retry_monitor", lambda: None)
    monkeypatch.setattr("pyruns.web.self_update.selected_release", lambda _fallback: ("1.0.0", None))
    monkeypatch.setattr("pyruns.web.app.check_latest_version", lambda _version: pytest.fail("PyPI is unnecessary"))
    client = TestClient(create_app(runtime, update_coordinator=coordinator))
    try:
        assert client.get("/api/system/update/check").json() == {
            "current_version": __version__, "latest_version": "1.0.0", "update_available": True, "operation": "restart",
        }
        response = client.post("/api/system/update", json={"target_version": "1.0.0"})
        assert response.status_code == 202
        assert response.json()["operation"] == "restart"
        assert set(coordinator.handoff()) == {"operation", "target_version"}
    finally:
        coordinator.close()


@pytest.mark.parametrize("target,operation", [("1.0.0", "restart"), ("2.0.0", "upgrade")])
def test_explicit_update_runs_without_shared_writer(tmp_path, monkeypatch, target, operation):
    from pyruns.web import self_update

    shutdowns = []
    coordinator = self_update.UiUpdateCoordinator(
        lambda: shutdowns.append(True), current_version=__version__,
    )
    monkeypatch.setattr(self_update, "selected_release", lambda _: ("1.0.0", tmp_path / "release"))
    client = TestClient(create_app(_RouteRuntime({"active_task_count": 0}), update_coordinator=coordinator))

    response = client.post("/api/system/update", json={"target_version": target})
    assert response.status_code == 202
    assert response.json()["operation"] == operation
    assert shutdowns == [True]
    assert set(coordinator.handoff()) == {"operation", "target_version"}


def test_system_update_gates_generator_task_creation():
    from pyruns.web.self_update import UiUpdateCoordinator

    runtime = _RouteRuntime({"active_task_count": 0})
    coordinator = UiUpdateCoordinator(lambda: None)
    client = TestClient(create_app(runtime, update_coordinator=coordinator))

    assert client.post("/api/system/update").status_code == 202
    response = client.post(
        "/api/generator/create",
        json={"name_prefix": "blocked", "mode": "yaml", "yaml_text": "x: 1"},
    )

    assert response.status_code == 503
    assert "new tasks are disabled" in response.json()["detail"]


@pytest.mark.parametrize("operation", ["update", "restart"])
def test_system_update_refuses_active_tasks_then_accepts_idle_retry(monkeypatch, operation):
    from pyruns.web.self_update import UiUpdateCoordinator

    shutdowns = []
    runtime = _RouteRuntime({"active_task_count": 2})
    coordinator = UiUpdateCoordinator(
        lambda: shutdowns.append("shutdown"), current_version="0.3.0"
    )
    monkeypatch.setattr("pyruns.web.self_update.selected_release", lambda _fallback: ("0.4.0", None))
    client = TestClient(create_app(runtime, update_coordinator=coordinator))

    response = client.post(f"/api/system/{operation}")

    assert response.status_code == 409
    assert "2 queued or running tasks" in response.json()["detail"]
    assert "then retry" in response.json()["detail"]
    assert coordinator.requested is False
    assert shutdowns == []

    runtime.results["active_task_count"] = 0
    assert client.get("/api/system/info").status_code == 200
    assert coordinator.requested is False
    assert shutdowns == []

    retry = client.post(f"/api/system/{operation}")
    assert retry.status_code == 202
    assert coordinator.requested is True
    assert shutdowns == ["shutdown"]


@pytest.mark.parametrize("operation", ["update", "restart"])
def test_system_operation_can_wait_and_cancel_without_gating_work(tmp_path, monkeypatch, operation):
    from pyruns.web import self_update

    shutdowns = []
    runtime = _RouteRuntime({
        "active_task_count": 2,
        "start_task": {"name": "alpha", "status": "queued"},
    })
    coordinator = self_update.UiUpdateCoordinator(
        lambda: shutdowns.append("shutdown"), current_version="0.3.0",
    )
    monkeypatch.setattr("pyruns.web.self_update.selected_release", lambda _fallback: ("0.3.1", None))
    monkeypatch.setattr(coordinator, "_start_retry_monitor", lambda: None)
    monkeypatch.setattr(self_update, "SCHEDULED_OPERATION_RETRY_SECONDS", 0)

    try:
        client = TestClient(create_app(runtime, update_coordinator=coordinator))
        path = f"/api/system/{operation}"
        payload = {"defer_if_busy": True}
        if operation == "update":
            payload["target_version"] = "0.4.0"
        first = client.post(path, json=payload)
        assert first.status_code == 202
        assert first.json()["state"] == "waiting"
        scheduled = first.json()["scheduled_operation"]
        assert client.get("/api/system/info").json()["scheduled_operation"] == scheduled
        assert client.post(path, json=payload).json()["scheduled_operation"] == scheduled
        assert client.post("/api/tasks/alpha/run").status_code == 200
        coordinator._retry_scheduled_operation()
        assert shutdowns == []

        cancel_path = "/api/system/update/pending"
        assert client.delete(f"{cancel_path}/{'f' * 32}").status_code == 409
        assert client.delete(f"{cancel_path}/{scheduled['id']}").status_code == 200
        runtime.results["active_task_count"] = 0
        coordinator._retry_scheduled_operation()
        assert shutdowns == []

        runtime.results["active_task_count"] = 2
        next_request = client.post(path, json=payload).json()["scheduled_operation"]
        assert next_request["id"] != scheduled["id"]
        runtime.results["active_task_count"] = 0
        coordinator._retry_scheduled_operation()
        coordinator._retry_scheduled_operation()
        assert coordinator.state == "restarting"
        assert shutdowns == ["shutdown"]
        assert client.delete(f"{cancel_path}/{next_request['id']}").status_code == 409
    finally:
        coordinator.close()


def test_runtime_restart_count_distinguishes_task_ownership(tmp_path, monkeypatch):
    from pyruns.utils import runner_device

    monkeypatch.setattr(runner_device, "local_runner_device", lambda: "test-device")
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    try:
        host = runtime.task_manager.runner_host
        independent_owner = {
            "runner_host": host,
            "runner_device": "test-device",
            "runner_id": f"{host}:{os.getpid() + 1}:cli",
        }
        other_host = f"other-{host}"
        for name, status, owner in (
            ("remote", "running", {"runner_host": other_host}),
            ("remote-queue", "queued", {"runner_host": other_host}),
            ("independent", "running", independent_owner),
            ("local-queue", "queued", independent_owner),
            ("same-process", "running", {**independent_owner, "runner_id": f"{host}:{os.getpid()}:another-manager"}),
            ("legacy", "running", {"runner_host": host}),
            ("pending", "pending", {}),
        ):
            _add_task(workspace, name, status=status)
            update_task_info(
                str(workspace / TASKS_DIR / name),
                lambda info: info.update(owner, lease_until=time.time() + 60),
            )

        assert runtime.strict_active_task_count() == 4
        assert runtime.strict_restart_active_task_count() == 3
        assert runtime.task_manager.active_task_count() == 6
        assert load_task_info(str(workspace / TASKS_DIR / "remote"))["status"] == "running"
    finally:
        runtime.shutdown()


def test_runtime_active_task_count_refreshes_all_owned_managers(tmp_path):
    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    _add_task(workspace_a, "running", status="running")
    _add_task(workspace_a, "pending")
    _add_task(workspace_b, "queued", status="queued")
    runtime = _build_runtime(workspace_a, owns_task_lifecycle=False)
    try:
        assert runtime.active_task_count() == 1
        manager_a = runtime.task_manager
        runtime.reload(str(workspace_b))
        assert runtime.active_task_count() == 2
        manager_b = runtime.task_manager

        with (
            patch.object(TaskManager, "_payload_signature", wraps=TaskManager._payload_signature) as probe,
            patch.object(TaskManager, "_snapshot_task_for_api", wraps=TaskManager._snapshot_task_for_api) as snapshot,
        ):
            assert runtime.active_task_count() == 2
            update_task_info(str(workspace_a / TASKS_DIR / "running"),
                             lambda info: info.update(status="completed"))
            update_task_info(str(workspace_a / TASKS_DIR / "pending"),
                             lambda info: info.update(status="queued"))
            update_task_info(str(workspace_b / TASKS_DIR / "queued"),
                             lambda info: info.update(status="completed"))
            _add_task(workspace_b, "external", status="queued")
            assert runtime.active_task_count() == 2
            probe.assert_not_called()
            snapshot.assert_not_called()
        assert manager_a.get_task("running")["status"] == "completed"
        assert manager_a.get_task("pending")["status"] == "queued"
        assert manager_b.get_task("queued")["status"] == "completed"
        assert manager_b.get_task("external")["config"]["lr"] == 0.01
        assert runtime.strict_active_task_count() == 2

        for workspace, name in ((workspace_a, "pending"), (workspace_b, "external")):
            update_task_info(str(workspace / TASKS_DIR / name),
                             lambda info: info.update(status="completed"))
        assert runtime.active_task_count() == 0
        manager_b.is_processing = True
        assert runtime.active_task_count() == 1
        assert runtime.strict_active_task_count() == 0
        manager_b.is_processing = False

        (workspace_b / TASKS_DIR / "external" / TASK_INFO_FILENAME).write_text("{broken", encoding="utf-8")
        with pytest.raises(RuntimeError, match="JSONDecodeError"):
            runtime.strict_active_task_count()
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("operation", ["update", "restart"])
@pytest.mark.parametrize("status", ["queued", "running"])
def test_system_update_reports_busy_during_active_metadata_writes(tmp_path, monkeypatch, operation, status):
    from pyruns.web.self_update import UiUpdateCoordinator

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "active", status=status)
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    shutdowns = []
    coordinator = UiUpdateCoordinator(lambda: shutdowns.append(True), current_version="0.3.0")
    monkeypatch.setattr("pyruns.web.self_update.selected_release", lambda _fallback: ("0.4.0", None))
    try:
        runtime.ensure_tasks_loaded()
        manager = runtime.task_manager
        probe = manager._probe_refresh_task

        def probe_then_heartbeat(task, **kwargs):
            result = probe(task, **kwargs)
            update_task_info(task["dir"], lambda info: info.update(lease_heartbeat=time.time()))
            return result

        monkeypatch.setattr(manager, "_probe_refresh_task", probe_then_heartbeat)
        client = TestClient(create_app(runtime, update_coordinator=coordinator))
        response = client.post(f"/api/system/{operation}")

        assert response.status_code == 409, response.text
        assert "queued or running task" in response.json()["detail"]
        assert coordinator.requested is False
        assert shutdowns == []
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("next_status,expected_response", [("completed", 202), ("running", 409)])
def test_system_update_rechecks_metadata_that_changes_during_idle_check(
    tmp_path, monkeypatch, next_status, expected_response,
):
    from pyruns.core import task_manager as task_manager_module
    from pyruns.web.self_update import UiUpdateCoordinator

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "changing", status="completed")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    shutdowns = []
    coordinator = UiUpdateCoordinator(lambda: shutdowns.append(True))
    try:
        runtime.ensure_tasks_loaded()
        original_load = task_manager_module.load_task_metadata
        reads = 0

        def load_then_replace(task_dir, **kwargs):
            nonlocal reads
            info = original_load(task_dir, **kwargs)
            reads += 1
            if reads == 1:
                update_task_info(task_dir, lambda current: current.update(status=next_status, notes="changed"))
            return info

        monkeypatch.setattr(task_manager_module, "load_task_metadata", load_then_replace)
        client = TestClient(create_app(runtime, update_coordinator=coordinator))
        response = client.post("/api/system/update")

        assert response.status_code == expected_response, response.text
        assert reads >= 2
        assert coordinator.requested is (next_status == "completed")
        assert shutdowns == ([True] if next_status == "completed" else [])
    finally:
        runtime.shutdown()


def test_system_update_bounds_idle_check_retries_and_explains_conflict(tmp_path, monkeypatch):
    from pyruns.core import task_manager as task_manager_module
    from pyruns.web.self_update import UiUpdateCoordinator

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "changing", status="completed")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    shutdowns = []
    coordinator = UiUpdateCoordinator(lambda: shutdowns.append(True))
    try:
        runtime.ensure_tasks_loaded()
        original_load = task_manager_module.load_task_metadata
        reads = 0

        def load_then_replace(task_dir, **kwargs):
            nonlocal reads
            info = original_load(task_dir, **kwargs)
            reads += 1
            update_task_info(task_dir, lambda current: current.update(notes=f"changed-{reads}"))
            return info

        monkeypatch.setattr(task_manager_module, "load_task_metadata", load_then_replace)
        client = TestClient(create_app(runtime, update_coordinator=coordinator))
        response = client.post("/api/system/update")

        assert response.status_code == 503
        assert reads == 3
        detail = response.json()["detail"]
        assert workspace.as_posix() in detail.replace("\\", "/")
        assert "TaskStateConflict" in detail
        assert "changing" in detail
        assert coordinator.requested is False
        assert shutdowns == []
    finally:
        runtime.shutdown()


def test_system_update_explains_unreadable_workspace_without_allowing_update(tmp_path):
    from pyruns.web.self_update import UiUpdateCoordinator

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "broken", status="completed")
    task_dir = workspace / TASKS_DIR / "broken"
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    shutdowns = []
    coordinator = UiUpdateCoordinator(lambda: shutdowns.append(True))
    try:
        runtime.ensure_tasks_loaded()
        (task_dir / TASK_INFO_FILENAME).write_text("{broken", encoding="utf-8")
        client = TestClient(create_app(runtime, update_coordinator=coordinator))
        response = client.post("/api/system/update")

        assert response.status_code == 503
        detail = response.json()["detail"]
        assert workspace.as_posix() in detail.replace("\\", "/")
        assert "JSONDecodeError" in detail
        assert coordinator.requested is False
        assert shutdowns == []
    finally:
        runtime.shutdown()


def test_web_app_does_not_launch_server_when_imported_as_multiprocessing_main():
    """Windows process-spawn imports use __mp_main__ and must not start uvicorn."""

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy; runpy.run_module('pyruns.web.app', run_name='__mp_main__')",
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "RuntimeWarning" not in output


def _make_workspace(root: Path, name: str) -> Path:
    workspace = root / "_pyruns_" / name
    workspace.mkdir(parents=True, exist_ok=True)
    script_path = root / f"{name}.py"
    script_path.write_text("print('hello')\n", encoding="utf-8")
    (workspace / "script_info.json").write_text(
        json.dumps(
            {
                "script_name": name,
                "script_path": str(script_path),
                "workspace_kind": WORKSPACE_KIND_SCRIPT,
            }
        ),
        encoding="utf-8",
    )
    (workspace / "config_default.yaml").write_text("lr: 0.01\n", encoding="utf-8")
    (workspace / TASKS_DIR).mkdir(exist_ok=True)
    return workspace


def _add_task(workspace: Path, name: str, status: str = "pending", log_text: str = "") -> None:
    task_dir = workspace / TASKS_DIR / name
    task_dir.mkdir(parents=True, exist_ok=True)
    start_times = ["2026-03-17_12-00-00"] if status == "running" else []
    pids = [__import__("os").getpid()] if status == "running" else []
    save_task_info(
        str(task_dir),
        {
            "name": name,
            "status": status,
            "progress": 1.0 if status == "completed" else 0.0,
            "created_at": "2026-03-17_12-00-00",
            "task_kind": TASK_KIND_CONFIG,
            "config_file": CONFIG_FILENAME,
            "start_times": start_times,
            "finish_times": [],
            "pids": pids,
            "records": [],
            "tracks": [],
        },
    )
    save_yaml(str(task_dir / CONFIG_FILENAME), {"lr": 0.01, "model": "tiny"})
    log_dir = task_dir / "run_logs"
    log_dir.mkdir(exist_ok=True)
    if log_text:
        (log_dir / "run1.log").write_text(log_text, encoding="utf-8")


def _build_runtime(
    workspace: Path,
    *,
    owns_task_lifecycle: bool = True,
) -> PyrunsRuntime:
    def mark_existing_running_tasks_owned(tasks_dir: str, manager: TaskManager) -> None:
        for task_dir in Path(tasks_dir).iterdir():
            if not task_dir.is_dir():
                continue
            info_path = task_dir / TASK_INFO_FILENAME
            if not info_path.exists():
                continue
            info = json.loads(info_path.read_text(encoding="utf-8"))
            if info.get("status") != "running":
                continue

            def _apply(task_info, manager=manager):
                task_info["runner_id"] = manager.runner_id
                task_info["runner_host"] = manager.runner_host
                task_info["lease_heartbeat"] = time.time()
                task_info["lease_until"] = time.time() + 60

            update_task_info(str(task_dir), _apply)

    def make_task_manager(tasks_dir: str) -> TaskManager:
        with patch.object(TaskManager, "_scheduler_loop", lambda self: None):
            manager = TaskManager(
                tasks_dir=tasks_dir,
                lazy_scan=None,
                owns_task_lifecycle=owns_task_lifecycle,
            )
            if owns_task_lifecycle:
                mark_existing_running_tasks_owned(tasks_dir, manager)
            manager.scan_disk()
            return manager

    return PyrunsRuntime(root_dir=str(workspace), task_manager_factory=make_task_manager)


def _unavailable_conda_envs(refresh=True):
    return {
        "available": False,
        "executable": "conda",
        "envs": [],
        "error": "",
    }


def test_workspace_binding_rejects_stale_tab_reads_writes_and_streams(tmp_path):
    first = _make_workspace(tmp_path, "实验 100%")
    second = _make_workspace(tmp_path, "second")
    for workspace in (first, second):
        _add_task(workspace, "same-name")
    runtime = _build_runtime(first, owns_task_lifecycle=False)
    app = create_app(runtime)
    try:
        with TestClient(app) as old_tab, TestClient(app) as other_tab:
            root = old_tab.get("/api/workspace").json()["run_root"]
            old_tab.headers["X-Pyruns-Workspace"] = quote(root, safe="")
            assert old_tab.get("/api/tasks/same-name").status_code == 200
            switched = other_tab.post("/api/workspace/run-root", json={"path": str(second)})
            assert switched.status_code == 200
            operations = [
                ("PATCH", "/api/tasks/same-name/notes", {"notes": "wrong workspace", "expected_notes": ""}),
                ("POST", "/api/tasks/same-name/run", None),
                ("POST", "/api/tasks/export/csv", {"task_names": ["same-name"]}),
                ("POST", "/api/workspace/run-root", {"path": str(first)}),
                ("GET", "/api/tasks/same-name", None),
                ("GET", "/api/tasks?query=same", None),
                ("GET", "/api/runtime", None),
                ("GET", "/api/launcher/scripts", None),
            ]
            for method, path, payload in operations:
                response = old_tab.request(method, path, json=payload)
                assert response.status_code == 409, (path, response.text)
                assert response.json()["code"] == "workspace_changed"

            stream = old_tab.get("/api/tasks?query=same&stream=true")
            events = [json.loads(line) for line in stream.text.splitlines()]
            assert events[-1]["type"] == "error"
            assert events[-1]["status"] == 409
            assert events[-1]["code"] == "workspace_changed"
            for path in ("/api/tasks/events", "/api/tasks/same-name/logs/stream"):
                with old_tab.websocket_connect(path + "?" + urlencode({"expected_workspace": root})) as socket:
                    with pytest.raises(WebSocketDisconnect) as exc:
                        socket.receive_json()
                    assert exc.value.code == 4409

            # Bootstrap can discover the new root without replaying the edit.
            refreshed = old_tab.get("/api/workspace").json()
            assert refreshed["run_root"] == switched.json()["run_root"]
            old_tab.headers["X-Pyruns-Workspace"] = quote(refreshed["run_root"], safe="")
            assert old_tab.get("/api/tasks/same-name").status_code == 200
            # A valid switch may return the new workspace inside the same lock.
            assert old_tab.post("/api/workspace/run-root", json={"path": str(first)}).status_code == 200
            for workspace in (first, second):
                info = load_task_info(str(workspace / TASKS_DIR / "same-name"))
                assert not info.get("notes")
                assert info["status"] == "pending"
    finally:
        runtime.shutdown()


def test_workspace_binding_is_checked_after_waiting_for_operation_lock(tmp_path, monkeypatch):
    first = _make_workspace(tmp_path, "first")
    second = _make_workspace(tmp_path, "second")
    for workspace in (first, second):
        _add_task(workspace, "same-name")
    runtime = _build_runtime(first, owns_task_lifecycle=False)
    entered = threading.Event()
    original_update = runtime.update_task_notes

    def update(*args, **kwargs):
        entered.set()
        return original_update(*args, **kwargs)

    monkeypatch.setattr(runtime, "update_task_notes", update)
    responses = []
    errors = []
    try:
        with TestClient(create_app(runtime)) as client:
            def edit():
                try:
                    responses.append(client.patch(
                        "/api/tasks/same-name/notes",
                        headers={"X-Pyruns-Workspace": quote(str(first), safe="")},
                        json={"notes": "stale edit", "expected_notes": ""},
                    ))
                except BaseException as exc:
                    errors.append(exc)

            writer = threading.Thread(target=edit)
            try:
                with runtime._workspace_lock:
                    writer.start()
                    assert entered.wait(5)
                    runtime.change_run_root(str(second))
            finally:
                if writer.ident is not None:
                    writer.join(5)
            assert not writer.is_alive()
            assert not errors
            assert responses[0].status_code == 409
            assert responses[0].json()["code"] == "workspace_changed"
            assert not load_task_info(str(second / TASKS_DIR / "same-name")).get("notes")
    finally:
        runtime.shutdown()


class _RouteRuntime:
    def __init__(self, results=None):
        self.results = results or {}
        self.settings = {"ui_port": 8099}

    def __getattr__(self, name):
        def call(*args, **kwargs):
            result = self.results.get(name, {"ok": True})
            if isinstance(result, BaseException):
                raise result
            if callable(result):
                return result(*args, **kwargs)
            return result

        return call


def test_monitor_log_positions_sample_current_runs_without_refreshing_task_lists(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from pyruns.web import app as web_app

    workspace = _make_workspace(tmp_path, "observe")
    _add_task(workspace, "writer", status="running", log_text="older run")
    _add_task(workspace, "finished", status="completed", log_text="finished output")
    task_dir = workspace / TASKS_DIR / "writer"
    log = task_dir / "run_logs" / "run2.log"
    log.write_bytes(b"saved output")
    update_task_info(str(task_dir), lambda info: info.update(run_index=2))
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    inspected = []
    entered = threading.Event()
    release = threading.Event()
    stat_log = web_app.stat_task_run_log

    def tracked(task_dir, run_index):
        inspected.append((Path(task_dir).name, run_index))
        entered.set()
        assert release.wait(4), "the task list waited on the log sampler"
        return stat_log(task_dir, run_index)

    monkeypatch.setattr(web_app, "stat_task_run_log", tracked)
    client = TestClient(create_app(runtime))
    names = {"task_names": ["writer", "finished", "missing", "writer"]}

    def positions():
        response = client.post("/api/monitor/log-positions", json=names)
        assert response.status_code == 200, response.text
        return response.json()["items"]

    try:
        with client, ThreadPoolExecutor(max_workers=2) as pool:
            assert positions() == []  # An unopened Monitor does not load the task registry.
            assert client.get("/api/tasks?summary=true&compact=true&include_logs=true").status_code == 200
            assert not inspected
            future = pool.submit(positions)
            try:
                assert entered.wait(2)
                assert client.get("/api/tasks?summary=true&compact=true&include_logs=true&refresh=false").status_code == 200
                # A second tab uses the cache while the first is waiting on disk.
                assert pool.submit(positions).result(timeout=2) == []
                assert inspected == [("writer", 2)]
            finally:
                release.set()
            first, = future.result(timeout=4)
            assert first == {
                "name": "writer", "run_index": 2, "identity": first["identity"], "size": len(b"saved output"),
                "revision": first["revision"],
                "modified_at_ms": log.stat().st_mtime_ns // 1_000_000,
            }
            assert first["identity"]
            assert first["revision"]
            assert positions() == [first]
            assert inspected == [("writer", 2)]

            monkeypatch.setattr(web_app, "MONITOR_LOG_SAMPLE_TTL_SEC", 0)
            with log.open("ab") as handle:
                handle.write(b" appended")
            appended, = positions()
            assert appended["revision"] != first["revision"]
            assert appended == {**first, "size": len(b"saved output appended"), "revision": appended["revision"],
                                "modified_at_ms": log.stat().st_mtime_ns // 1_000_000}
            assert inspected == [("writer", 2), ("writer", 2)]
            too_many = {"task_names": ["writer"] * (web_app.MAX_MONITOR_LOG_POSITIONS + 1)}
            assert client.post("/api/monitor/log-positions", json=too_many).status_code == 400
    finally:
        runtime.shutdown()


def test_monitor_log_positions_prioritizes_visible_rows_and_rotates_others(monkeypatch):
    import asyncio

    from pyruns.web import app as web_app

    sources = {str(index): (str(index), 1) for index in range(6)}
    inspected = []

    def position(key):
        inspected.append(key[0])
        return {"identity": key[0], "size": 10, "modified_at_ms": 1}

    monkeypatch.setattr(web_app, "_monitor_log_position", position)
    monkeypatch.setattr(web_app, "MONITOR_LOG_SAMPLE_SIZE", 4)
    monkeypatch.setattr(web_app, "MONITOR_LOG_PRIORITY_SIZE", 2)
    monkeypatch.setattr(web_app, "MONITOR_LOG_SAMPLE_TTL_SEC", 0)

    async def sample():
        sampler = web_app._MonitorLogPositions()
        first = await sampler.read(sources)
        assert {item["name"] for item in first} == {"0", "1", "2", "3"}
        assert sorted(inspected) == ["0", "1", "2", "3"]
        inspected.clear()
        second = await sampler.read(sources)
        assert {item["name"] for item in second} == set(sources)
        assert sorted(inspected) == ["0", "1", "4", "5"]

    asyncio.run(sample())


def test_local_server_rejects_cross_origin_and_dns_rebinding_requests():
    client = TestClient(create_app(_RouteRuntime()))

    allowed = client.get(
        "/api/workspace",
        headers={"Origin": "http://testserver", "Host": "testserver"},
    )
    cross_origin = client.post(
        "/api/workspace/shell",
        headers={"Origin": "https://attacker.example", "Host": "testserver"},
    )
    rebound = client.get(
        "/api/workspace",
        headers={"Origin": "http://attacker.example", "Host": "attacker.example"},
    )
    malformed_host = client.get(
        "/api/workspace",
        headers={"Host": "127.0.0.1/attacker"},
    )
    preflight = client.options(
        "/api/workspace/shell",
        headers={
            "Origin": "https://attacker.example",
            "Host": "testserver",
            "Access-Control-Request-Method": "POST",
        },
    )

    assert allowed.status_code == 200
    assert cross_origin.status_code == 403
    assert rebound.status_code == 403
    assert malformed_host.status_code == 403
    assert preflight.status_code == 403
    assert "access-control-allow-origin" not in cross_origin.headers
    for response in (allowed, cross_origin, rebound, malformed_host, preflight):
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "no-referrer"


def test_local_api_requires_random_session_token_outside_test_bypass():
    app = create_app(
        _RouteRuntime(),
        access_token="correct-horse-battery-staple",
        allow_test_client_bypass=False,
    )
    client = TestClient(app)

    unauthenticated = client.get("/api/workspace")
    wrong_token = client.get("/launcher?token=wrong", follow_redirects=False)
    bootstrap = client.get(
        "/launcher?token=correct-horse-battery-staple",
        follow_redirects=False,
    )
    authenticated = client.get("/api/workspace")

    assert unauthenticated.status_code == 401
    assert unauthenticated.headers["www-authenticate"] == "PyrunsToken"
    assert wrong_token.status_code == 401
    assert bootstrap.status_code == 303
    assert bootstrap.headers["location"] == "/launcher"
    assert "HttpOnly" in bootstrap.headers["set-cookie"]
    assert "SameSite=strict" in bootstrap.headers["set-cookie"]
    assert authenticated.status_code == 200
    assert "token=" not in str(authenticated.url)


def test_session_recovery_keeps_one_browser_session_across_ui_restarts(tmp_path):
    state_path = tmp_path / "session.json"
    nonce = "1" * 32
    original_scope = "host\nport\noriginal-workspace"
    first = _create_app(
        _RouteRuntime({"get_workspace_info": {"instance": "first"}}),
        access_token="first-token",
        session_cookie_nonce=nonce,
        session_state_path=str(state_path),
        session_scope_value=original_scope,
        allow_test_client_bypass=False,
    )
    first_client = TestClient(first, base_url="http://127.0.0.1")
    bootstrap = first_client.get(
        "/?token=first-token",
        follow_redirects=False,
    )
    assert bootstrap.status_code == 303
    persistent_token = first.state.session_recovery.cookie_token
    assert persistent_token
    assert persistent_token != "first-token"
    assert first_client.cookies.get(first.state.session_cookie_name) == persistent_token
    assert "Max-Age=34560000" in bootstrap.headers["set-cookie"]

    second = _create_app(
        _RouteRuntime({"get_workspace_info": {"instance": "second"}}),
        access_token="second-token",
        session_cookie_nonce=nonce,
        session_state_path=str(state_path),
        session_scope_value=original_scope,
        allow_test_client_bypass=False,
    )
    second_client = TestClient(second, base_url="http://127.0.0.1")
    second_client.cookies.update(first_client.cookies)

    recovered = second_client.get("/api/workspace")
    assert recovered.status_code == 200
    assert recovered.json() == {"instance": "second"}
    assert second_client.cookies.get(second.state.session_cookie_name) == persistent_token
    assert "Max-Age=34560000" in recovered.headers["set-cookie"]

    third = _create_app(
        _RouteRuntime({"get_workspace_info": {"instance": "third"}}),
        access_token="third-token",
        session_cookie_nonce=nonce,
        session_state_path=str(state_path),
        session_scope_value=original_scope,
        allow_test_client_bypass=False,
    )
    third_client = TestClient(third, base_url="http://127.0.0.1")
    third_client.cookies.update(first_client.cookies)
    assert third_client.get("/api/workspace").json() == {"instance": "third"}
    assert third_client.cookies.get(third.state.session_cookie_name) == persistent_token
    assert third_client.get(
        "/?token=first-token",
        follow_redirects=False,
    ).status_code == 401

    explicit_recovery = TestClient(second, base_url="http://127.0.0.1")
    explicit_recovery.cookies.update(first_client.cookies)
    recovered = explicit_recovery.post(
        "/session/recover",
        headers={"Origin": "http://127.0.0.1"},
    )
    assert recovered.status_code == 200
    assert recovered.json() == {"ok": True}
    assert explicit_recovery.cookies.get(second.state.session_cookie_name) == persistent_token

    state_path.unlink()
    still_authenticated = second_client.get("/api/workspace")
    assert still_authenticated.status_code == 200
    assert still_authenticated.json() == {"instance": "second"}

    forged = TestClient(second, base_url="http://127.0.0.1")
    forged.cookies.set(second.state.session_cookie_name, "forged-token")
    assert forged.post(
        "/session/recover",
        headers={"Origin": "http://127.0.0.1"},
    ).status_code == 401
    assert forged.post(
        "/session/recover",
        headers={
            "Origin": "https://attacker.example",
            "Sec-Fetch-Site": "cross-site",
        },
    ).status_code == 403


def test_parallel_ui_instances_keep_independent_http_sessions():
    first_token = "first-instance-bootstrap-secret"
    second_token = "second-instance-bootstrap-secret"
    first_app = create_app(
        _RouteRuntime({"get_workspace_info": {"instance": "first"}}),
        access_token=first_token,
        allow_test_client_bypass=False,
    )
    second_app = create_app(
        _RouteRuntime({"get_workspace_info": {"instance": "second"}}),
        access_token=second_token,
        allow_test_client_bypass=False,
    )
    first_name = first_app.state.session_cookie_name
    second_name = second_app.state.session_cookie_name

    assert first_name != second_name
    assert re.fullmatch(r"pyruns_session_[0-9a-f]{32}", first_name)
    assert re.fullmatch(r"pyruns_session_[0-9a-f]{32}", second_name)
    assert first_token not in first_name
    assert second_token not in second_name

    first_client = TestClient(first_app)
    second_client = TestClient(second_app)
    assert first_client.get(f"/?token={first_token}", follow_redirects=False).status_code == 303
    assert second_client.get(f"/?token={second_token}", follow_redirects=False).status_code == 303
    first_cookie = first_client.cookies.get(first_name)
    second_cookie = second_client.cookies.get(second_name)
    shared_cookie = f"{first_name}={first_cookie}; {second_name}={second_cookie}"

    assert first_cookie == first_token
    assert second_cookie == second_token
    assert first_client.get(
        "/api/workspace",
        headers={"Cookie": f"{second_name}={second_cookie}"},
    ).status_code == 401
    assert second_client.get(
        "/api/workspace",
        headers={"Cookie": f"{first_name}={first_cookie}"},
    ).status_code == 401
    assert first_client.get(
        "/api/workspace",
        headers={"Cookie": shared_cookie},
    ).json() == {"instance": "first"}
    assert second_client.get(
        "/api/workspace",
        headers={"Cookie": shared_cookie},
    ).json() == {"instance": "second"}


def test_explicit_ui_instance_ignores_inherited_reload_cookie_nonce(monkeypatch):
    inherited_nonce = "a" * 32
    monkeypatch.setenv("PYRUNS_UI_COOKIE_NONCE", inherited_nonce)

    app = create_app(
        _RouteRuntime(),
        access_token="explicit-token",
        allow_test_client_bypass=False,
    )

    assert app.state.session_cookie_name != f"pyruns_session_{inherited_nonce}"


def test_parallel_ui_instances_keep_independent_websocket_sessions():
    class EventManager:
        def on_change(self, _callback):
            return None

        def off_change(self, _callback):
            return None

    class EventRuntime(_RouteRuntime):
        def __init__(self):
            super().__init__()
            self.event_manager = EventManager()

        def get_task_event_stream_context(self):
            return "workspace", self.event_manager

        def workspace_stream_is_current(self, root, manager):
            return root == "workspace" and manager is self.event_manager

        def release_task_event_stream_context(self, _root, _manager):
            return None

    first_token = "first-websocket-secret"
    second_token = "second-websocket-secret"
    first_app = create_app(
        EventRuntime(),
        access_token=first_token,
        allow_test_client_bypass=False,
    )
    second_app = create_app(
        EventRuntime(),
        access_token=second_token,
        allow_test_client_bypass=False,
    )
    first_name = first_app.state.session_cookie_name
    second_name = second_app.state.session_cookie_name
    first_client = TestClient(first_app)
    second_client = TestClient(second_app)
    assert first_client.get(f"/?token={first_token}", follow_redirects=False).status_code == 303
    assert second_client.get(f"/?token={second_token}", follow_redirects=False).status_code == 303
    first_cookie = first_client.cookies.get(first_name)
    second_cookie = second_client.cookies.get(second_name)
    shared_cookie = f"{first_name}={first_cookie}; {second_name}={second_cookie}"

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with first_client.websocket_connect(
            "/api/tasks/events",
            headers={"Cookie": f"{second_name}={second_cookie}"},
        ):
            pass
    assert exc_info.value.code == 4401

    with first_client.websocket_connect(
        "/api/tasks/events",
        headers={"Cookie": shared_cookie},
    ) as websocket:
        assert _receive_stream_data(websocket) == {"type": "ready", "revision": 0}
    with second_client.websocket_connect(
        "/api/tasks/events",
        headers={"Cookie": shared_cookie},
    ) as websocket:
        assert _receive_stream_data(websocket) == {"type": "ready", "revision": 0}


def test_unicode_ui_token_is_rejected_without_server_error():
    app = create_app(
        _RouteRuntime(),
        access_token="ascii-token",
        allow_test_client_bypass=False,
    )
    client = TestClient(app)

    rejected = client.get(
        "/launcher",
        params={"token": chr(233)},
        follow_redirects=False,
    )
    accepted = client.get(
        "/launcher?token=ascii-token",
        follow_redirects=False,
    )

    assert rejected.status_code == 401
    assert rejected.json() == {"detail": "Invalid UI access token"}
    assert accepted.status_code == 303


def test_local_websocket_requires_session_token_outside_test_bypass():
    app = create_app(
        _RouteRuntime(),
        access_token="websocket-secret",
        allow_test_client_bypass=False,
    )
    client = TestClient(app)

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/api/tasks/events"):
            pass

    assert exc_info.value.code == 4401


def test_forwarded_testclient_headers_cannot_bypass_http_authentication():
    client = TestClient(
        _create_app(_RouteRuntime(), access_token="http-secret")
    )

    response = client.get(
        "/api/workspace",
        headers={
            "Host": "127.0.0.1:8099",
            "X-Forwarded-For": "testclient",
            "X-Forwarded-Host": "testserver",
        },
    )

    assert response.status_code == 401


def test_forwarded_testclient_headers_cannot_bypass_websocket_authentication():
    client = TestClient(
        _create_app(_RouteRuntime(), access_token="websocket-secret")
    )

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            "/api/tasks/events",
            headers={
                "Host": "127.0.0.1:8099",
                "X-Forwarded-For": "testclient",
                "X-Forwarded-Host": "testserver",
            },
        ):
            pass

    assert exc_info.value.code == 4401


def test_api_rejects_oversized_and_unbounded_requests(monkeypatch):
    from pyruns.web import app as web_app

    monkeypatch.setattr(web_app, "MAX_API_REQUEST_BYTES", 64)
    client = TestClient(create_app(_RouteRuntime()))

    oversized = client.post(
        "/api/workspace/run-root",
        content=json.dumps({"path": "x" * 100}),
        headers={"Content-Type": "application/json"},
    )

    assert oversized.status_code == 413
    assert "64 bytes" in oversized.json()["detail"]


def test_api_rejects_unknown_fields_and_resource_limit_overrides(monkeypatch):
    from pyruns.web import app as web_app

    monkeypatch.setattr(web_app, "MAX_TASK_BATCH_ITEMS", 1)
    monkeypatch.setattr(web_app, "MAX_ENVIRONMENT_ITEMS", 1)
    client = TestClient(create_app(_RouteRuntime()))

    unknown = client.post("/api/workspace/run-root", json={"path": ".", "typo": True})
    too_many_workers = client.post(
        "/api/tasks/batch/run",
        json={"task_names": ["alpha"], "max_workers": 33},
    )
    unbounded_page = client.get("/api/tasks", params={"limit": 0})
    oversized_batch = client.post(
        "/api/tasks/batch/delete",
        json={"task_names": ["alpha", "beta"]},
    )
    oversized_env = client.patch(
        "/api/tasks/alpha/env",
        json={"env": {"A": "1", "B": "2"}, "expected_env": {}},
    )
    oversized_expected_env = client.patch(
        "/api/tasks/alpha/env",
        json={"env": {}, "expected_env": {"A": "1", "B": "2"}},
    )

    assert unknown.status_code == 422
    assert too_many_workers.status_code == 422
    assert unbounded_page.status_code == 422
    assert oversized_batch.status_code == 400
    assert oversized_env.status_code == 400
    assert oversized_expected_env.status_code == 400


@pytest.mark.parametrize(
    "endpoint",
    ["/api/tasks/alpha/logs/stream", "/api/tasks/events"],
    ids=["task-log", "task-events"],
)
def test_websocket_rejects_cross_origin_browser_clients(endpoint):
    client = TestClient(create_app(_RouteRuntime()))

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            endpoint,
            headers={"Origin": "https://attacker.example", "Host": "testserver"},
        ):
            pass

    assert exc_info.value.code == 4403


def test_task_event_websocket_pushes_invalidations_and_releases_watch(tmp_path):
    workspace = _make_workspace(tmp_path, "events")
    _add_task(workspace, "alpha")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    try:
        with client.websocket_connect("/api/tasks/events") as websocket:
            ready = _receive_stream_data(websocket)
            assert ready == {"type": "ready", "revision": 0}
            assert runtime.task_manager.has_reactive_watchers() is True

            runtime.task_manager.trigger_update()
            changed = _receive_stream_data(websocket)
            assert changed == {"type": "changed", "revision": 1}

        assert runtime.task_manager.has_reactive_watchers() is False
    finally:
        runtime.shutdown()


def test_task_event_websocket_coalesces_changes_before_loop_dispatch(tmp_path):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    workspace = _make_workspace(tmp_path, "event-burst")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    original_send = WebSocket.send_json
    loops = []
    blocked = threading.Event()
    release = threading.Event()

    async def send_json(self, data, mode="text"):
        if data.get("type") == "ready":
            loops.append(asyncio.get_running_loop())
        await original_send(self, data, mode=mode)

    def block_loop():
        blocked.set()
        assert release.wait(3)

    try:
        with patch.object(WebSocket, "send_json", send_json):
            with client.websocket_connect("/api/tasks/events") as websocket:
                assert _receive_stream_data(websocket) == {"type": "ready", "revision": 0}
                loop = loops[0]
                with patch.object(loop, "call_soon_threadsafe", side_effect=RuntimeError("loop unavailable")):
                    runtime.task_manager.trigger_update()
                loop.call_soon_threadsafe(block_loop)
                try:
                    assert blocked.wait(3)
                    with patch.object(loop, "call_soon_threadsafe", wraps=loop.call_soon_threadsafe) as dispatch:
                        def emit_burst(_):
                            for _ in range(2500):
                                runtime.task_manager.trigger_update()

                        with ThreadPoolExecutor(max_workers=4) as pool:
                            list(pool.map(emit_burst, range(4)))
                        assert dispatch.call_count == 1
                finally:
                    release.set()
                assert _receive_stream_data(websocket) == {"type": "changed", "revision": 1}
                runtime.task_manager.trigger_update()
                assert _receive_stream_data(websocket) == {"type": "changed", "revision": 2}
        assert runtime.task_manager.has_reactive_watchers() is False
    finally:
        release.set()
        runtime.shutdown()


def test_task_event_websocket_ignores_close_after_client_disconnect(tmp_path):
    workspace = _make_workspace(tmp_path, "events-disconnect")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    try:
        with patch.object(WebSocket, "close", side_effect=WebSocketDisconnect(1006)):
            with client.websocket_connect("/api/tasks/events") as websocket:
                assert _receive_stream_data(websocket)["type"] == "ready"
        assert runtime.task_manager.has_reactive_watchers() is False
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("operation", ["acquire", "check", "release", "abandon_acquire"])
def test_task_event_websocket_slow_context_does_not_block_http(tmp_path, monkeypatch, operation):
    from concurrent.futures import ThreadPoolExecutor

    runtime = _build_runtime(_make_workspace(tmp_path, "events"))
    entered, release, close = (threading.Event() for _ in range(3))
    method = {
        "acquire": "get_task_event_stream_context",
        "abandon_acquire": "get_task_event_stream_context",
        "check": "workspace_stream_is_current",
        "release": "release_task_event_stream_context",
    }[operation]
    original = getattr(runtime, method)
    released = []
    cleanup_done = threading.Event()

    def slow_context(*args, **kwargs):
        context = original(*args, **kwargs) if operation == "abandon_acquire" else None
        entered.set()
        assert release.wait(10)
        return context if operation == "abandon_acquire" else original(*args, **kwargs)

    monkeypatch.setattr(runtime, method, slow_context)
    original_release = runtime.release_task_event_stream_context

    def release_context(*args):
        released.append(args)
        original_release(*args)
        cleanup_done.set()

    monkeypatch.setattr(runtime, "release_task_event_stream_context", release_context)
    with TestClient(create_app(runtime)) as client:
        def subscribe():
            with client.websocket_connect("/api/tasks/events") as websocket:
                if operation == "abandon_acquire":
                    return  # Disconnect before the background lookup returns.
                assert _receive_stream_data(websocket)["type"] == "ready"
                if operation == "check":
                    runtime.task_manager.trigger_update()
                    assert _receive_stream_data(websocket)["type"] == "changed"
                if operation != "release":
                    assert close.wait(10)

        with ThreadPoolExecutor(max_workers=2) as workers:
            subscribed = workers.submit(subscribe)
            try:
                assert entered.wait(5)
                response = workers.submit(client.get, "/api/system/info").result(timeout=2)
                assert response.status_code == 200
                assert not release.is_set()
            finally:
                release.set()
                close.set()
            subscribed.result(timeout=5)
        # Older Starlette clients return from close before the ASGI handler
        # finishes; observe resource release instead of the client thread.
        assert cleanup_done.wait(5)
        assert not runtime.task_manager.has_reactive_watchers()
        assert len(released) == 1


@pytest.mark.parametrize("cancel_at", ["acquire", "acquire_switch", "send", "release"])
def test_task_event_websocket_cancellation_releases_watch_once(tmp_path, monkeypatch, cancel_at):
    import asyncio

    runtime = _build_runtime(_make_workspace(tmp_path, "events"))
    other_workspace = _make_workspace(tmp_path, "other")
    manager = runtime.task_manager
    initial_observers = tuple(manager._observers)
    app = create_app(runtime)
    endpoint = next(route.endpoint for route in app.routes if route.path == "/api/tasks/events")
    entered, release = threading.Event(), threading.Event()
    release_calls = []
    original_acquire = runtime.get_task_event_stream_context
    original_release = runtime.release_task_event_stream_context

    def acquire():
        context = original_acquire()
        if cancel_at.startswith("acquire"):
            entered.set()
            assert release.wait(10)
        return context

    def release_context(*args):
        if cancel_at == "release":
            entered.set()
            assert release.wait(10)
        release_calls.append(args)
        original_release(*args)

    monkeypatch.setattr(runtime, "get_task_event_stream_context", acquire)
    monkeypatch.setattr(runtime, "release_task_event_stream_context", release_context)

    async def exercise():
        ready = asyncio.Event()
        disconnect = asyncio.Event()
        scope = {"type": "websocket", "path": "/api/tasks/events", "headers": [(b"host", b"testserver")],
                 "client": ("testclient", 50000), "server": ("testserver", 80), "scheme": "ws"}
        connected = False

        async def receive():
            nonlocal connected
            if not connected:
                connected = True
                return {"type": "websocket.connect"}
            await disconnect.wait()
            return {"type": "websocket.disconnect", "code": 1000}

        async def send(message):
            if message["type"] == "websocket.send":
                ready.set()
                if cancel_at == "send":
                    await asyncio.Event().wait()

        handler = asyncio.create_task(endpoint(WebSocket(scope, receive, send)))
        try:
            if cancel_at.startswith("acquire"):
                assert await asyncio.to_thread(entered.wait, 5)
                if cancel_at == "acquire_switch":
                    await asyncio.to_thread(runtime.change_run_root, str(other_workspace))
            else:
                await asyncio.wait_for(ready.wait(), timeout=5)
                if cancel_at == "release":
                    disconnect.set()
                    assert await asyncio.to_thread(entered.wait, 5)
            handler.cancel()
            await asyncio.sleep(0)
            handler.cancel()
        finally:
            release.set()
            disconnect.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(handler, timeout=5)
        assert len(release_calls) == 1
        assert release_calls[0][1] is manager
        assert not manager.has_reactive_watchers()
        if cancel_at == "acquire_switch":
            assert manager not in runtime._task_managers.values()
            assert manager._shutdown_event.is_set()
            assert not manager._observers
        else:
            assert tuple(manager._observers) == initial_observers
        assert not [task for task in asyncio.all_tasks() if task is not asyncio.current_task() and not task.done()]

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        runtime.shutdown()


@pytest.mark.parametrize("before_subscription", [False, True])
def test_task_event_websocket_closes_when_workspace_changes(tmp_path, monkeypatch, before_subscription):
    from concurrent.futures import ThreadPoolExecutor
    from pyruns.web import app as app_mod

    workspace_a = _make_workspace(tmp_path, "event-a")
    workspace_b = _make_workspace(tmp_path, "event-b")
    _add_task(workspace_a, "alpha")
    runtime = _build_runtime(workspace_a)
    client = TestClient(create_app(runtime))
    monkeypatch.setattr(app_mod, "TASK_EVENT_HEARTBEAT_SEC", 60)

    try:
        for target in (workspace_b, workspace_a, workspace_b):
            old_manager = runtime.task_manager
            if before_subscription:
                register = old_manager.on_change

                def change_before_subscribing(callback):
                    runtime.change_run_root(str(target))
                    register(callback)

                monkeypatch.setattr(old_manager, "on_change", change_before_subscribing)

            with ThreadPoolExecutor(max_workers=1) as worker:
                with client.websocket_connect("/api/tasks/events") as websocket:
                    if not before_subscription:
                        assert _receive_stream_data(websocket)["type"] == "ready"
                        runtime.change_run_root(str(target))
                    closed = worker.submit(websocket.receive_json)
                    try:
                        with pytest.raises(WebSocketDisconnect) as exc_info:
                            closed.result(timeout=2)
                        assert exc_info.value.code == 4409
                    finally:
                        # Keep a failing regression bounded even with a long heartbeat.
                        if not closed.done():
                            old_manager.trigger_update()
                            try:
                                closed.result(timeout=5)
                            except WebSocketDisconnect:
                                pass
            assert old_manager._shutdown_event.wait(2)
            assert old_manager.has_reactive_watchers() is False
            assert old_manager not in runtime._task_managers.values()
            assert not old_manager._observers
            assert len(runtime._task_managers) <= 1
    finally:
        runtime.shutdown()


def test_reactive_task_watch_discovers_external_task_changes(tmp_path):
    workspace = _make_workspace(tmp_path, "external-events")
    manager = TaskManager(tasks_dir=str(workspace / TASKS_DIR), lazy_scan=False)
    changed = threading.Event()
    manager.on_change(changed.set)
    manager.acquire_reactive_watch()

    try:
        _add_task(workspace, "created-elsewhere")

        assert changed.wait(3)
        assert manager.get_task("created-elsewhere") is not None
    finally:
        manager.release_reactive_watch()
        manager.off_change(changed.set)
        manager.shutdown()


def test_root_uses_fallback_html_when_static_bundle_is_missing(tmp_path, monkeypatch):
    from pyruns.web import app as web_app

    monkeypatch.setattr(web_app, "_frontend_candidates", lambda: [tmp_path / "missing"])
    client = TestClient(web_app.create_app(_RouteRuntime()), base_url="http://127.0.0.1")

    response = client.get("/")

    assert response.status_code == 200
    assert "Pyruns API server is running" in response.text
    assert "pyruns/web/static" in response.text
    assert "frontend/dist" not in response.text


def test_schedule_browser_open_ignores_browser_errors(monkeypatch):
    from pyruns.web import app as web_app

    class ImmediateThread:
        def __init__(self, target, daemon):
            self.target = target
            self.daemon = daemon

        def start(self):
            self.target()

    monkeypatch.setattr(web_app.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(web_app.time, "sleep", lambda delay: None)
    monkeypatch.setattr(web_app.webbrowser, "open", lambda url: (_ for _ in ()).throw(RuntimeError("browser failed")))

    web_app._schedule_browser_open("http://127.0.0.1:8099", delay_seconds=0)


def test_browser_environment_detection_honors_overrides_and_headless_linux(monkeypatch):
    from pyruns.web import app as web_app

    monkeypatch.setenv("PYRUNS_NO_BROWSER", "1")
    assert web_app._can_open_browser_from_environment() is False

    monkeypatch.delenv("PYRUNS_NO_BROWSER", raising=False)
    monkeypatch.setenv("PYRUNS_OPEN_BROWSER", "yes")
    assert web_app._can_open_browser_from_environment() is True

    monkeypatch.setenv("PYRUNS_OPEN_BROWSER", "off")
    assert web_app._can_open_browser_from_environment() is False

    monkeypatch.delenv("PYRUNS_OPEN_BROWSER", raising=False)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(web_app.sys, "platform", "linux")
    assert web_app._can_open_browser_from_environment() is False


def test_find_available_port_handles_invalid_or_exhausted_ranges():
    from pyruns.web import app as web_app

    class BusySocket:
        calls = []

        def setsockopt(self, *_args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def bind(self, address):
            self.calls.append(address)
            raise OSError("busy")

    with patch.object(web_app.socket, "socket", lambda *args, **kwargs: BusySocket()):
        with pytest.raises(RuntimeError):
            web_app.find_available_port("bad", host="127.0.0.1", max_attempts=0)
        assert BusySocket.calls == [("127.0.0.1", web_app.DEFAULT_UI_PORT)]

        BusySocket.calls.clear()
        with pytest.raises(RuntimeError):
            web_app.find_available_port(70000, host="127.0.0.1", max_attempts=0)
        assert BusySocket.calls == [("127.0.0.1", web_app.DEFAULT_UI_PORT)]


@pytest.mark.parametrize(
    ("os_name", "expected_options"),
    [
        ("posix", [(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)]),
        ("nt", []),
    ],
)
def test_find_available_port_matches_platform_listener_reuse(
    monkeypatch,
    os_name,
    expected_options,
):
    from pyruns.web import app as web_app

    class ProbeSocket:
        options = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def setsockopt(self, *option):
            self.options.append(option)

        def bind(self, _address):
            pass

    monkeypatch.setattr(web_app.os, "name", os_name)
    monkeypatch.setattr(web_app.socket, "socket", lambda *_args, **_kwargs: ProbeSocket())

    assert web_app.find_available_port(8123, max_attempts=0) == 8123
    assert ProbeSocket.options == expected_options


def test_parse_main_options_handles_browser_flags_and_invalid_ports(capsys):
    from pyruns.web import app as web_app

    app_web_options = web_app._parse_main_options(["--port", "8123", "--no-browser"])
    assert app_web_options == (8123, False)
    assert web_app._parse_main_options(["--port=8124", "--browser"]) == (8124, True)

    with pytest.raises(SystemExit) as missing_port:
        web_app._parse_main_options(["--port"])
    assert missing_port.value.code == 2
    assert "expected one argument" in capsys.readouterr().err

    with pytest.raises(SystemExit) as invalid_port:
        web_app._parse_main_options(["--port", "not-a-port"])
    assert invalid_port.value.code == 2
    assert "invalid port" in capsys.readouterr().err

    with pytest.raises(SystemExit) as out_of_range:
        web_app._parse_main_options(["--port", "70000"])
    assert out_of_range.value.code == 2
    assert "port must be between" in capsys.readouterr().err

    for removed_or_unknown in ("--open-browser", "--broser"):
        with pytest.raises(SystemExit) as unknown:
            web_app._parse_main_options([removed_or_unknown])
        assert unknown.value.code == 2
        assert "unrecognized arguments" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("method", "path", "json_body", "params", "runtime_results", "expected_status", "detail_part"),
    [
        ("post", "/api/workspace/run-root", {"path": "missing"}, None, {"change_run_root": ValueError("bad root")}, 400, "bad root"),
        ("post", "/api/workspace/shell", None, None, {"open_shell_workspace": ValueError("shell not ready")}, 400, "shell not ready"),
        ("patch", "/api/runtime", {"python_executable": "bad"}, None, {"update_runtime_settings": ValueError("bad python")}, 400, "bad python"),
        ("get", "/api/templates/content", None, {"value": "missing.yaml"}, {"get_template_content": FileNotFoundError("missing template")}, 404, "missing template"),
        ("post", "/api/generator/create", {"name_prefix": "x", "mode": "yaml", "yaml_text": ":"}, None, {"create_tasks_from_template": ValueError("bad yaml")}, 400, "bad yaml"),
        ("post", "/api/generator/preview", {"mode": "yaml", "yaml_text": ":"}, None, {"preview_tasks_from_template": ValueError("bad preview")}, 400, "bad preview"),
        ("post", "/api/generator/pick-shell-file", None, None, {"pick_generator_shell_file": FileNotFoundError("picker unavailable")}, 400, "picker unavailable"),
        ("get", "/api/launcher/configs", None, {"script": "missing.py"}, {"get_launcher_config_info": FileNotFoundError("script missing")}, 400, "script missing"),
        ("get", "/api/launcher/workspaces", None, {"script": "missing.py"}, {"list_launcher_workspaces": FileNotFoundError("script missing")}, 400, "script missing"),
        ("post", "/api/launcher/open", {"script_path": "missing.py"}, None, {"open_launcher_workspace": FileNotFoundError("script missing")}, 400, "script missing"),
        ("post", "/api/launcher/open", {"script_path": "train.py", "config_path": "bad.yaml"}, None, {"open_launcher_workspace": ValueError("bad launcher config")}, 400, "bad launcher config"),
        ("post", "/api/launcher/pick-script", None, None, {"pick_launcher_script_path": ValueError("cancelled")}, 400, "cancelled"),
        ("post", "/api/launcher/pick-script-path", None, None, {"pick_launcher_script_path": FileNotFoundError("picker unavailable")}, 400, "picker unavailable"),
        ("post", "/api/launcher/pick-config-path", {"script_path": "train.py"}, None, {"pick_launcher_config_path": ValueError("no config")}, 400, "no config"),
        ("post", "/api/launcher/pick-shell-root", None, None, {"pick_launcher_shell_path": ValueError("no shell root")}, 400, "no shell root"),
        ("post", "/api/launcher/open-shell-root", {"path": "missing"}, None, {"open_shell_workspace_at": ValueError("missing dir")}, 400, "missing dir"),
        ("post", "/api/tasks/reorder", {"items": [{"name": "ghost"}]}, None, {"reorder_tasks": KeyError("ghost")}, 404, "Task 'ghost' not found"),
        ("post", "/api/tasks/reorder", {"items": []}, None, {"reorder_tasks": ValueError("empty order")}, 400, "empty order"),
        ("post", "/api/tasks/batch/run", {"task_names": ["ghost"]}, None, {"start_tasks_batch": KeyError("ghost")}, 404, "Task 'ghost' not found"),
        ("post", "/api/tasks/batch/run", {"task_names": []}, None, {"start_tasks_batch": ValueError("empty batch")}, 400, "empty batch"),
        ("post", "/api/tasks/batch/delete", {"task_names": ["ghost"]}, None, {"delete_tasks_batch": KeyError("ghost")}, 404, "Task 'ghost' not found"),
        ("post", "/api/tasks/batch/delete", {"task_names": []}, None, {"delete_tasks_batch": ValueError("empty delete")}, 400, "empty delete"),
        ("post", "/api/tasks/export/csv", {"task_names": ["ghost"]}, None, {"export_tasks_csv": KeyError("ghost")}, 404, "Task 'ghost' not found"),
        ("post", "/api/tasks/export/csv", {"task_names": []}, None, {"export_tasks_csv": ValueError("empty export")}, 400, "empty export"),
        ("post", "/api/tasks/ghost/run", None, None, {"start_task": KeyError("ghost")}, 404, "Task 'ghost' not found"),
        ("post", "/api/tasks/ghost/cancel", None, None, {"cancel_task": KeyError("ghost")}, 404, "Task 'ghost' not found"),
        ("post", "/api/tasks/alpha/cancel", None, None, {"cancel_task": ValueError("not running")}, 400, "not running"),
        ("post", "/api/tasks/ghost/pin", {"pinned": True}, None, {"set_task_pin": KeyError("ghost")}, 404, "Task 'ghost' not found"),
        ("post", "/api/tasks/alpha/pin", {"pinned": None}, None, {"set_task_pin": ValueError("pin required")}, 400, "pin required"),
        ("patch", "/api/tasks/ghost/notes", {"notes": "x", "expected_notes": ""}, None, {"update_task_notes": KeyError("ghost")}, 404, "Task 'ghost' not found"),
        ("patch", "/api/tasks/alpha/notes", {"notes": "x", "expected_notes": ""}, None, {"update_task_notes": ValueError("bad notes")}, 400, "bad notes"),
        ("patch", "/api/tasks/alpha/notes", {"notes": "x", "expected_notes": ""}, None, {"update_task_notes": TaskNotesConflictError("notes changed")}, 409, "notes changed"),
        ("patch", "/api/tasks/ghost/env", {"env": {}, "expected_env": {}}, None, {"update_task_env": KeyError("ghost")}, 404, "Task 'ghost' not found"),
        ("patch", "/api/tasks/alpha/env", {"env": {"BAD KEY": "x"}, "expected_env": {}}, None, {"update_task_env": ValueError("bad env")}, 400, "bad env"),
        ("patch", "/api/tasks/alpha/env", {"env": {}, "expected_env": {}}, None, {"update_task_env": TaskEnvConflictError("env changed")}, 409, "env changed"),
        ("patch", "/api/tasks/ghost/gpu-queue", {"rule": None, "expected_rule": None}, None, {"update_task_gpu_queue": KeyError("ghost")}, 404, "Task 'ghost' not found"),
        ("patch", "/api/tasks/alpha/gpu-queue", {"rule": "1-8-70-0-1", "expected_rule": None}, None, {"update_task_gpu_queue": ValueError("bad GPU rule")}, 400, "bad GPU rule"),
        ("patch", "/api/tasks/alpha/gpu-queue", {"rule": None, "expected_rule": None}, None, {"update_task_gpu_queue": TaskGpuQueueConflictError("GPU rule changed")}, 409, "GPU rule changed"),
        ("post", "/api/tasks/ghost/rename", {"new_name": "beta"}, None, {"rename_task": KeyError("ghost")}, 404, "Task 'ghost' not found"),
        ("post", "/api/tasks/alpha/rename", {"new_name": "bad/name"}, None, {"rename_task": ValueError("bad name")}, 400, "bad name"),
        ("get", "/api/tasks/ghost/logs", None, None, {"get_task_logs": KeyError("ghost")}, 404, "Task 'ghost' not found"),
    ],
)
def test_api_routes_translate_runtime_errors_to_http_responses(
    method,
    path,
    json_body,
    params,
    runtime_results,
    expected_status,
    detail_part,
):
    client = TestClient(create_app(_RouteRuntime(runtime_results)))
    request = getattr(client, method)
    kwargs = {"params": params or {}}
    if json_body is not None:
        kwargs["json"] = json_body

    response = request(path, **kwargs)

    assert response.status_code == expected_status
    assert detail_part in response.json()["detail"]


def test_get_task_endpoint_returns_not_found_when_runtime_returns_none():
    client = TestClient(create_app(_RouteRuntime({"get_task": None})))

    response = client.get("/api/tasks/ghost")

    assert response.status_code == 404
    assert "Task 'ghost' not found" in response.json()["detail"]


def test_find_available_port_increments_when_start_port_is_busy():
    from pyruns.web import app as web_app

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy_socket:
        busy_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        busy_socket.bind(("127.0.0.1", 0))
        busy_socket.listen(1)
        busy_port = int(busy_socket.getsockname()[1])

        resolved_port = web_app.find_available_port(busy_port, host="127.0.0.1")

    assert resolved_port > busy_port


def test_main_uses_resolved_dynamic_port_for_server_and_browser(monkeypatch):
    from pyruns.web import app as web_app

    captured: dict[str, object] = {}

    class DummyRuntime:
        settings = {"ui_port": 8099}

    monkeypatch.setattr(web_app, "PyrunsRuntime", lambda: DummyRuntime())
    monkeypatch.setattr(web_app, "find_available_port", lambda port, host="127.0.0.1": 8101)
    monkeypatch.setattr(web_app, "_schedule_browser_open", lambda url: captured.update(browser_url=url))
    monkeypatch.setattr(web_app.uvicorn, "run", lambda app_target, **kwargs: captured.update(kwargs))

    web_app.main(
        open_browser=True,
        start_path="/generator?launcher=1",
        access_token="test-token",
    )

    assert captured["port"] == 8101
    assert captured["proxy_headers"] is False
    assert captured["browser_url"] == (
        "http://127.0.0.1:8101/generator?launcher=1&token=test-token"
    )


def test_main_explicit_port_overrides_workspace_setting(monkeypatch):
    from pyruns.web import app as web_app

    captured: dict[str, object] = {}

    class DummyRuntime:
        settings = {"ui_port": 8099}

    def fake_find_available_port(port, host="127.0.0.1", max_attempts=100):
        captured["requested_port"] = port
        captured["host"] = host
        captured["max_attempts"] = max_attempts
        return port

    monkeypatch.setattr(web_app, "PyrunsRuntime", lambda: DummyRuntime())
    monkeypatch.setattr(web_app, "find_available_port", fake_find_available_port)
    monkeypatch.setattr(web_app, "_schedule_browser_open", lambda url: captured.update(browser_url=url))
    monkeypatch.setattr(web_app.uvicorn, "run", lambda app_target, **kwargs: captured.update(kwargs))

    web_app.main(open_browser=True, port=9022, access_token="test-token")

    assert captured["requested_port"] == 9022
    assert captured["max_attempts"] == 0
    assert captured["port"] == 9022
    assert captured["browser_url"] == "http://127.0.0.1:9022/?token=test-token"


def test_main_flushes_private_url_before_blocking_server_run(monkeypatch):
    from pyruns.web import app as web_app

    printed = []

    class DummyRuntime:
        settings = {"ui_port": 8099}

    monkeypatch.setattr(web_app, "PyrunsRuntime", lambda: DummyRuntime())
    monkeypatch.setattr(
        web_app,
        "find_available_port",
        lambda port, host="127.0.0.1", max_attempts=100: port,
    )
    monkeypatch.setattr(
        web_app,
        "print",
        lambda *args, **kwargs: printed.append((args, kwargs)),
        raising=False,
    )
    monkeypatch.setattr(web_app.uvicorn, "run", lambda *_args, **_kwargs: None)

    web_app.main(open_browser=False, access_token="test-token")

    assert printed
    assert all(kwargs.get("flush") is True for _args, kwargs in printed)
    assert any("token=test-token" in str(args[0]) for args, _kwargs in printed)


def test_main_keeps_access_token_out_of_environment_without_reload(monkeypatch):
    from pyruns.web import app as web_app

    captured = {}

    class DummyRuntime:
        settings = {"ui_port": 8099}

    monkeypatch.delenv(web_app._UI_TOKEN_ENV, raising=False)
    monkeypatch.delenv(web_app._UI_COOKIE_NONCE_ENV, raising=False)
    monkeypatch.setattr(web_app, "PyrunsRuntime", lambda: DummyRuntime())
    monkeypatch.setattr(
        web_app,
        "find_available_port",
        lambda port, host="127.0.0.1", max_attempts=100: port,
    )

    def fake_run(app_target, **_kwargs):
        captured["app_target"] = app_target
        captured["token"] = web_app.os.environ.get(web_app._UI_TOKEN_ENV)
        captured["cookie_nonce"] = web_app.os.environ.get(web_app._UI_COOKIE_NONCE_ENV)
        captured["cookie_name"] = app_target.state.session_cookie_name

    monkeypatch.setattr(web_app.uvicorn, "run", fake_run)

    web_app.main(open_browser=False, access_token="server-secret")

    assert not isinstance(captured["app_target"], str)
    assert captured["token"] is None
    assert captured["cookie_nonce"] is None
    assert captured["cookie_name"] == web_app._session_cookie_name(
        web_app._session_cookie_nonce_for_port(8099)
    )
    assert web_app._UI_TOKEN_ENV not in web_app.os.environ
    assert web_app._UI_COOKIE_NONCE_ENV not in web_app.os.environ


def test_main_limits_access_token_environment_to_reload_supervisor(monkeypatch):
    from pyruns.web import app as web_app

    captured = {}

    class DummyRuntime:
        settings = {"ui_port": 8099}

    monkeypatch.delenv(web_app._UI_TOKEN_ENV, raising=False)
    monkeypatch.delenv(web_app._UI_COOKIE_NONCE_ENV, raising=False)
    monkeypatch.delenv(web_app._UI_SESSION_STATE_ENV, raising=False)
    monkeypatch.delenv(web_app._UI_SESSION_SCOPE_ENV, raising=False)
    monkeypatch.setattr(web_app, "PyrunsRuntime", lambda: DummyRuntime())
    monkeypatch.setattr(
        web_app,
        "find_available_port",
        lambda port, host="127.0.0.1", max_attempts=100: port,
    )

    def fake_run(app_target, **_kwargs):
        captured["app_target"] = app_target
        captured["token"] = web_app.os.environ.get(web_app._UI_TOKEN_ENV)
        captured["cookie_nonce"] = web_app.os.environ.get(web_app._UI_COOKIE_NONCE_ENV)
        captured["session_state"] = web_app.os.environ.get(web_app._UI_SESSION_STATE_ENV)
        captured["session_scope"] = web_app.os.environ.get(web_app._UI_SESSION_SCOPE_ENV)

    monkeypatch.setattr(web_app.uvicorn, "run", fake_run)

    web_app.main(reload=True, open_browser=False, access_token="reload-secret")

    assert captured["app_target"] == "pyruns.web.app:create_app"
    assert captured["token"] == "reload-secret"
    assert re.fullmatch(r"[0-9a-f]{32}", captured["cookie_nonce"])
    assert captured["cookie_nonce"] == web_app._session_cookie_nonce_for_port(8099)
    assert captured["session_state"]
    assert captured["session_scope"]
    assert web_app._UI_TOKEN_ENV not in web_app.os.environ
    assert web_app._UI_COOKIE_NONCE_ENV not in web_app.os.environ
    assert web_app._UI_SESSION_STATE_ENV not in web_app.os.environ
    assert web_app._UI_SESSION_SCOPE_ENV not in web_app.os.environ


def test_main_explicit_busy_port_fails_instead_of_silently_incrementing(monkeypatch):
    from pyruns.web import app as web_app

    events = []

    class DummyRuntime:
        settings = {"ui_port": 8099}

        def shutdown(self):
            events.append("shutdown")

    def reject_port(port, host="127.0.0.1", max_attempts=100):
        assert port == 9022
        assert host == "127.0.0.1"
        assert max_attempts == 0
        raise RuntimeError("unavailable")

    monkeypatch.setattr(web_app, "PyrunsRuntime", DummyRuntime)
    monkeypatch.setattr(web_app, "find_available_port", reject_port)

    with pytest.raises(RuntimeError, match="already in use; choose another with --port"):
        web_app.main(open_browser=False, port=9022)

    assert events == ["shutdown"]


def test_main_does_not_auto_open_browser_in_tmux(monkeypatch):
    from pyruns.web import app as web_app

    captured: dict[str, object] = {}

    class DummyRuntime:
        settings = {"ui_port": 8099}

    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1,0")
    monkeypatch.delenv("PYRUNS_OPEN_BROWSER", raising=False)
    monkeypatch.delenv("PYRUNS_NO_BROWSER", raising=False)
    monkeypatch.setattr(web_app, "PyrunsRuntime", lambda: DummyRuntime())
    monkeypatch.setattr(
        web_app,
        "find_available_port",
        lambda port, host="127.0.0.1", max_attempts=100: port,
    )
    monkeypatch.setattr(web_app, "_schedule_browser_open", lambda url: captured.update(browser_url=url))
    monkeypatch.setattr(web_app.uvicorn, "run", lambda app_target, **kwargs: captured.update(kwargs))

    web_app.main()

    assert captured["port"] == 8099
    assert "browser_url" not in captured


def test_main_explicit_browser_overrides_tmux_default(monkeypatch):
    from pyruns.web import app as web_app

    captured: dict[str, object] = {}

    class DummyRuntime:
        settings = {"ui_port": 8099}

    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1,0")
    monkeypatch.setattr(web_app, "PyrunsRuntime", lambda: DummyRuntime())
    monkeypatch.setattr(web_app, "find_available_port", lambda port, host="127.0.0.1": port)
    monkeypatch.setattr(web_app, "_schedule_browser_open", lambda url: captured.update(browser_url=url))
    monkeypatch.setattr(web_app.uvicorn, "run", lambda app_target, **kwargs: captured.update(kwargs))

    web_app.main(open_browser=True, access_token="test-token")

    assert captured["browser_url"] == "http://127.0.0.1:8099/?token=test-token"


def test_results_refresh_sees_external_runs_during_ui_cooldown(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "first", status="completed")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    client = TestClient(create_app(runtime))
    assert client.get("/api/results").json()["total"] == 1
    _add_task(workspace, "second", status="completed")
    update_task_info(str(workspace / TASKS_DIR / "second"), lambda info: info.update(
        run_index=1, records=[{"score": 0.91}], run_statuses=["completed"],
    ))
    # Simulate a fast CLI job finishing before the shared polling cache expires.
    manager = runtime.task_manager
    manager._last_ui_refresh_time = time.monotonic() + 60
    manager._last_payload_refresh_time = None
    with patch.object(manager, "refresh_from_disk", wraps=manager.refresh_from_disk) as scan:
        assert client.get("/api/results?brief=true").json()["total"] == 1
        scan.assert_not_called()
        assert client.get("/api/results?limit=1").json()["total"] == 2
        page = client.get("/api/results?offset=1&limit=1").json()
        assert [(row["task"], row["record"]) for row in page["items"]] == [("second", {"score": 0.91})]
        scan.assert_called_once()
        assert scan.call_args.kwargs["check_payload"] is False
        assert manager._last_payload_refresh_time is None
    runtime.list_tasks(summary=True)
    assert manager._last_payload_refresh_time is not None


def test_results_bound_long_pages_and_preserve_large_seed_values(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    seed = 2**63 + 1
    for name in ("a", "b", "c"):
        _add_task(workspace, name, status="completed")
        directory = str(workspace / TASKS_DIR / name)
        update_task_info(directory, lambda info: info.update(
            run_index=1000, records=[{"seed": seed, "args": [seed, -seed, 42]}],
            run_statuses=["completed"] * 1000,
        ))
    client = TestClient(create_app(_build_runtime(workspace)))
    first = client.get("/api/results").json()
    assert first["total"] == 3 and first["next"] == 2 and len(first["items"]) == 2000
    assert first["items"][0]["record"] == {"seed": str(seed), "args": [str(seed), str(-seed), 42]}
    assert client.get("/api/results?offset=2").json()["next"] == 3
    assert client.get("/api/results?brief=true").json()["next"] == 3


def test_result_pages_fetch_run_fields_without_tracks_and_csv_streams_raw_data(tmp_path, monkeypatch):
    import csv
    from pyruns.utils import track_store
    from pyruns.utils.info_io import append_task_track_payloads

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "a", status="completed")
    _add_task(workspace, "b", status="completed")
    directory = str(workspace / TASKS_DIR / "a")
    update_task_info(directory, lambda info: info.update(
        run_index=2, records=[{"name": "algorithm", "step": 1}, {"step": 3, "score": 0.9}],
        run_statuses=["failed", "completed"], metric_warnings={"1": ["non-finite"]},
        checkpoints={"1": "invalid", "2": [{"path": "m.pt", "key": "checkpoint",
                     "metrics": {"step": 3, "bad": {}}, "_order": [1]}, {"path": 3, "metrics": []}]},
    ))
    append_task_track_payloads(directory, (track_store.timed_point({"step": 1, "loss": 2}),), run_index=2)
    client = TestClient(create_app(_build_runtime(workspace)))
    with monkeypatch.context() as patch:
        patch.setattr(track_store, "read_tracks", lambda *a, **kw: pytest.fail("loaded tracks"))
        patch.setattr(track_store, "read_chart_page", lambda *a, **kw: pytest.fail("read curves"))
        page = client.get("/api/results?limit=1").json()
        assert page["total"] == 2 and page["next"] == 1
        assert [r["status"] for r in page["items"]] == ["failed", "completed"]
        first, second = page["items"]
        assert first["task"] == "a" and first["record"]["name"] == "algorithm"
        assert first["warnings"] == ["non-finite"] and first["checkpoints"] == []
        detail = client.get("/api/tasks/a?include_tracks=false").json()
        assert detail["checkpoints"] == {"2": second["checkpoints"]}
        assert "_track_clocks" not in detail
        assert second["checkpoints"] == [{"path": "m.pt", "key": "checkpoint", "metrics": {"step": 3}}]
        brief = client.get("/api/results?brief=true").json()
        assert set(brief["items"][0]) == {"task", "run", "status", "warnings"}
        assert len(brief["items"]) == 2
        assert client.get("/api/results?offset=1&limit=1").json()["next"] == 2
        assert client.get("/api/results?sources=").json()["total"] == 0
    url = "/api/tasks/a/runs/2/tracks"
    assert "times" not in client.get(url).json()
    assert len(client.get(url + "?timed=true").json()["times"]["loss"]) == 1
    response = client.get(url + ".csv")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(response.text.splitlines()))
    assert rows[-1] == {"metric": "loss", "sample": "1", "value": "2", "elapsed_seconds": "0.0"}
    assert client.get(url.replace("/2/", "/3/") + ".csv").status_code == 404


def test_track_endpoint_validates_run_and_returns_only_changed_series(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "saved", status="completed")
    task_dir = workspace / TASKS_DIR / "saved"
    update_task_info(str(task_dir), lambda info: info.update(tracks=[{"step": [1], "loss": [0.3]}]))
    client = TestClient(create_app(_build_runtime(workspace)))
    url = "/api/tasks/saved/runs/1/tracks"
    first = client.get(url).json()
    assert first["reset"] and first["series"] == {"step": [1], "loss": [0.3]}
    assert first["live"] is False
    update_task_info(str(task_dir), lambda info: info.update(run_index=1, status="running"))
    assert client.get(url, params={"cursor": first["cursor"]}).json()["live"] is True
    assert client.get(url, params={"cursor": first["cursor"]}).json()["series"] == {}
    assert client.get(url.replace("saved", "missing")).status_code == 404
    assert client.get(url.replace("/1/", "/2/")).status_code == 404
    assert client.get(url.replace("/1/", "/0/")).status_code == 422
    assert client.get(url, params={"cursor": "x" * 97}).status_code == 422


def test_run_input_endpoints_read_only_selected_history_and_validate_runs(tmp_path):
    from pyruns.core.run_inputs import save_run_input
    from pyruns.utils.info_io import ensure_run_slot

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "saved", status="completed")
    task_dir = workspace / TASKS_DIR / "saved"
    update_task_info(str(task_dir), lambda info: ensure_run_slot(info, 3))
    for run in (2, 3):
        save_run_input(str(task_dir), run, {
            "task_kind": "config", "payload_text": f"historical-value: {run}\n", "environment": {},
        })
    client = TestClient(create_app(_build_runtime(workspace)))
    ordinary = client.get("/api/tasks/saved?include_tracks=false")
    assert ordinary.status_code == 200
    assert "historical-value" not in ordinary.text
    saved = client.get("/api/tasks/saved/runs/2/input")
    assert saved.status_code == 200
    assert saved.json()["input"]["payload_text"] == "historical-value: 2\n"
    old = client.get("/api/tasks/saved/runs/1/input")
    assert old.status_code == 200 and old.json()["input"] is None
    diff = client.get("/api/tasks/saved/runs/3/diff?other_run=2")
    assert diff.status_code == 200
    assert "+historical-value: 3" in diff.json()["diff"]
    assert not client.get("/api/tasks/saved/runs/3/diff?other_run=1").json()["available"]
    assert client.get("/api/tasks/saved/runs/4/input").status_code == 404
    assert client.get("/api/tasks/saved/runs/0/input").status_code == 422
    assert client.get("/api/tasks/missing/runs/1/input").status_code == 404


def test_workspace_endpoint_returns_metadata(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    with patch("pyruns.web.runtime.get_shell_runtime_for_workspace", return_value={
        "mode": "follow",
        "source": "follow_terminal",
        "terminal_kind": "powershell",
        "display_name": "PowerShell",
        "executable": r"C:\Program Files\PowerShell\7\pwsh.exe",
        "available": True,
    }):
        response = client.get("/api/workspace")

    assert response.status_code == 200
    payload = response.json()
    assert payload["run_root"].endswith("_pyruns_/main")
    assert payload["working_root"] == str(tmp_path).replace("\\", "/")
    assert payload["script_name"] == "main"
    assert payload["workspace_kind"] == WORKSPACE_KIND_SCRIPT
    assert payload["settings"]["shell_mode"] == "follow"
    assert payload["settings"]["monitor_sidebar_width_pct"] == 15
    assert payload["shell_runtime"]["mode"] == "follow"
    assert payload["shell_runtime"]["display_name"] == "PowerShell"
    assert payload["templates"]
    assert payload["workspace_ready"] is True


def test_workspace_endpoint_ignores_non_finite_settings_from_manual_yaml(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    settings_path = workspace.parent / "_pyruns_settings.yaml"
    settings_path.write_text(
        "monitor_line_height: .nan\nunknown_nested:\n  value: .inf\n",
        encoding="utf-8",
    )
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/workspace")

    assert response.status_code == 200
    payload = response.json()
    assert payload["settings"]["monitor_line_height"] == 1.0
    assert "unknown_nested" not in payload["settings"]


def test_workspace_endpoint_reports_uninitialized_default_root_as_not_ready(tmp_path):
    workspace = tmp_path / "_pyruns_"
    (workspace / TASKS_DIR).mkdir(parents=True)
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/workspace")

    assert response.status_code == 200
    payload = response.json()
    assert payload["workspace_kind"] == WORKSPACE_KIND_SCRIPT
    assert payload["workspace_ready"] is False
    assert payload["script_name"] == ""
    assert payload["script_path"] == ""
    assert payload["working_root"] == ""


def test_workspace_endpoint_reports_native_picker_capability(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    with patch("pyruns.web.runtime.native_picker_available", return_value=False):
        response = client.get("/api/workspace")

    assert response.status_code == 200
    assert response.json()["native_file_picker"] is False


def test_runtime_endpoint_lists_conda_envs(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    class Result:
        def __init__(self, stdout: str):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    def fake_run(command, **kwargs):
        if command[1:3] == ["info", "--json"]:
            return Result(json.dumps({"root_prefix": "/opt/conda"}))
        if command[1:4] == ["env", "list", "--json"]:
            return Result(json.dumps({"envs": ["/opt/conda", "/opt/conda/envs/eval"]}))
        raise AssertionError(command)

    monkeypatch.setattr("pyruns.web.runtime.shutil.which", lambda value: "/opt/conda/bin/conda" if value == "conda" else "")
    monkeypatch.setattr("pyruns.web.runtime.subprocess.run", fake_run)

    response = client.get("/api/runtime")

    assert response.status_code == 200
    payload = response.json()
    assert payload["conda"]["available"] is True
    assert [item["name"] for item in payload["conda"]["envs"]] == ["base", "eval"]


def test_runtime_endpoint_uses_conda_exe_from_process_env(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    fake_conda = tmp_path / "conda"
    fake_conda.write_text("", encoding="utf-8")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    class Result:
        def __init__(self, stdout: str):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    def fake_run(command, **kwargs):
        assert command[0] == str(fake_conda.resolve())
        if command[1:3] == ["info", "--json"]:
            return Result(json.dumps({"root_prefix": "/opt/conda"}))
        if command[1:4] == ["env", "list", "--json"]:
            return Result(json.dumps({"envs": ["/opt/conda/envs/py310"]}))
        raise AssertionError(command)

    monkeypatch.setenv("CONDA_EXE", str(fake_conda))
    monkeypatch.setattr("pyruns.web.runtime.subprocess.run", fake_run)

    response = client.get("/api/runtime")

    assert response.status_code == 200
    payload = response.json()
    assert payload["conda"]["available"] is True
    assert payload["conda"]["executable"] == str(fake_conda.resolve())
    assert [item["name"] for item in payload["conda"]["envs"]] == ["py310"]


def test_runtime_update_persists_runtime_and_global_env(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    fake_conda = tmp_path / "conda.exe"
    fake_conda.write_text("", encoding="utf-8")
    runtime = _build_runtime(workspace)
    monkeypatch.setattr(runtime, "list_conda_envs", lambda refresh=True: {
        "available": False,
        "executable": str(fake_conda.resolve()),
        "envs": [],
        "error": "",
    })
    # The UI can itself be launched from a tracked CLI task.
    monkeypatch.setenv(ENV_KEY_CLI_TERMINAL_RUNTIME, "1")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "7")
    client = TestClient(create_app(runtime))

    response = client.patch(
        "/api/runtime",
        json={
            "conda_env": "eval",
            "conda_executable": str(fake_conda),
            "python_executable": "",
            "global_env": {"CUDA_VISIBLE_DEVICES": "0", "TOKENIZERS_PARALLELISM": "false"},
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["conda_env"] == "eval"
    assert payload["global_env"]["CUDA_VISIBLE_DEVICES"] == "0"
    settings_text = (workspace.parent / "_pyruns_settings.yaml").read_text(encoding="utf-8")
    assert "conda_env: eval" in settings_text
    assert "CUDA_VISIBLE_DEVICES" in settings_text

    task_dir = workspace / TASKS_DIR / "eval_task"
    task_dir.mkdir(parents=True)
    assert _prepare_env(task_dir=str(task_dir))["CUDA_VISIBLE_DEVICES"] == "0"
    python_runtime = _resolve_python_runtime(str(task_dir))
    assert python_runtime == {
        "mode": "conda",
        "source": "workspace_settings",
        "conda_env": "eval",
        "conda_executable": str(fake_conda.resolve()),
    }

    script_path = tmp_path / "main.py"
    with patch("pyruns.utils.parse_utils.detect_config_source_fast", return_value=("pyruns_load", None)):
        command, _, _ = _build_command(
            None,
            str(script_path),
            None,
            {},
            task_dir=str(task_dir),
            python_runtime=python_runtime,
        )

    assert command[:6] == [
        str(fake_conda.resolve()),
        "run",
        "-n",
        "eval",
        "--no-capture-output",
        "python",
    ]


@pytest.mark.parametrize("global_env", [{"BAD=KEY": "x"}, {"GOOD": "bad\x00value"}])
def test_runtime_update_rejects_invalid_global_environment(tmp_path, global_env):
    workspace = _make_workspace(tmp_path, "main")
    client = TestClient(create_app(_build_runtime(workspace)))

    response = client.patch("/api/runtime", json={"global_env": global_env})

    assert response.status_code == 400


def test_runtime_update_persists_gpu_scheduler_settings(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    monkeypatch.setattr(runtime, "list_conda_envs", _unavailable_conda_envs)
    client = TestClient(create_app(runtime))

    response = client.patch(
        "/api/runtime",
        json={
            "gpu_scheduler": {
                "enabled": True,
                "task_mode": "multi",
                "selection_mode": "specified",
                "gpus_per_task": 2,
                "device_ids": "0,1",
                "min_free_memory_gb": 8,
                "min_idle_pct": 70,
                "stable_seconds": 6,
                "max_wait_seconds": 86400,
                "respect_cuda_visible_devices": True,
                "require_same_gpu_model": True,
            }
        },
    )

    assert response.status_code == 200
    payload = response.json()["gpu_scheduler"]
    assert payload["enabled"] is True
    assert payload["task_mode"] == "multi"
    assert payload["selection_mode"] == "specified"
    assert payload["gpus_per_task"] == 2
    assert payload["device_ids"] == [0, 1]
    assert payload["max_wait_seconds"] == 86400.0
    assert payload["require_same_gpu_model"] is True
    settings_text = (workspace.parent / "_pyruns_settings.yaml").read_text(encoding="utf-8")
    assert "gpu_scheduler_enabled: true" in settings_text
    assert "gpu_scheduler_task_mode: multi" in settings_text
    assert "gpu_scheduler_selection_mode: specified" in settings_text
    assert "gpu_scheduler_require_same_gpu_model: true" in settings_text
    assert "- 0" in settings_text


def test_runtime_update_multi_gpu_scheduler_allows_one_gpu_limit(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    monkeypatch.setattr(runtime, "list_conda_envs", _unavailable_conda_envs)
    client = TestClient(create_app(runtime))

    response = client.patch(
        "/api/runtime",
        json={
            "gpu_scheduler": {
                "enabled": True,
                "task_mode": "multi",
                "gpus_per_task": 1,
            }
        },
    )

    assert response.status_code == 200
    payload = response.json()["gpu_scheduler"]
    assert payload["task_mode"] == "multi"
    assert payload["gpus_per_task"] == 1
    settings_text = (workspace.parent / "_pyruns_settings.yaml").read_text(encoding="utf-8")
    assert "gpu_scheduler_gpus_per_task: 1" in settings_text


def test_runtime_update_skips_provider_refresh_by_default(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    calls = []

    def fake_list_conda_envs(*, refresh=True):
        calls.append(refresh)
        if refresh:
            raise AssertionError("runtime update should not refresh conda providers by default")
        return {
            "available": False,
            "executable": "conda",
            "envs": [],
            "error": "",
        }

    monkeypatch.setattr(runtime, "list_conda_envs", fake_list_conda_envs)
    client = TestClient(create_app(runtime))

    response = client.patch(
        "/api/runtime",
        json={"gpu_scheduler": {"enabled": True}},
    )

    assert response.status_code == 200
    assert response.json()["gpu_scheduler"]["enabled"] is True
    assert calls == [False]


def test_runtime_update_can_refresh_providers_when_requested(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    calls = []

    def fake_list_conda_envs(*, refresh=True):
        calls.append(refresh)
        return {
            "available": True,
            "executable": "conda",
            "envs": [{"name": "eval", "path": "/envs/eval", "python_executable": "/envs/eval/bin/python"}],
            "error": "",
        }

    monkeypatch.setattr(runtime, "list_conda_envs", fake_list_conda_envs)
    client = TestClient(create_app(runtime))

    response = client.patch(
        "/api/runtime?refresh_providers=true",
        json={"conda_env": "eval"},
    )

    assert response.status_code == 200
    assert response.json()["conda"]["available"] is True
    assert calls == [True]


@pytest.mark.parametrize("invalid", [
    {"compute_used_pct": 5}, {"memory_used_pct": 10}, {"max_tasks_per_gpu": 3},
    {"selection_mode": "manual"}, {"selection_mode": "fixed"}, {"min_idle_pc": 99},
])
def test_runtime_rejects_invalid_gpu_settings_before_changing_any_limit(tmp_path, invalid):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    path = workspace.parent / "_pyruns_settings.yaml"
    before = path.read_bytes() if path.exists() else None
    try:
        with TestClient(create_app(runtime)) as client:
            response = client.patch("/api/runtime", json={"gpu_scheduler": {"enabled": True, **invalid}})
        assert response.status_code == 400
        assert next(iter(invalid)) in response.json()["detail"]
        assert (path.read_bytes() if path.exists() else None) == before
    finally:
        runtime.shutdown()


def test_runtime_update_gpu_scheduler_sanitizes_limits_with_scheduler_defaults(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    monkeypatch.setattr(runtime, "list_conda_envs", _unavailable_conda_envs)
    client = TestClient(create_app(runtime))

    response = client.patch(
        "/api/runtime",
        json={
            "gpu_scheduler": {
                "selection_mode": "auto",
                "device_ids": "0,0,2",
                "min_idle_pct": 105,
                "min_free_memory_gb": "bad",
                "stable_seconds": "bad",
                "max_wait_seconds": "bad",
                "require_same_gpu_model": "yes",
            }
        },
    )

    assert response.status_code == 200
    payload = response.json()["gpu_scheduler"]
    assert payload["selection_mode"] == "auto"
    assert payload["device_ids"] == [0, 2]
    assert payload["min_idle_pct"] == 100.0
    assert payload["min_free_memory_gb"] == 8.0
    assert payload["stable_seconds"] == 15.0
    assert payload["max_wait_seconds"] == 172800.0
    assert not {"memory_used_pct", "compute_used_pct", "max_tasks_per_gpu"}.intersection(payload)
    assert payload["require_same_gpu_model"] is True
    assert "sample_interval_seconds" not in payload
    settings_text = (workspace.parent / "_pyruns_settings.yaml").read_text(encoding="utf-8")
    assert "gpu_scheduler_sample_interval_seconds" not in settings_text


def test_runtime_update_gpu_scheduler_allows_immediate_admission(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    monkeypatch.setattr(runtime, "list_conda_envs", _unavailable_conda_envs)
    client = TestClient(create_app(runtime))

    response = client.patch(
        "/api/runtime",
        json={"gpu_scheduler": {"stable_seconds": 0}},
    )

    assert response.status_code == 200
    assert response.json()["gpu_scheduler"]["stable_seconds"] == 0.0
    settings_text = (workspace.parent / "_pyruns_settings.yaml").read_text(encoding="utf-8")
    assert "gpu_scheduler_stable_seconds: 0.0" in settings_text


def test_runtime_update_gpu_scheduler_rejects_non_finite_numeric_values(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    monkeypatch.setattr(runtime, "list_conda_envs", _unavailable_conda_envs)
    client = TestClient(create_app(runtime))

    response = client.patch(
        "/api/runtime",
        json={
            "gpu_scheduler": {
                "gpus_per_task": "Infinity",
                "min_free_memory_gb": "Infinity",
                "min_idle_pct": "-Infinity",
                "stable_seconds": "Infinity",
                "max_wait_seconds": "NaN",
            }
        },
    )

    assert response.status_code == 200
    payload = response.json()["gpu_scheduler"]
    assert payload["gpus_per_task"] == 1
    assert payload["min_free_memory_gb"] == 8.0
    assert payload["min_idle_pct"] == 70.0
    assert payload["stable_seconds"] == 15.0
    assert payload["max_wait_seconds"] == 172800.0
    assert not {"memory_used_pct", "compute_used_pct", "max_tasks_per_gpu"}.intersection(payload)


def test_runtime_get_task_logs_prefers_queue_log_for_queued_tasks(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "gpu_wait", status="queued", log_text="completed run\n")
    task_dir = workspace / TASKS_DIR / "gpu_wait"
    update_task_info(
        str(task_dir),
        lambda info: info.update({
            "status": "queued",
            "run_index": 1,
        }),
    )
    queue_log = task_dir / "run_logs" / "queue.log"
    queue_log.write_text("[PYRUNS] GPU WAIT\nwaiting for GPU resources\n", encoding="utf-8")
    runtime = _build_runtime(workspace)

    payload = runtime.get_task_logs("gpu_wait", tail_lines=20)

    assert payload["selected_log"] == "queue.log"
    assert payload["available_logs"][0] == "queue.log"
    assert "run1.log" in payload["available_logs"]
    assert "run2.log" not in payload["available_logs"]
    assert "waiting for GPU resources" in payload["content"]


def test_runtime_get_task_logs_prefers_latest_run_when_gpu_task_completed(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "gpu_done", status="completed", log_text="run output\n")
    task_dir = workspace / TASKS_DIR / "gpu_done"
    update_task_info(
        str(task_dir),
        lambda info: info.update({
            "status": "completed",
            "run_index": 1,
        }),
    )
    queue_log = task_dir / "run_logs" / "queue.log"
    queue_log.write_text("[PYRUNS] queue summary\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    runtime.ensure_tasks_loaded()

    with patch("pyruns.utils.info_io.get_log_entries", wraps=get_log_entries) as scan_logs:
        payload = runtime.get_task_logs("gpu_done", tail_lines=20)
        scan_logs.assert_called_once()
        assert Path(scan_logs.call_args.args[0]) == task_dir

    assert payload["selected_log"] == "run1.log"
    assert payload["available_logs"][0] == "queue.log"
    assert "run output" in payload["content"]
    assert "queue summary" not in payload["content"]

    queue_payload = runtime.get_task_logs("gpu_done", log_file_name="queue.log", tail_lines=20)

    assert queue_payload["selected_log"] == "queue.log"
    assert "queue summary" in queue_payload["content"]


def test_runtime_get_task_logs_returns_queue_log_without_presentation_rewrite(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "gpu_wait", status="queued", log_text="completed run\n")
    task_dir = workspace / TASKS_DIR / "gpu_wait"
    update_task_info(
        str(task_dir),
        lambda info: info.update({
            "status": "queued",
            "run_index": 1,
        }),
    )
    queue_log = task_dir / "run_logs" / "queue.log"
    queue_log.write_bytes(
        (
            "[PYRUNS] ================= GPU WAIT =================\n"
            "[PYRUNS] Updated at 2026-06-09_21-17-30\n"
            "[PYRUNS] waiting\n"
            "[PYRUNS] ============================================\n"
            "[PYRUNS] Last status at 2026-06-09_21-17-30: waiting\r"
            "[PYRUNS] -------------------- RUN #2 --------------------\n\n"
            "[PYRUNS] ================= GPU ASSIGNED =================\n"
            "[PYRUNS] Updated at 2026-06-09_21-17-45\n"
        ).encode("utf-8")
    )
    runtime = _build_runtime(workspace)

    payload = runtime.get_task_logs("gpu_wait", tail_lines=20)

    content = payload["content"]
    assert "[PYRUNS] ================= GPU WAIT =================" in content
    assert "[PYRUNS] Last status at 2026-06-09_21-17-30: waiting" in content
    assert "[PYRUNS] -------------------- RUN #2 --------------------" in content
    assert "[PYRUNS] ================= GPU ASSIGNED =================" in content
    assert "[PYRUNS] [GPU WAIT]" not in content


def test_runtime_get_task_logs_includes_missing_active_run_log_for_running_task(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "running_gpu", status="running", log_text="first run\n")
    task_dir = workspace / TASKS_DIR / "running_gpu"
    update_task_info(str(task_dir), lambda info: info.update({"status": "running", "run_index": 2}))
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)

    payload = runtime.get_task_logs("running_gpu", log_file_name="run2.log", tail_lines=20)

    assert payload["selected_log"] == "run2.log"
    assert "run1.log" in payload["available_logs"]
    assert "run2.log" in payload["available_logs"]
    assert payload["content"] == ""


def test_runtime_get_task_logs_does_not_invent_missing_non_active_run_log(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "running_gpu", status="running", log_text="first run\n")
    task_dir = workspace / TASKS_DIR / "running_gpu"
    update_task_info(str(task_dir), lambda info: info.update({"status": "running", "run_index": 2}))
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)

    payload = runtime.get_task_logs("running_gpu", log_file_name="run3.log", tail_lines=20)

    assert payload["selected_log"] == "run3.log"
    assert "run1.log" in payload["available_logs"]
    assert "run2.log" not in payload["available_logs"]
    assert "run3.log" not in payload["available_logs"]
    assert payload["content"] == ""


def test_log_reads_and_queue_stream_skip_curve_history(tmp_path, monkeypatch):
    from pyruns.utils import track_store
    from pyruns.utils.info_io import append_task_track, update_task_metadata

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "metrics", status="queued", log_text="run output\n")
    task_dir = workspace / TASKS_DIR / "metrics"
    values = list(range(track_store.INLINE_TRACK_POINTS))
    update_task_info(str(task_dir), lambda info: info.update(
        tracks=[{"loss": values}], run_index=1,
    ))
    append_task_track(str(task_dir), {"loss": len(values)}, run_index=1)
    (task_dir / "run_logs" / "queue.log").write_text("waiting\n", encoding="utf-8")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    client = TestClient(create_app(runtime))
    queue_checked = threading.Event()
    original_get_task = runtime.get_task

    def get_task(*args, **kwargs):
        task = original_get_task(*args, **kwargs)
        if kwargs.get("refresh", True) and task and task["status"] == "queued":
            queue_checked.set()
        return task

    monkeypatch.setattr(runtime, "get_task", get_task)
    monkeypatch.setattr("pyruns.web.app.LOG_STREAM_TAIL_INTERVAL_SEC", 0.01)
    monkeypatch.setattr("pyruns.web.app.LOG_STREAM_EMITTER_QUIET_SEC", 0)
    try:
        with patch.object(track_store, "read_tracks", wraps=track_store.read_tracks) as read:
            initial = client.get("/api/tasks/metrics/logs").json()
            assert initial["selected_log"] == "queue.log"
            assert initial["content"].replace("\r\n", "\n") == "waiting\n"
            assert client.get("/api/tasks/metrics/logs", params={
                "log_file_name": "queue.log", "offset": initial["offset"],
            }).json()["content"] == ""

            with client.websocket_connect(
                f"/api/tasks/metrics/logs/stream?log_file_name=queue.log&offset={initial['offset']}"
            ) as websocket:
                assert queue_checked.wait(2)
                update_task_metadata(str(task_dir), lambda info: info.update(status="completed"))
                payload = _receive_stream_data(websocket)
                assert payload["log_file_name"] == "run1.log"
                assert payload["content"].replace("\r\n", "\n") == "run output\n"
            read.assert_not_called()

            summary = client.get("/api/tasks/metrics", params={"summary": True, "refresh": False}).json()
            assert summary["status"] == "completed"
            assert summary["tracks"] == []
            read.assert_not_called()

            detail = client.get("/api/tasks/metrics").json()
            assert detail["tracks"] == [{"loss": [*values, len(values)]}]
            assert read.call_count == 1
    finally:
        runtime.shutdown()


def test_runtime_update_parses_shell_like_global_env_text(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    monkeypatch.setattr(runtime, "list_conda_envs", _unavailable_conda_envs)
    client = TestClient(create_app(runtime))

    response = client.patch(
        "/api/runtime",
        json={
            "global_env_text": "\n".join([
                "# workspace env",
                "CUDA_VISIBLE_DEVICES=0",
                "export TOKENIZERS_PARALLELISM=false",
                "HF_HOME='/data/hf cache'",
                'RUN_NAME="smoke run"',
                "EMPTY_VALUE=",
                "LITERAL_HASH=a#b",
                "COMMENTED=value # ignored",
            ]),
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["global_env"] == {
        "CUDA_VISIBLE_DEVICES": "0",
        "TOKENIZERS_PARALLELISM": "false",
        "HF_HOME": "/data/hf cache",
        "RUN_NAME": "smoke run",
        "EMPTY_VALUE": "",
        "LITERAL_HASH": "a#b",
        "COMMENTED": "value",
    }


def test_runtime_update_rejects_invalid_global_env_text(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    monkeypatch.setattr(runtime, "list_conda_envs", _unavailable_conda_envs)
    client = TestClient(create_app(runtime))

    response = client.patch(
        "/api/runtime",
        json={"global_env_text": "BAD LINE WITHOUT EQUALS"},
    )

    assert response.status_code == 400
    assert "expected KEY=value" in response.json()["detail"]


def test_runtime_update_validates_whole_payload_before_atomic_save(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    settings_path = workspace.parent / "_pyruns_settings.yaml"
    settings_path.write_text("conda_env: original\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    monkeypatch.setattr(runtime, "list_conda_envs", _unavailable_conda_envs)
    client = TestClient(create_app(runtime))
    before = settings_path.read_bytes()

    response = client.patch(
        "/api/runtime",
        json={
            "python_executable": "python-before-validation",
            "global_env_text": "BAD LINE WITHOUT EQUALS",
        },
    )

    assert response.status_code == 400
    assert settings_path.read_bytes() == before


def test_parse_global_env_text_handles_shell_assignment_edges():
    env = parse_global_env_text(
        "\n".join([
            'QUOTED_HASH="a # b"',
            "SINGLE_HASH='x # y'",
            "HAS_EQUALS=a=b=c",
            r"WINDOWS_PATH=C:\Users\me\data",
            r"ESCAPED_HASH=a\#b",
            r"ESCAPED_SPACE=a\ b",
            "INLINE_COMMENT=value # dropped",
        ])
    )

    assert env == {
        "QUOTED_HASH": "a # b",
        "SINGLE_HASH": "x # y",
        "HAS_EQUALS": "a=b=c",
        "WINDOWS_PATH": r"C:\Users\me\data",
        "ESCAPED_HASH": "a#b",
        "ESCAPED_SPACE": "a b",
        "INLINE_COMMENT": "value",
    }


def test_parse_global_env_text_rejects_unsafe_or_ambiguous_lines():
    invalid_texts = [
        "1BAD=value",
        "HAS SPACE=value",
        "UNQUOTED_SPACE=a b",
        'UNCLOSED="value',
    ]

    for text in invalid_texts:
        try:
            parse_global_env_text(text)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected ValueError for {text!r}")


def test_root_serves_react_frontend_shell(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/")

    assert response.status_code == 200
    assert "<title>Pyruns</title>" in response.text
    assert '<div id="root"></div>' in response.text
    assert "assets/" in response.text


def test_web_files_do_not_require_the_windows_mime_registry(tmp_path, monkeypatch):
    import starlette.responses

    def denied(*args, **kwargs):
        raise PermissionError("registry access denied")

    monkeypatch.setattr(starlette.responses, "guess_type", denied, raising=False)
    monkeypatch.setattr(starlette.responses, "guess_file_type", denied, raising=False)
    dist = tmp_path / "static"
    (dist / "assets").mkdir(parents=True)
    monkeypatch.setattr("pyruns.web.app._frontend_dist_dir", lambda: dist)
    client = TestClient(create_app(_build_runtime(_make_workspace(tmp_path, "main"))))
    for key, mime in (("index.html", "text/html"), ("theme-init.js", "text/javascript"),
                      ("assets/v-12345678.js", "text/javascript"), ("assets/v-12345678.css", "text/css"),
                      ("pyruns.svg", "image/svg+xml")):
        (dist / key).write_text(key, encoding="utf-8")
        response = client.get("/manager" if key == "index.html" else "/" + key)
        assert response.status_code == 200 and response.text == key
        assert response.headers["content-type"].split(";")[0] == mime


def test_cached_bundles_follow_the_current_interface_after_an_update(tmp_path, monkeypatch):
    dist = tmp_path / "static"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    monkeypatch.setattr("pyruns.web.app._frontend_dist_dir", lambda: dist)
    client = TestClient(create_app(_build_runtime(_make_workspace(tmp_path, "main"))))
    for filename in ("index-a1b2c3d4.js", "index-z9y8x7w6.js"):
        (assets / filename).write_text(filename, encoding="utf-8")
        (dist / "index.html").write_text(f'<script src="/assets/{filename}"></script>', encoding="utf-8")
        for route in ("/", "/monitor", "/index.html"):
            shell = client.get(route)
            assert filename in shell.text
            assert "no-store" in shell.headers["cache-control"]
        bundle = client.get(f"/assets/{filename}")
        assert bundle.text == filename
        assert "immutable" in bundle.headers["cache-control"]
        validated = client.get(f"/assets/{filename}", headers={"If-None-Match": bundle.headers["etag"]})
        assert validated.status_code == 304
        assert validated.headers["cache-control"] == bundle.headers["cache-control"]
    (assets / "plain.js").write_text("plain", encoding="utf-8")
    assert "immutable" not in client.get("/assets/plain.js").headers.get("cache-control", "")
    missing = client.get("/assets/missing-01234567.js")
    assert missing.status_code == 404 and "immutable" not in missing.headers.get("cache-control", "")


def test_unknown_api_get_returns_json_404(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/does-not-exist")

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["detail"] == "Not Found"


def test_frontend_fallback_handles_windows_drive_path(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/C:/Windows/win.ini")

    assert response.status_code == 200
    assert "<title>Pyruns</title>" in response.text


def test_dashboard_endpoint_returns_summary_and_recent_tasks(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    _add_task(workspace, "beta", status="failed")
    _add_task(workspace, "gamma", status="cancelled")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/dashboard")

    assert response.status_code == 200
    payload = response.json()
    assert payload["summary"]["total"] == 3
    assert payload["summary"]["running"] == 1
    assert payload["summary"]["failed"] == 1
    assert payload["summary"]["cancelled"] == 1
    assert payload["recent_tasks"][0]["name"] in {"alpha", "beta", "gamma"}


@pytest.mark.parametrize("include_workspace", [True, False])
def test_dashboard_avoids_unused_and_duplicate_shell_template_reads(tmp_path, include_workspace):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    try:
        runtime.open_shell_workspace()
        for name in ("alpha", "beta", "gamma"):
            runtime.task_generator.create_shell_task(name, "echo example\n")
        runtime.ensure_tasks_loaded()
        client = TestClient(create_app(runtime))
        params = {"refresh": "false", "recent_limit": 1}
        if not include_workspace:
            params["include_workspace"] = "false"
        with patch.object(runtime, "list_templates", wraps=runtime.list_templates) as templates:
            response = client.get("/api/dashboard", params=params)
        assert response.status_code == 200
        payload = response.json()
        assert payload["summary"]["total"] == 3
        assert len(payload["recent_tasks"]) == 1
        assert templates.call_count == int(include_workspace)
        if include_workspace:
            assert payload["template_count"] == 3
            assert len(payload["workspace"]["templates"]) == 3
        else:
            assert "workspace" not in payload
            assert "template_count" not in payload
    finally:
        runtime.shutdown()


def test_tasks_endpoint_can_return_lightweight_summaries(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="completed")
    task_dir = workspace / TASKS_DIR / "alpha"
    long_value = "x" * (DEFAULT_TASK_SUMMARY_SEARCH_TEXT_CHARS + 128)
    update_task_info(
        str(task_dir),
        lambda info: info.update(
            {
                "records": [{"loss": index} for index in range(20)],
                "tracks": [{"loss": list(range(20))}],
                "launch_command": "python train.py --lr 0.01",
                "launch_workdir": "/workspace",
                "launch_started_at": 1773748800.0,
                "launch_run_index": 1,
            }
        ),
    )
    (task_dir / CONFIG_FILENAME).write_text(
        f"payload: {long_value}\ntail_key: tail-value\n",
        encoding="utf-8",
    )
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    full = client.get("/api/tasks", params={"limit": 1, "refresh": True})
    summary = client.get("/api/tasks", params={"limit": 1, "refresh": True, "summary": True})
    matched = client.get(
        "/api/tasks",
        params={"limit": 1, "refresh": True, "summary": True, "query": "tail_key: tail-value"},
    )
    compact = client.get(
        "/api/tasks",
        params={
            "limit": 1,
            "refresh": False,
            "summary": True,
            "compact": True,
            "query": "tail_key: tail-value",
        },
    )

    assert full.status_code == 200
    assert summary.status_code == 200
    assert matched.status_code == 200
    assert compact.status_code == 200
    full_item = full.json()["items"][0]
    summary_item = summary.json()["items"][0]
    assert full_item["config"]
    assert full_item["records"]
    assert full_item["tracks"]
    assert full_item["launch_command"] == "python train.py --lr 0.01"
    assert full_item["launch_workdir"] == "/workspace"
    assert full_item["launch_started_at"] == 1773748800.0
    assert full_item["launch_run_index"] == 1
    assert summary_item["config"] == {}
    assert summary_item["config_text"] == ""
    assert summary_item["records"] == []
    assert summary_item["tracks"] == []
    assert summary_item["preview_text"]
    assert len(summary_item["search_text"]) <= DEFAULT_TASK_SUMMARY_SEARCH_TEXT_CHARS
    assert summary_item["search_text"].startswith("alpha")
    assert "tail_key: tail-value" in summary_item["search_text"]
    assert matched.json()["total"] == 1
    assert matched.json()["items"][0]["name"] == "alpha"
    compact_item = compact.json()["items"][0]
    assert compact_item["name"] == "alpha"
    assert compact_item["search_text"] == ""
    assert compact_item["preview_text"] == ""
    assert compact_item["notes"] == ""
    assert compact_item["env"] == {}
    assert compact_item["start_times"] == []
    assert compact_item["launch_command"] is None
    assert compact_item["launch_workdir"] is None
    assert compact_item["launch_started_at"] is None
    assert compact_item["launch_run_index"] is None
    assert len(compact.content) * 5 < len(summary.content)
    assert matched.json()["status_counts"] == {
        "pending": 0,
        "queued": 0,
        "running": 0,
        "completed": 1,
        "failed": 0,
        "cancelled": 0,
    }


def test_compact_pages_skip_run_history_copies_and_preserve_full_details(tmp_path):
    class UncopiedHistory(list):
        def __deepcopy__(self, memo):
            raise AssertionError("Compact polling must not copy discarded run history")

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="completed")
    histories = {
        "start_times": ["2026-03-17_12-00-00"] * 1000,
        "finish_times": ["2026-03-17_12-00-01"] * 1000,
        "pids": [4242] * 1000,
        "pid_create_times": [1.0] * 1000,
        "run_statuses": ["completed"] * 1000,
        "durations": [1.0] * 1000,
        "exit_codes": [0] * 1000,
        "source_states": ["local"] * 1000,
        "run_environments": [{"host": "localhost", "env": {"RUN_VALUE": "saved"}}] * 1000,
    }
    update_task_info(str(workspace / TASKS_DIR / "alpha"), lambda info: info.update(
        **histories, run_index=1000, env={"SEARCH_VALUE": "needle"}, notes="saved note",
    ))
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    client = TestClient(create_app(runtime))
    try:
        for summary in (False, True):
            response = client.get("/api/tasks", params={"summary": summary, "refresh": False})
            assert response.status_code == 200
            item = response.json()["items"][0]
            assert all(item[field] == values for field, values in histories.items())
        detail = client.get("/api/tasks/alpha", params={"refresh": False})
        assert detail.status_code == 200
        assert all(detail.json()[field] == values for field, values in histories.items())
        compact_full = client.get("/api/tasks", params={"compact": True, "refresh": False})
        assert compact_full.status_code == 200
        assert all(compact_full.json()["items"][0][field] == [] for field in histories)

        search_params = {"query": "needle", "search_field": "env", "refresh": False, "summary": True}
        searched = client.get("/api/tasks", params=search_params).json()
        assert searched["total"] == 1
        with runtime.task_manager._lock:
            cached = runtime.task_manager._tasks_by_name["alpha"]
            for field in histories:
                cached[field] = UncopiedHistory(cached[field])

        for params in ({"refresh": False, "summary": True}, search_params, {**search_params, "stream": True}):
            response = client.get("/api/tasks", params={**params, "compact": True})
            assert response.status_code == 200
            page = (json.loads(response.text.splitlines()[-1])["page"] if params.get("stream") else response.json())
            assert page["total"] == 1
            item = page["items"][0]
            assert all(item[field] == [] for field in histories)
            assert (item["name"], item["status"], item["run_index"]) == ("alpha", "completed", 1000)
            if params.get("query"):
                assert page["status_counts"] == searched["status_counts"]
                assert item["search_matches"] == searched["items"][0]["search_matches"]
                assert item["search_match_count"] == searched["items"][0]["search_match_count"]
            assert len(response.content) < 4000
        assert all(cached[field] == values for field, values in histories.items())
    finally:
        client.close()
        runtime.shutdown()


def test_tasks_endpoint_status_counts_are_global_before_filters_and_pagination(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="completed")
    _add_task(workspace, "beta", status="failed")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get(
        "/api/tasks",
        params={"query": "alpha", "status": "Completed", "offset": 0, "limit": 1},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 1
    assert [item["name"] for item in payload["items"]] == ["alpha"]
    assert payload["status_counts"]["completed"] == 1
    assert payload["status_counts"]["failed"] == 1


@pytest.mark.parametrize("query,field", [("", "all"), ("active-", "name"), ("needle", "log")])
def test_active_task_filter_includes_queued_and_running_in_pages_and_search(tmp_path, query, field):
    workspace = _make_workspace(tmp_path, "main")
    for name, status in (("active-running", "running"), ("active-queued", "queued"), ("active-done", "completed")):
        _add_task(workspace, name, status=status, log_text="needle\n")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    try:
        client = TestClient(create_app(runtime))
        params = {"status": "Active", "query": query, "search_field": field, "limit": 1, "summary": True}
        first = client.get("/api/tasks", params=params)
        second = client.get("/api/tasks", params={**params, "offset": 1})
        assert first.status_code == second.status_code == 200
        pages = [first.json(), second.json()]
        assert {item["name"] for page in pages for item in page["items"]} == {"active-running", "active-queued"}
        assert all(page["total"] == 2 for page in pages)
        assert pages[0]["has_more"] is True and pages[1]["has_more"] is False
        assert all(page["status_counts"]["completed"] == 1 for page in pages)
    finally:
        runtime.shutdown()


def test_compact_task_search_returns_field_context_without_scanning_logs(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", log_text="log-only-token\n")
    task_dir = workspace / TASKS_DIR / "alpha"
    update_task_info(
        str(task_dir),
        lambda info: info.update({"notes": "Owner: Research\nNeeds REVIEW before launch"}),
    )
    save_yaml(
        str(task_dir / CONFIG_FILENAME),
        {"model": {"name": "ResNet50"}, "batch_size": 32},
    )
    client = TestClient(create_app(_build_runtime(workspace)))

    notes_response = client.get(
        "/api/tasks",
        params={"query": "review", "summary": True, "compact": True, "limit": 10},
    )
    config_response = client.get(
        "/api/tasks",
        params={"query": "name: resnet50", "summary": True, "compact": True, "limit": 10},
    )
    log_response = client.get(
        "/api/tasks",
        params={"query": "log-only-token", "summary": True, "compact": True, "limit": 10},
    )

    assert notes_response.status_code == 200
    notes_match = notes_response.json()["items"][0]["search_matches"][0]
    assert notes_response.json()["items"][0]["search_match_count"] == 1
    assert notes_match["field"] == "notes"
    assert notes_match["location"] == "Line 2"
    assert notes_match["snippet"][notes_match["match_start"]:notes_match["match_end"]] == "REVIEW"

    assert config_response.status_code == 200
    config_match = config_response.json()["items"][0]["search_matches"][0]
    assert config_response.json()["items"][0]["search_match_count"] == 1
    assert config_match["field"] == "config"
    assert config_match["location"] == "model.name"
    assert "ResNet50" in config_match["snippet"]

    assert log_response.status_code == 200
    assert log_response.json()["total"] == 0
    assert log_response.json()["items"] == []


@pytest.mark.parametrize("summary,compact", [(False, False), (True, False), (True, True)])
def test_task_search_fields_filter_results_previews_and_pagination(tmp_path, summary, compact):
    workspace = _make_workspace(tmp_path, "main")
    names = {"name": "needle-name", "notes": "by-note", "config": "by-config",
             "script": "by-script", "log": "by-log"}
    for field, name in names.items():
        _add_task(workspace, name, status="completed", log_text="needle\n" if field == "log" else "")
    note_dir = workspace / TASKS_DIR / names["notes"]
    update_task_info(str(note_dir), lambda info: info.update({"notes": "NEEDLE\nsecond-line"}))
    save_yaml(str(workspace / TASKS_DIR / names["config"] / CONFIG_FILENAME), {"model": {"tag": "needle"}})
    script_dir = workspace / TASKS_DIR / names["script"]
    (script_dir / SHELL_CONFIG_FILENAME).write_text("echo needle\n", encoding="utf-8")
    update_task_info(str(script_dir), lambda info: info.update({
        "task_kind": TASK_KIND_SHELL, "config_file": SHELL_CONFIG_FILENAME,
    }))
    _add_task(workspace, "needle-mixed", status="completed", log_text="needle\n")
    mixed_dir = workspace / TASKS_DIR / "needle-mixed"
    update_task_info(str(mixed_dir), lambda info: info.update({"notes": "needle"}))
    save_yaml(str(mixed_dir / CONFIG_FILENAME), {"tag": "needle"})
    _add_task(workspace, "unmatched")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    params = {"query": "needle", "summary": summary, "compact": compact,
              "include_logs": True, "sort": "name_asc", "refresh": False}
    with patch.object(runtime._log_search, "search_many", wraps=runtime._log_search.search_many) as scan:
        for field, name in names.items():
            before = scan.call_count
            response = client.get("/api/tasks", params={**params, "search_field": field})
            assert response.status_code == 200
            page = response.json()
            expected = sorted([name] + (["needle-mixed"] if field != "script" else []))
            assert page["total"] == len(expected)
            assert [task["name"] for task in page["items"]] == expected
            if not summary:
                own_task = next(task for task in page["items"] if task["name"] == name)
                if field == "config":
                    assert own_task["config"] == {"model": {"tag": "needle"}}
                elif field == "script":
                    assert own_task["config_text"] == (script_dir / SHELL_CONFIG_FILENAME).read_bytes().decode("utf-8")
            if summary or field == "log":
                for item in page["items"]:
                    assert item["search_match_count"] == 1
                    assert {m["field"] for m in item["search_matches"]} == {field}
            if field != "log":
                assert scan.call_count == before
            assert page["status_counts"]["pending"] == 1

        # All is the default and pagination/counts cover hits from every source.
        for offset, name in enumerate(sorted([*names.values(), "needle-mixed"])):
            page = client.get("/api/tasks", params={**params, "offset": offset, "limit": 1}).json()
            assert page["total"] == 6
            assert [task["name"] for task in page["items"]] == [name]
            assert page["has_more"] == (offset < 5)

        # Multiline text stays inside one selected field.
        mixed = client.get("/api/tasks", params={**params, "query": "by-log\nneedle", "search_field": "log"}).json()
        assert mixed["total"] == 0
        notes = client.get("/api/tasks", params={**params, "query": "needle\nsecond-line", "search_field": "notes"}).json()
        assert notes["total"] == 1
        assert client.get("/api/tasks", params={**params, "status": "pending", "search_field": "notes"}).json()["total"] == 0
        before = scan.call_count
        assert client.get("/api/tasks", params={**params, "query": "", "search_field": "log"}).json()["total"] == 7
        assert scan.call_count == before
    assert client.get("/api/tasks", params={**params, "search_field": "unknown"}).status_code == 422


@pytest.mark.parametrize("field", ["name", "notes", "config", "script", "env", "log"])
def test_search_match_options_combine_with_each_field(tmp_path, field):
    import itertools

    workspace = _make_workspace(tmp_path, "main")
    text = "Token token tokenize token_1 xToken tokenx"
    name = text.replace(" ", "-") if field == "name" else "source"
    _add_task(workspace, name, log_text=text + "\r\n" if field == "log" else "")
    task_dir = workspace / TASKS_DIR / name
    if field == "notes":
        update_task_info(str(task_dir), lambda info: info.update({"notes": text}))
    elif field == "env":
        update_task_info(str(task_dir), lambda info: info.update({"env": {"SEARCH_PAYLOAD": text}}))
    elif field == "config":
        save_yaml(str(task_dir / CONFIG_FILENAME), {"payload": text})
    elif field == "script":
        (task_dir / SHELL_CONFIG_FILENAME).write_text(f"echo {text}\n", encoding="utf-8")
        update_task_info(str(task_dir), lambda info: info.update({"task_kind": TASK_KIND_SHELL, "config_file": SHELL_CONFIG_FILENAME}))
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    for match_case, whole_word, use_regex in itertools.product([False, True], repeat=3):
        params = {"query": "Tok[e]n" if use_regex else "Token", "include_logs": True,
                  "search_field": field, "match_case": match_case, "whole_word": whole_word, "use_regex": use_regex}
        response = client.get("/api/tasks", params=params)
        assert response.status_code == 200, response.text
        item = response.json()["items"][0]
        if field == "config":
            assert item["config"] == {"payload": text}
        elif field == "script":
            assert item["config_text"] == (task_dir / SHELL_CONFIG_FILENAME).read_bytes().decode("utf-8")
        expected = (1 if match_case else 2) if whole_word else (2 if match_case else 6)
        assert item["search_match_count"] == expected
        assert {match["field"] for match in item["search_matches"]} == {field}
        assert all(match["snippet"][match["match_start"]:match["match_end"]] in {"token", "Token"} for match in item["search_matches"])
        params["search_field"] = "all"
        assert client.get("/api/tasks", params=params).json()["items"][0]["search_match_count"] == expected
    if field == "env":
        # Env key/value syntax is searchable, including the metadata-only API.
        response = client.get("/api/tasks", params={"query": "SEARCH_PAYLOAD=Token", "search_field": "env", "summary": True})
        assert response.json()["total"] == 1


def test_config_search_keeps_empty_fields_and_yaml_scalar_values(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "source")
    save_yaml(str(workspace / TASKS_DIR / "source" / CONFIG_FILENAME), {
        "empty": {}, "nested": {"empty": {}}, "device": None, "enabled": True,
        "values": [None, False], "_meta_internal": {"hidden": "excluded"},
    })
    client = TestClient(create_app(_build_runtime(workspace)))
    for query, count in [("empty: {}", 2), ("nested.empty: {}", 1), ("device: null", 1),
                         ("enabled: true", 1), ("values: [null, false]", 1), ("excluded", 0)]:
        for field, include_logs, match_case in [("all", False, False), ("all", True, True), ("config", False, True)]:
            response = client.get("/api/tasks", params={
                "query": query, "search_field": field, "include_logs": include_logs,
                "match_case": match_case, "summary": True, "refresh": False,
            })
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["total"] == bool(count), (query, field, result)
            if count:
                assert result["items"][0]["search_match_count"] == count
                assert {match["field"] for match in result["items"][0]["search_matches"]} == {"config"}


@pytest.mark.parametrize("query", ["İ\ni\u0307", "i\u0307\nİ"])
def test_unicode_multiline_query_does_not_combine_metadata_and_logs(tmp_path, query):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "partial", log_text="i\u0307\n")
    _add_task(workspace, "complete", log_text=query + "\n")
    update_task_info(str(workspace / TASKS_DIR / "partial"), lambda info: info.update({"notes": "İ"}))
    client = TestClient(create_app(_build_runtime(workspace)))
    for _ in range(2):
        result = client.get("/api/tasks", params={"query": query, "include_logs": True}).json()
        assert [item["name"] for item in result["items"]] == ["complete"]
        assert result["items"][0]["search_match_count"] == 1


def test_log_search_error_identifies_failed_file_without_labeling_first_task(tmp_path, monkeypatch):
    from pyruns.utils import log_search

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "a-healthy", log_text="needle\n")
    _add_task(workspace, "z-missing", log_text="needle\n")
    original = log_search._ripgrep_events

    def remove_before_read(*args):
        if "z-missing" in args[1] or any("z-missing" in path for path in args[0]):
            (workspace / TASKS_DIR / "z-missing" / "run_logs" / "run1.log").unlink()
        yield from original(*args)

    monkeypatch.setattr(log_search, "_ripgrep_events", remove_before_read)
    client = TestClient(create_app(_build_runtime(workspace)))
    response = client.get("/api/tasks", params={"query": "needle", "search_field": "log", "sort": "name_asc"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert [item["name"] for item in result["items"]] == ["a-healthy"]
    assert len(result["search_errors"]) == 1
    assert "z-missing" in result["search_errors"][0]
    assert "a-healthy" not in result["search_errors"][0]


@pytest.mark.parametrize("field", ["notes", "log"])
def test_invalid_and_slow_regex_report_errors_and_release_search_slots(tmp_path, monkeypatch, field):
    from pyruns.utils import search_query

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "source", log_text="A" * 3000 + "!\n")
    update_task_info(str(workspace / TASKS_DIR / "source"), lambda info: info.update({"notes": "A" * 3000 + "!"}))
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    params = {"search_field": field, "include_logs": True, "use_regex": True}
    invalid = client.get("/api/tasks", params={**params, "query": "("})
    assert invalid.status_code == 422
    assert "Invalid regular expression" in invalid.json()["detail"]
    monkeypatch.setattr(search_query, "REGEX_TIMEOUT_SECONDS", 0.001)
    timed_out = client.get("/api/tasks", params={**params, "query": "(A|AA)+$"})
    if field == "log":
        # Ripgrep's default regex engine handles this pattern in linear time.
        assert timed_out.status_code == 200
        assert timed_out.json()["total"] == 0
    else:
        assert timed_out.status_code == 422
        assert "too long" in timed_out.json()["detail"]
    assert client.get("/api/tasks", params={**params, "query": "A", "use_regex": False}).json()["total"] == 1
    assert runtime._log_search.slots.acquire(blocking=False)
    assert runtime._log_search.slots.acquire(blocking=False)
    runtime._log_search.slots.release()
    runtime._log_search.slots.release()


@pytest.mark.parametrize("summary", [False, True])
def test_task_search_only_copies_payloads_for_returned_page(tmp_path, summary):
    class UncopiedHistory(list):
        def __deepcopy__(self, memo):
            raise AssertionError("Search must not copy run history outside its result page")

    workspace = _make_workspace(tmp_path, "main")
    for name in ("needle-a", "needle-b", "other"):
        _add_task(workspace, name)
    runtime = _build_runtime(workspace)
    runtime.ensure_tasks_loaded(full_refresh=False)
    manager = runtime.task_manager
    with manager._lock:
        manager._tasks_by_name["needle-a"]["run_environments"] = [{"host": "original"}]
        for name in ("needle-b", "other"):
            manager._tasks_by_name[name]["run_environments"] = UncopiedHistory([{"host": "large-history"}])

    page = runtime.search_tasks(query="needle", search_field="name", sort_mode="name_asc", limit=1,
                                include_logs=False, summary=summary, cancelled=threading.Event())
    assert page.total == 2 and page.has_more
    assert [task["name"] for task in page.items] == ["needle-a"]
    page.items[0]["run_environments"][0]["host"] = "changed"
    assert manager.get_task("needle-a")["run_environments"] == [{"host": "original"}]


@pytest.mark.parametrize("summary", [False, True])
@pytest.mark.parametrize("field", ["notes", "all"])
@pytest.mark.parametrize("sort_mode,expected", [
    ("priority", ["keep-10", "keep-01", "keep-1", "keep-3", "keep-2"]),
    ("manual", ["keep-10", "keep-01", "keep-1", "keep-3", "keep-2"]),
    ("activity_desc", ["keep-10", "keep-2", "keep-01", "keep-1", "keep-3"]),
    ("activity_asc", ["keep-10", "keep-3", "keep-01", "keep-1", "keep-2"]),
    ("name_asc", ["keep-10", "keep-01", "keep-1", "keep-2", "keep-3"]),
    ("name_desc", ["keep-10", "keep-3", "keep-2", "keep-01", "keep-1"]),
])
def test_metadata_search_preserves_sort_pagination_counts_and_payloads(tmp_path, summary, field, sort_mode, expected):
    rows = [
        ("keep-2", "completed", 2, 4, False),
        ("drop-1", "completed", "nan", 5, True),
        ("keep-01", "running", 0, 3, False),
        ("keep-1", "running", 0, 3, False),
        ("keep-10", "failed", 99, 1, True),
        ("keep-3", "pending", 1, 2, False),
        ("drop-2", "cancelled", 3, 6, False),
    ]
    workspace = _make_workspace(tmp_path, "main")
    for name, *_ in rows:
        _add_task(workspace, name)
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    try:
        runtime.ensure_tasks_loaded(full_refresh=False)
        manager = runtime.task_manager
        with manager._lock:
            for name, status, order, activity, pinned in rows:
                timestamp = f"2026-01-01_00-00-0{activity}"
                manager._tasks_by_name[name].update({
                    "status": status, "task_order": order, "pinned": pinned,
                    "created_at": timestamp, "start_times": [timestamp], "finish_times": [],
                    "notes": "Needle7\nsecond" if name.startswith("keep") else "Needle7",
                    "env": {"SAVED": "original"}, "search_text": "", "records": [{"loss": 0.1}],
                })
            manager.tasks = [manager._tasks_by_name[name] for name, *_ in rows]
            manager._rebuild_indexes_locked()
        options = {"match_case": True, "use_regex": True} if field == "all" else {}
        query = "Needle[0-9]\nsecond" if field == "all" else "needle7\nsecond"
        args = dict(query=query, search_field=field, include_logs=field != "all", sort_mode=sort_mode,
                    summary=summary, refresh=False, cancelled=threading.Event(), **options)
        counts = {"pending": 1, "queued": 0, "running": 2, "completed": 2, "failed": 1, "cancelled": 1}
        with patch.object(runtime._log_search, "search_many", side_effect=AssertionError("metadata search read logs")):
            for offset in (0, 1, 4, 9):
                page = runtime.search_tasks(offset=offset, limit=2, **args)
                assert [task["name"] for task in page.items] == expected[offset:offset + 2]
                assert page.total == 5 and page.has_more == (offset + len(page.items) < 5)
                assert page.status_counts == counts and page.search_errors == []
                for item in page.items:
                    assert item["search_match_count"] == 1
                    assert {match["field"] for match in item["search_matches"]} == {"notes"}
                    assert item["notes"] == "Needle7\nsecond"
                    assert item["records"] == ([] if summary else [{"loss": 0.1}])
                    item["env"]["SAVED"] = "changed"
                    assert manager.get_task(item["name"])["env"] == {"SAVED": "original"}
            running = runtime.search_tasks(status="running", **args)
            assert [task["name"] for task in running.items] == ["keep-01", "keep-1"]
            assert running.total == 2 and running.status_counts == counts
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("kind", ["config", "shell"])
def test_metadata_search_all_keeps_uncached_payload_sources(tmp_path, kind):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "source")
    task_dir = workspace / TASKS_DIR / "source"
    if kind == "shell":
        (task_dir / SHELL_CONFIG_FILENAME).write_text("echo needle\n", encoding="utf-8")
        update_task_info(str(task_dir), lambda info: info.update({
            "task_kind": TASK_KIND_SHELL, "config_file": SHELL_CONFIG_FILENAME,
        }))
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    try:
        runtime.ensure_tasks_loaded(full_refresh=False)
        with runtime.task_manager._lock:
            runtime.task_manager._tasks_by_name["source"]["search_text"] = ""
        page = runtime.search_tasks(query="echo needle" if kind == "shell" else "model: tiny",
                                    include_logs=False, summary=True, refresh=False, cancelled=threading.Event())
        assert page.total == 1 and page.items[0]["name"] == "source"
        assert page.items[0]["search_match_count"] == 1
        assert {match["field"] for match in page.items[0]["search_matches"]} == {
            "script" if kind == "shell" else "config",
        }
    finally:
        runtime.shutdown()


def test_all_search_counts_both_metadata_and_log_matches(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "metadata-match", log_text="needle-in-notes\n")
    _add_task(workspace, "metadata-only", log_text="unrelated\n")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    try:
        runtime.ensure_tasks_loaded(full_refresh=False)
        with runtime.task_manager._lock:
            for name in ("metadata-match", "metadata-only"):
                runtime.task_manager._tasks_by_name[name]["notes"] = "needle-in-notes"
                runtime.task_manager._tasks_by_name[name]["search_text"] = (
                    f"{name}\nneedle-in-notes"
                )
            runtime.task_manager._rebuild_indexes_locked()
        with patch.object(runtime._log_search, "search_many", wraps=runtime._log_search.search_many) as search:
            page = runtime.search_tasks(
                query="needle-in-notes", search_field="all", include_logs=True,
                refresh=False, cancelled=threading.Event(), sort_mode="name_asc", limit=1,
            )
            assert [task["name"] for task in page.items] == ["metadata-match"]
            assert page.total == 2
            assert search.call_count == 2
            assert page.items[0]["search_match_count"] == 2
            assert {match["field"] for match in page.items[0]["search_matches"]} == {"notes", "log"}
    finally:
        runtime.shutdown()


def test_all_search_does_not_join_query_lines_across_fields(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "mixed-match", log_text="from-log\n")
    task_dir = workspace / TASKS_DIR / "mixed-match"
    update_task_info(str(task_dir), lambda info: info.update({"notes": "from-notes"}))
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    try:
        with patch.object(runtime._log_search, "search_many", wraps=runtime._log_search.search_many) as search:
            page = runtime.search_tasks(
                query="from-notes\nfrom-log", search_field="all", include_logs=True,
                refresh=False, cancelled=threading.Event(), sort_mode="name_asc",
            )
            assert page.total == 0
            assert search.call_count == 1
            assert page.items == []
    finally:
        runtime.shutdown()


def test_search_limit_is_shared_across_fields_and_stream_reports_truncation(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    for name in ("needle-a", "needle-b"):
        _add_task(workspace, name, log_text="needle\n" * 4)
        update_task_info(str(workspace / TASKS_DIR / name), lambda info: info.update({"notes": "needle"}))
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    with TestClient(create_app(runtime)) as client:
        params = {"query": "needle", "include_logs": True, "sort": "name_asc", "refresh": False}
        for maximum, expected in [(3, 3), (0, 12), (3, 3)]:
            response = client.get("/api/tasks", params={**params, "max_results": maximum, "stream": True})
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("application/x-ndjson")
            events = [json.loads(line) for line in response.text.splitlines()]
            assert events[-1]["type"] == "complete"
            page = events[-1]["page"]
            assert sum(item["search_match_count"] for item in page["items"]) == expected
            assert page["search_limit_hit"] is bool(maximum)
            assert page["search_complete"] is not bool(maximum)
            assert page["total"] == (1 if maximum else 2)
        invalid = client.get("/api/tasks", params={**params, "query": "(", "use_regex": True, "stream": True})
        error = json.loads(invalid.text)
        assert error["type"] == "error" and error["status"] == 422


@pytest.mark.parametrize("batch_size,warm_late_file", [(1, False), (7, False), (128, False), (128, True)])
def test_mixed_search_limit_is_consistent_for_normal_and_streaming_responses(tmp_path, monkeypatch, batch_size, warm_late_file):
    import pyruns.web.runtime as runtime_module

    monkeypatch.setattr(runtime_module, "_LOG_SEARCH_TASK_BATCH_SIZE", batch_size)
    workspace = _make_workspace(tmp_path, "main")
    names = [f"needle-{index:03d}" for index in range(70)]
    for name in names:
        _add_task(workspace, name, log_text="needle\n")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    if warm_late_file:
        runtime._log_search.search(str(workspace / TASKS_DIR / names[-1]), "needle", threading.Event())
    with TestClient(create_app(runtime)) as client:
        params = {"query": "needle", "include_logs": True, "sort": "name_asc", "refresh": False,
                  "max_results": 66, "limit": 70, "summary": True}
        expected = None
        # Check both response transports before and after the log cache warms.
        for stream in (False, True, False, True):
            response = client.get("/api/tasks", params={**params, "stream": stream})
            assert response.status_code == 200
            if stream:
                event = json.loads(response.text.splitlines()[-1])
                assert event["type"] == "complete"
                page = event["page"]
            else:
                page = response.json()
            assert page["total"] == 33
            assert [task["name"] for task in page["items"]] == names[:33]
            assert all(task["search_match_count"] == 2 for task in page["items"])
            assert all({match["field"] for match in task["search_matches"]} == {"name", "log"}
                       for task in page["items"])
            assert page["search_limit_hit"] and not page["search_complete"]
            assert not page["search_errors"]
            if expected is None:
                expected = page
            assert page == expected


@pytest.mark.parametrize("cancel", [False, True])
def test_search_publishes_matches_before_file_finishes_and_can_cancel(tmp_path, monkeypatch, cancel):
    from concurrent.futures import CancelledError, ThreadPoolExecutor
    from pyruns.utils import log_search

    workspace = _make_workspace(tmp_path, "main")
    for name in ("first", "second"):
        _add_task(workspace, name, log_text="needle\nneedle\n")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    cancelled, entered, release = threading.Event(), threading.Event(), threading.Event()
    pages = []
    original = log_search._ripgrep_events

    def scan(*args):
        events = original(*args)
        try:
            for event in events:
                yield event
                if event["type"] == "match" and not entered.is_set():
                    entered.set()
                    assert release.wait(5)
        finally:
            events.close()

    monkeypatch.setattr(log_search, "_ripgrep_events", scan)
    try:
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(runtime.search_tasks, query="needle", search_field="log", sort_mode="name_asc",
                                  cancelled=cancelled, on_progress=pages.append)
            try:
                assert entered.wait(5)
                assert not pending.done()
                assert pages[0].total == 1 and not pages[0].search_complete
                assert [task["name"] for task in pages[0].items] == ["first"]
                assert pages[0].items[0]["search_match_count"] == 1
            finally:
                if cancel:
                    cancelled.set()
                release.set()
            if cancel:
                with pytest.raises(CancelledError):
                    pending.result(timeout=5)
            else:
                final = pending.result(timeout=5)
                assert final.total == 2 and final.search_complete
                assert [task["search_match_count"] for task in final.items] == [2, 2]
                # Later matches must not mutate a page already sent to the client.
                assert pages[0].items[0]["search_match_count"] == 1
                assert len(pages[0].items[0]["search_matches"]) == 1
        assert runtime._log_search.slots.acquire(blocking=False)
        runtime._log_search.slots.release()
    finally:
        release.set()
        runtime.shutdown()


def test_search_stream_publishes_metadata_before_logs_and_keeps_pagination(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    for name in ("a-needle", "b-needle", "c-needle"):
        _add_task(workspace, name, log_text="needle\n")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    pages = []
    scan = runtime._log_search.search_many

    def check_progress(dirs, *args, **kwargs):
        if len(dirs) == 1:
            assert pages[0].total == 1  # Metadata arrived before any log I/O.
        return scan(dirs, *args, **kwargs)

    monkeypatch.setattr(runtime._log_search, "search_many", check_progress)
    try:
        final = runtime.search_tasks(query="needle", sort_mode="name_asc", offset=1, limit=1,
                                     cancelled=threading.Event(), on_progress=pages.append)
        assert final.total == 3 and final.has_more and final.search_complete
        assert [task["name"] for task in final.items] == ["b-needle"]
        assert final.items[0]["search_match_count"] == 2
        assert pages[0].items == [] and pages[0].total == 1
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("use_regex", [False, True])
def test_metadata_search_rejects_results_after_workspace_switch(tmp_path, monkeypatch, use_regex):
    from concurrent.futures import ThreadPoolExecutor
    from pyruns.core import task_manager as manager_module
    from pyruns.web import runtime as runtime_module

    first = _make_workspace(tmp_path, "first")
    second = _make_workspace(tmp_path, "second")
    _add_task(first, "needle-first")
    _add_task(second, "needle-second")
    runtime = _build_runtime(first, owns_task_lifecycle=False)
    entered = threading.Event()
    release = threading.Event()
    module, function = ((runtime_module, "task_search_found") if use_regex
                        else (manager_module, "build_task_search_result"))
    original = getattr(module, function)

    def blocked_match(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, function, blocked_match)
    try:
        with ThreadPoolExecutor(2) as pool:
            pending = pool.submit(runtime.search_tasks, query="needle", search_field="name",
                                  use_regex=use_regex, cancelled=threading.Event())
            try:
                assert entered.wait(5)
                retired = runtime.task_manager
                assert bool(retired._search_view_cache) is use_regex
                pool.submit(runtime.change_run_root, str(second)).result(timeout=5)
                assert not retired._search_view_cache
            finally:
                release.set()
            with pytest.raises(runtime_module.WorkspaceChangedError):
                pending.result(timeout=5)
    finally:
        release.set()
        runtime.shutdown()


def test_literal_name_search_copies_only_the_page_and_preserves_match_budget(tmp_path, monkeypatch):
    from concurrent.futures import CancelledError
    from unittest.mock import patch

    workspace = _make_workspace(tmp_path, "main")
    for name in ("abc1", "abc2", "abc3", "other"):
        _add_task(workspace, name)
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    cancelled = threading.Event()
    try:
        manager = runtime.ensure_tasks_loaded()
        for index in (1, 2, 3):
            manager._tasks_by_name[f"abc{index}"]["display_name"] = f"测试AbC{index}测试aBc"
        options = dict(query="测试ABC", search_field="name", status="pending", refresh=False,
                       sort_mode="name_asc", sources={"shared"}, offset=1, limit=1, cancelled=cancelled)
        with patch.object(manager, "_snapshot_task_for_api", wraps=manager._snapshot_task_for_api) as snapshot:
            page = runtime.search_tasks(**options)
            assert snapshot.call_count == 1
            assert not manager._search_view_cache
        assert page.total == 3 and page.has_more and page.status_counts["pending"] == 4
        assert page.items[0]["name"] == "abc2"
        assert page.items[0]["search_match_count"] == 2
        assert page.items[0]["search_matches"] == runtime.search_tasks(**options, use_regex=True).items[0]["search_matches"]
        capped = runtime.search_tasks(**options, max_results=3)
        assert capped.total == 2 and not capped.has_more and capped.search_limit_hit
        assert not capped.search_complete and capped.items[0]["search_match_count"] == 1
        assert capped.items[0]["search_matches"] == page.items[0]["search_matches"][:1]
        assert runtime.search_tasks(**{**options, "sources": {"local"}}).total == 0
        cancelled.set()
        with pytest.raises(CancelledError):
            runtime.search_tasks(**options)
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("summary,compact", [(False, False), (True, False), (True, True)])
def test_search_serializes_captured_task_if_deleted_during_matching(tmp_path, monkeypatch, summary, compact):
    from pyruns.web import runtime as runtime_module

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "source")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    runtime.ensure_tasks_loaded(full_refresh=False)
    manager = runtime.task_manager
    with manager._lock:
        manager.tasks[0].update({"notes": "needle", "env": {"SAVED": "original"},
                                 "start_times": ["2026-01-01_00-00-01"]})
    original = runtime_module.task_search_found

    def delete_while_matching(task, *args, **kwargs):
        with manager._lock:
            manager.tasks.clear()
            manager._rebuild_indexes_locked()
        return original(task, *args, **kwargs)

    monkeypatch.setattr(runtime_module, "task_search_found", delete_while_matching)
    try:
        page = runtime.search_tasks(query="needle", search_field="notes", summary=summary, compact=compact,
                                    refresh=False, cancelled=threading.Event())
        assert page.total == 1
        item = page.items[0]
        assert item["name"] == "source" and item["search_match_count"] == 1
        assert item["env"] == ({} if compact else {"SAVED": "original"})
        assert item["start_times"] == ([] if compact else ["2026-01-01_00-00-01"])
        json.dumps(item)  # No private mapping wrappers escape the API.
        assert not manager._search_view_cache
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("summary,compact", [(False, False), (True, False), (True, True)])
def test_search_does_not_merge_matches_into_same_name_replacement(tmp_path, monkeypatch, summary, compact):
    from pyruns.web import runtime as runtime_module

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "source")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    runtime.ensure_tasks_loaded(full_refresh=False)
    manager = runtime.task_manager
    with manager._lock:
        task = manager._tasks_by_name["source"]
        task.update({"notes": "old needle", "search_text": "source\nold needle"})
        manager._rebuild_indexes_locked()

    original = runtime_module.task_search_found

    def replace_after_capture(captured, *args, **kwargs):
        with manager._lock:
            replacement = dict(manager._tasks_by_name["source"])
            replacement.update({
                "notes": "new value",
                "search_text": "source\nnew value",
                "_info_signature": (999, 999, 999, 999, 999),
            })
            manager.tasks = [replacement]
            manager._rebuild_indexes_locked()
        monkeypatch.setattr(runtime_module, "task_search_found", original)
        return original(captured, *args, **kwargs)

    monkeypatch.setattr(runtime_module, "task_search_found", replace_after_capture)
    try:
        page = runtime.search_tasks(
            query="needle", search_field="notes", include_logs=False,
            refresh=False, cancelled=threading.Event(), summary=summary, compact=compact,
        )
        assert page.total == 1
        item = page.items[0]
        assert item["notes"] == ("" if compact else "old needle")
        assert item["search_matches"][0]["snippet"] == "old needle"
    finally:
        runtime.shutdown()


def test_concurrent_log_searches_keep_per_query_contexts_separate(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "source", log_text="first-query\nsecond-query\n")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    runtime.ensure_tasks_loaded(full_refresh=False)
    barrier = threading.Barrier(2)
    original = runtime._log_search.search_many

    def search(*args, **kwargs):
        barrier.wait(timeout=5)
        return original(*args, **kwargs)

    monkeypatch.setattr(runtime._log_search, "search_many", search)
    try:
        with ThreadPoolExecutor(2) as pool:
            pending = [pool.submit(runtime.search_tasks, query=query, search_field="log", refresh=False,
                                   cancelled=threading.Event()) for query in ("first-query", "second-query")]
            for query, future in zip(("first-query", "second-query"), pending):
                page = future.result(timeout=5)
                assert page.total == 1
                item = page.items[0]
                assert item["search_match_count"] == 1
                assert item["search_matches"][0]["snippet"].rstrip("\r") == query
        assert "_log_search_result" not in runtime.task_manager._get_task_search_views()["source"]
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("summary", [False, True])
def test_task_list_only_copies_payloads_for_returned_page(tmp_path, summary):
    class UncopiedHistory(list):
        def __deepcopy__(self, memo):
            raise AssertionError("List must not copy run history outside its result page")

    workspace = _make_workspace(tmp_path, "main")
    for name in ("first", "second", "third"):
        _add_task(workspace, name)
    runtime = _build_runtime(workspace)
    runtime.ensure_tasks_loaded(full_refresh=False)
    manager = runtime.task_manager
    with manager._lock:
        manager._tasks_by_name["first"]["run_environments"] = [{"host": "original"}]
        for name in ("second", "third"):
            manager._tasks_by_name[name]["run_environments"] = UncopiedHistory([{"host": "large-history"}])

    page = runtime.list_tasks(sort_mode="name_asc", limit=1, refresh=False, summary=summary)
    assert page.total == 3 and page.has_more
    assert [task["name"] for task in page.items] == ["first"]
    page.items[0]["run_environments"][0]["host"] = "changed"
    assert manager.get_task("first")["run_environments"] == [{"host": "original"}]


@pytest.mark.parametrize("include_logs", [False, True], ids=["list", "search"])
def test_task_pages_preserve_unicode_names_and_oversized_timestamps(tmp_path, include_logs):
    workspace = _make_workspace(tmp_path, "main")
    for name in ("run10", "run2", "²", "①"):
        _add_task(workspace, name)
        update_task_info(str(workspace / TASKS_DIR / name), lambda info, name=name: info.update(
            notes="needle", pinned=name == "²",
            created_at="9" * 5000 if name == "run10" else "2026-03-17_12-00-00",
        ))
    runtime = _build_runtime(workspace)
    orders = {
        "priority": ["²", "run2", "①", "run10"],
        "manual": ["²", "run2", "①", "run10"],
        "activity_desc": ["²", "run2", "①", "run10"],
        "activity_asc": ["²", "run10", "run2", "①"],
        "name_asc": ["²", "run2", "run10", "①"],
        "name_desc": ["²", "①", "run10", "run2"],
    }
    with TestClient(create_app(runtime)) as client:
        for sort_mode, expected in orders.items():
            names = []
            for offset in (0, 2):
                response = client.get("/api/tasks", params={
                    "query": "needle", "search_field": "notes", "include_logs": include_logs,
                    "sort": sort_mode, "summary": True, "offset": offset, "limit": 2, "refresh": False,
                })
                assert response.status_code == 200
                page = response.json()
                assert page["total"] == 4 and page["status_counts"]["pending"] == 4
                assert page["has_more"] is (offset == 0) and not page["search_errors"]
                names.extend(task["name"] for task in page["items"])
            assert names == expected
    assert load_task_info(str(workspace / TASKS_DIR / "run10"))["created_at"] == "9" * 5000


def test_full_task_page_loads_curves_only_for_selected_tasks_without_registry_lock(tmp_path, monkeypatch):
    from pyruns.utils import track_store
    from pyruns.utils.info_io import append_task_track, update_task_metadata

    monkeypatch.setattr(track_store, "INLINE_TRACK_POINTS", 4)
    workspace = _make_workspace(tmp_path, "main")
    for name in ("first", "second", "third"):
        _add_task(workspace, name, status="completed")
        update_task_info(str(workspace / TASKS_DIR / name), lambda info: info.update(tracks=[{"loss": [0, 1, 2, 3]}]))
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    runtime.ensure_tasks_loaded(full_refresh=False)
    manager = runtime.task_manager
    original_read = track_store.read_tracks
    reads = []

    def read(task_dir, *args, **kwargs):
        acquired = []

        def check_lock():
            if manager._lock.acquire(timeout=1):
                acquired.append(True)
                manager._lock.release()

        checker = threading.Thread(target=check_lock)
        checker.start()
        checker.join(timeout=2)
        assert acquired == [True], "curve I/O held the manager lock"
        reads.append(Path(task_dir).name)
        return original_read(task_dir, *args, **kwargs)

    monkeypatch.setattr(track_store, "read_tracks", read)
    client = TestClient(create_app(runtime))
    response = client.get("/api/tasks", params={"sort": "name_asc", "offset": 1, "limit": 1, "refresh": False})
    assert response.status_code == 200
    page = response.json()
    assert page["total"] == 3 and page["has_more"]
    assert page["items"][0]["name"] == "second"
    assert page["items"][0]["tracks"] == [{"loss": [0, 1, 2, 3]}]
    assert reads == ["second"]
    assert client.get("/api/tasks", params={"offset": 10, "refresh": False}).json()["items"] == []
    assert reads == ["second"]

    # External appends must stay within the captured snapshot's run history.
    task_dir = str(workspace / TASKS_DIR / "second")
    append_task_track(task_dir, {"loss": 4}, run_index=1)
    update_task_metadata(task_dir, lambda info: info.update(
        status="running", run_index=2, start_times=["first-start", "second-start"],
        records=[{"loss": 0.1}, {"loss": 0.9}],
    ))
    append_task_track(task_dir, {"loss": 9}, run_index=2)
    cached = client.get("/api/tasks/second", params={"refresh": False}).json()
    assert cached["status"] == "completed" and cached["run_index"] == 1
    assert cached["tracks"] == [{"loss": [0, 1, 2, 3, 4]}]
    assert manager.get_task_page(offset=1, limit=1, sort_mode="name_asc")[0][0] == cached

    # A pruned generation reloads the complete metadata snapshot with its curves.
    update_task_info(task_dir, lambda info: info.update(tracks=[{"loss": [7]}, {"loss": [8]}]))
    replaced = client.get("/api/tasks/second", params={"refresh": False}).json()
    assert replaced["status"] == "running" and replaced["run_index"] == 2
    assert replaced["start_times"] == ["first-start", "second-start"]
    assert replaced["records"] == [{"loss": 0.1}, {"loss": 0.9}]
    assert replaced["tracks"] == [{"loss": [7]}, {"loss": [8]}]
    assert not replaced["_load_error"]
    assert manager.get_task("second", summary=True)["status"] == "completed"
    assert TaskManager.serialize_task(manager._tasks_by_name["second"]) == replaced
    assert manager.get_task_page(offset=1, limit=1, sort_mode="name_asc")[0][0] == replaced
    refreshed = client.get("/api/tasks/second", params={"refresh": True}).json()
    assert refreshed["status"] == "running" and refreshed["run_index"] == 2
    assert refreshed["start_times"] == ["first-start", "second-start"]
    assert refreshed["records"] == [{"loss": 0.1}, {"loss": 0.9}]
    assert refreshed["tracks"] == [{"loss": [7]}, {"loss": [8]}]
    assert not refreshed["_load_error"]


@pytest.mark.parametrize("include_tracks", [True, False])
@pytest.mark.parametrize("operation", ["pin", "notes", "env", "rename", "reorder", "delete"])
def test_control_updates_skip_curves_until_the_requested_response(tmp_path, operation, include_tracks):
    from pyruns.utils import track_store

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "metrics", status="completed")
    task_dir = workspace / TASKS_DIR / "metrics"
    values = list(range(track_store.INLINE_TRACK_POINTS))
    update_task_info(str(task_dir), lambda info: info.update(tracks=[{"loss": values}]))
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    client = TestClient(create_app(runtime))
    params = {} if include_tracks else {"include_tracks": False}
    calls = {
        "pin": lambda: client.post("/api/tasks/metrics/pin", params=params, json={"pinned": True}),
        "notes": lambda: client.patch("/api/tasks/metrics/notes", params=params,
                                     json={"notes": "saved", "expected_notes": ""}),
        "env": lambda: client.patch("/api/tasks/metrics/env", params=params,
                                   json={"env": {"DATA": "saved"}, "expected_env": {}}),
        "rename": lambda: client.post("/api/tasks/metrics/rename", params=params, json={"new_name": "renamed"}),
        "reorder": lambda: client.post("/api/tasks/reorder", params=params, json={"items": [{"name": "metrics"}]}),
        "delete": lambda: client.post("/api/tasks/batch/delete", json={"task_names": ["metrics"]}),
    }
    try:
        with patch.object(track_store, "read_tracks", wraps=track_store.read_tracks) as read:
            response = calls[operation]()
        assert response.status_code == 200, response.text
        assert read.call_count == (0 if operation == "delete" or not include_tracks else 1)
        payload = response.json()
        if operation == "delete":
            assert payload["deleted"] == ["metrics"]
        else:
            result = payload["items"][0] if operation == "reorder" else payload["task"]
            assert result["tracks"] == ([{"loss": values}] if include_tracks else [])
            assert not result["_load_error"]
            assert result["config"] == {"lr": 0.01, "model": "tiny"}
            field, expected = {
                "pin": ("pinned", True), "notes": ("notes", "saved"),
                "env": ("env", {"DATA": "saved"}), "rename": ("name", "renamed"),
                "reorder": ("task_order", 0),
            }[operation]
            assert result[field] == expected
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("external", [False, True], ids=["inline", "sqlite"])
def test_task_detail_can_skip_curves_without_copying_them_or_losing_other_fields(tmp_path, external):
    from pyruns.utils import track_store

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "metrics", status="completed")
    values = list(range(track_store.INLINE_TRACK_POINTS if external else 3))
    update_task_info(str(workspace / TASKS_DIR / "metrics"), lambda info: info.update(
        tracks=[{"loss": values}], records=[{"score": 0.9}], env={"DATA": "saved"},
    ))
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    client = TestClient(create_app(runtime))

    class UnusedCurves(list):
        def __deepcopy__(self, _memo):
            pytest.fail("excluded inline curves were copied")

    try:
        full = client.get("/api/tasks/metrics").json()
        assert full["tracks"] == [{"loss": values}]
        assert full["records"] == [{"score": 0.9}]
        cached = runtime.task_manager._tasks_by_name["metrics"]
        cached["tracks"] = UnusedCurves(cached["tracks"])
        with patch.object(track_store, "read_tracks", side_effect=AssertionError("excluded curves were read")) as read:
            response = client.get("/api/tasks/metrics", params={"refresh": False, "include_tracks": False})
            assert response.status_code == 200
            assert response.json() == {**full, "tracks": []}
            assert TaskManager.serialize_task(cached, include_tracks=False) == {**full, "tracks": []}
            summary = runtime.task_manager.get_task("metrics", summary=True, include_tracks=False)
            assert summary["tracks"] == [] and summary["records"] == []
            read.assert_not_called()
        assert list(cached["tracks"]) == ([{}] if external else [{"loss": values}])
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("include_logs", [False, True], ids=["metadata", "log-search"])
def test_search_api_honors_refresh_for_externally_created_tasks(tmp_path, include_logs):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "first")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    assert runtime.list_tasks(summary=True).total == 1

    _add_task(workspace, "second")
    with runtime.task_manager._lock:
        runtime.task_manager._last_ui_refresh_time = time.monotonic() + 60
        runtime.task_manager._last_payload_refresh_time = time.monotonic() + 60
    params = {"query": "second", "search_field": "name", "include_logs": include_logs, "summary": True}
    assert client.get("/api/tasks", params={**params, "refresh": False}).json()["total"] == 0
    assert client.get("/api/tasks", params={**params, "refresh": True}).json()["total"] == 0
    response = client.get("/api/tasks", params={**params, "force_refresh": True})
    assert response.status_code == 200
    assert [task["name"] for task in response.json()["items"]] == ["second"]


def test_initial_task_load_does_not_parse_metadata_twice(tmp_path):
    import pyruns.core.task_manager as task_manager_module

    workspace = _make_workspace(tmp_path, "main")
    for name in ("first", "second"):
        _add_task(workspace, name)
    runtime = _build_runtime(workspace)
    with patch.object(task_manager_module, "load_task_metadata", wraps=task_manager_module.load_task_metadata) as load:
        assert runtime.list_tasks(summary=True).total == 2
    assert load.call_count == 2


def test_task_refresh_interval_ignores_wall_clock_changes(tmp_path, monkeypatch):
    import pyruns.web.runtime as runtime_module
    import pyruns.core.task_manager as task_manager_module

    clock = MagicMock()
    clock.time.return_value = 1_000_000_000.0
    clock.monotonic.return_value = 100.0
    monkeypatch.setattr(runtime_module, "time", clock)
    monkeypatch.setattr(task_manager_module, "time", clock)

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "first")
    runtime = _build_runtime(workspace)
    assert runtime.list_tasks(summary=True).total == 1

    _add_task(workspace, "second")
    clock.time.return_value = -1_000_000_000.0
    clock.monotonic.return_value += 5.0
    original_refresh = runtime.task_manager.refresh_from_disk

    def slow_refresh(*args, **kwargs):
        result = original_refresh(*args, **kwargs)
        clock.monotonic.return_value += 5.0
        return result

    with patch.object(runtime.task_manager, "refresh_from_disk", side_effect=slow_refresh) as refresh:
        assert runtime.list_tasks(summary=True).total == 2
        _add_task(workspace, "third")
        assert runtime.list_tasks(summary=True).total == 2
        assert refresh.call_count == 1

        clock.monotonic.return_value += 4.0
        assert runtime.list_tasks(summary=True).total == 3
        assert refresh.call_count == 2

        _add_task(workspace, "fourth")
        assert runtime.list_tasks(summary=True, force_refresh=True).total == 4
        assert refresh.call_count == 3

        _add_task(workspace, "fifth")
        runtime.invalidate_cache()
        assert runtime.list_tasks(summary=True).total == 5
        assert refresh.call_count == 4


def test_ui_snapshot_refreshes_state_before_payloads_and_notifies_subscribers(tmp_path, monkeypatch):
    import pyruns.core.task_manager as task_manager_module

    clock = MagicMock(wraps=time)
    clock.monotonic.return_value = 100.0
    monkeypatch.setattr(task_manager_module, "time", clock)
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "first")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    runtime.ensure_tasks_loaded()
    manager = runtime.task_manager
    notices = []
    manager.on_change(lambda: notices.append(clock.monotonic()))
    config = workspace / TASKS_DIR / "first" / CONFIG_FILENAME
    original_config = manager.get_task("first")["config_text"]
    config.write_text("epochs: 42\n", encoding="utf-8")
    _add_task(workspace, "second")

    clock.monotonic.return_value = 101.0
    assert manager.refresh_ui_snapshot(min_interval=1.0) is True
    assert runtime.list_tasks(summary=True).total == 2
    assert manager.get_task("first")["config_text"] == original_config
    assert notices == [101.0]

    clock.monotonic.return_value = 104.0
    assert manager.refresh_ui_snapshot(min_interval=1.0) is True
    assert manager.get_task("first")["config"]["epochs"] == 42
    # A request reuses the scan that the reactive subscriber just completed.
    with patch.object(manager, "refresh_from_disk", wraps=manager.refresh_from_disk) as refresh:
        assert runtime.list_tasks(summary=True).total == 2
        refresh.assert_not_called()
        config.write_text("epochs: 43\n", encoding="utf-8")
        runtime.list_tasks(summary=True, force_refresh=True)
        assert manager.get_task("first")["config"]["epochs"] == 43
    assert notices == [101.0, 104.0, 104.0]


@pytest.mark.parametrize("followup", ["cached", "invalidated", "forced"])
def test_ui_requests_share_inflight_scan_without_losing_invalidation(tmp_path, followup):
    from concurrent.futures import ThreadPoolExecutor

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "first")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    runtime.ensure_tasks_loaded()
    manager = runtime.task_manager
    _add_task(workspace, "second")
    runtime.invalidate_cache()
    scanned = threading.Event()
    release = threading.Event()
    requested = threading.Event()
    original_refresh = manager.refresh_from_disk
    calls = []

    def slow_refresh(**kwargs):
        calls.append(kwargs)
        result = original_refresh(**kwargs)
        if len(calls) == 1:
            scanned.set()
            assert release.wait(5)
        return result

    def read_page():
        requested.set()
        return runtime.list_tasks(summary=True, force_refresh=followup == "forced")

    with patch.object(manager, "refresh_from_disk", side_effect=slow_refresh), ThreadPoolExecutor(2) as pool:
        reactive = pool.submit(manager.refresh_ui_snapshot, min_interval=1.0)
        try:
            assert scanned.wait(5)
            if followup == "invalidated":
                _add_task(workspace, "third")
                # This must not wait on the scan or be overwritten by its completion.
                runtime.invalidate_cache()
            request = pool.submit(read_page)
            assert requested.wait(5)
            assert not request.done()
        finally:
            release.set()
        assert reactive.result(timeout=5) is True
        page = request.result(timeout=5)
    assert len(calls) == (1 if followup == "cached" else 2)
    assert page.total == (3 if followup == "invalidated" else 2)


def test_background_refresh_limits_history_io_and_targeted_invalidations(tmp_path, monkeypatch):
    import pyruns.core.task_manager as task_manager_module

    clock = MagicMock(wraps=time)
    clock.monotonic.return_value = 100.0
    monkeypatch.setattr(task_manager_module, "time", clock)
    workspace = _make_workspace(tmp_path, "main")
    for name in ("active", "history", "edited"):
        _add_task(workspace, name)
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    try:
        runtime.ensure_tasks_loaded()
        manager = runtime.task_manager
        # Publish the same owned run to disk and memory before refreshing.
        update_task_info(str(workspace / TASKS_DIR / "active"), lambda info: info.update(status="running"))
        manager._tasks_by_name["active"]["status"] = "running"
        manager._running_ids.add("active")
        changed_config = workspace / TASKS_DIR / "history" / CONFIG_FILENAME
        changed_config.write_text("epochs: 42\n", encoding="utf-8")
        with patch.object(manager, "_probe_refresh_task", wraps=manager._probe_refresh_task) as probe:
            clock.monotonic.return_value = 101.0
            manager.refresh_ui_snapshot(min_interval=1, payload_interval=30, background=True)
            assert [call.args[0]["name"] for call in probe.call_args_list] == ["active"]
            assert not probe.call_args.kwargs["check_payload"]
            probe.reset_mock()

            clock.monotonic.return_value = 104.0
            _add_task(workspace, "new")
            manager.refresh_ui_snapshot(min_interval=1, payload_interval=30, background=True)
            assert manager.get_task("new") is not None
            assert [call.args[0]["name"] for call in probe.call_args_list] == ["active"]
            assert manager.get_task("history")["config"].get("epochs") != 42
            probe.reset_mock()

            update_task_info(str(workspace / TASKS_DIR / "edited"), lambda info: info.update(notes="changed"))
            manager.invalidate_ui_snapshot(["edited"])
            manager.refresh_ui_snapshot(min_interval=1, payload_interval=30, background=True)
            assert [call.args[0]["name"] for call in probe.call_args_list] == ["edited"]
            assert manager.get_task("edited")["notes"] == "changed"
            probe.reset_mock()

            clock.monotonic.return_value = 130.0
            manager.refresh_ui_snapshot(min_interval=1, payload_interval=30, background=True)
            assert {call.args[0]["name"] for call in probe.call_args_list} == {"active", "history", "edited", "new"}
            assert all(call.kwargs["check_payload"] for call in probe.call_args_list)
            assert manager.get_task("history")["config"]["epochs"] == 42
            changed_config.write_text("epochs: 43\n", encoding="utf-8")
            runtime.list_tasks(summary=True, force_refresh=True)
            assert manager.get_task("history")["config"]["epochs"] == 43
    finally:
        runtime.shutdown()


def test_metadata_search_cancels_between_lines_without_holding_task_lock(tmp_path, monkeypatch):
    from concurrent.futures import CancelledError
    from pyruns.utils.search_query import SearchQuery

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "source")
    update_task_info(str(workspace / TASKS_DIR / "source"), lambda info: info.update({"notes": "line\n" * 1000}))
    runtime = _build_runtime(workspace)
    cancelled = threading.Event()
    original = SearchQuery.found
    calls = []

    def cancel_during_search(matcher, text):
        calls.append(text)
        if len(calls) == 1:
            acquired = []

            def check_lock():
                if runtime.task_manager._lock.acquire(timeout=0.5):
                    acquired.append(True)
                    runtime.task_manager._lock.release()

            worker = threading.Thread(target=check_lock)
            worker.start()
            worker.join(timeout=1)
            assert acquired == [True]
        result = original(matcher, text)
        cancelled.set()
        return result

    monkeypatch.setattr(SearchQuery, "found", cancel_during_search)
    with pytest.raises(CancelledError):
        runtime.search_tasks(query="absent", search_field="notes", cancelled=cancelled)
    assert len(calls) == 2


def test_full_log_search_finds_history_outside_terminal_tail_and_opens_context(tmp_path):
    from pyruns._config import RUN_LOGS_DIR

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", log_text="early-token\n" + "ordinary output\n" * 350_000 + "late-token\n")
    log_dir = workspace / TASKS_DIR / "alpha" / RUN_LOGS_DIR
    (log_dir / "run2.log").write_text("historical-token\n", encoding="utf-8")
    (log_dir / "error.log").write_text("error-token\n", encoding="utf-8")
    (log_dir / "queue.log").write_text("queue-token\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    for query, filename in [("early-token", "run1.log"), ("late-token", "run1.log"),
                            ("historical-token", "run2.log"), ("error-token", "error.log"),
                            ("queue-token", "queue.log")]:
        response = client.get("/api/tasks", params={"query": query, "include_logs": True, "compact": True})
        assert response.status_code == 200
        payload = response.json()
        assert payload["total"] == 1
        assert payload["search_errors"] == []
        match = payload["items"][0]["search_matches"][0]
        assert match["log_file"] == filename
        assert match["snippet"][match["match_start"]:match["match_end"]] == query
        context = client.get("/api/tasks/alpha/logs", params={
            "log_file_name": filename, "offset": match["offset"],
            "log_identity": match["log_identity"], "chunk_size": 32768,
        }).json()
        assert query in context["content"]
    page = runtime.search_tasks(query="alpha\nhistorical-token", cancelled=threading.Event())
    assert page.total == 0


def test_log_search_releases_runtime_lock_and_blank_query_skips_disk_scan(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", log_text="token\n")
    runtime = _build_runtime(workspace)
    entered = threading.Event()
    release = threading.Event()
    scan = runtime._log_search.search_many

    def slow_scan(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return scan(*args, **kwargs)

    with patch.object(runtime._log_search, "search_many", side_effect=slow_scan) as mocked:
        client = TestClient(create_app(runtime))
        assert client.get("/api/tasks", params={"include_logs": True}).status_code == 200
        assert not mocked.called
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(runtime.search_tasks, query="token", cancelled=threading.Event())
            try:
                assert entered.wait(5)
                assert runtime._workspace_lock.acquire(timeout=1)
                runtime._workspace_lock.release()
                assert runtime.get_task("alpha", refresh=False)["name"] == "alpha"
            finally:
                release.set()
            assert pending.result(timeout=5).total == 1


def test_disconnect_cancels_full_log_scan(tmp_path):
    import asyncio

    runtime = _build_runtime(_make_workspace(tmp_path, "main"))
    stopped = threading.Event()

    def scan(*, cancelled, **kwargs):
        assert cancelled.wait(5)
        stopped.set()

    class Disconnected:
        async def is_disconnected(self):
            return True

    with patch.object(runtime, "search_tasks", side_effect=scan):
        app = create_app(runtime)
        endpoint = next(route.endpoint for route in app.routes if route.path == "/api/tasks" and "GET" in route.methods)
        response = asyncio.run(endpoint(request=Disconnected(), query="needle", include_logs=True))
        assert response.status_code == 499
        assert stopped.wait(1)


@pytest.mark.parametrize("phase", ["snapshot", "page"])
def test_cancelled_search_releases_capacity_while_workspace_is_locked(tmp_path, monkeypatch, phase):
    from concurrent.futures import CancelledError, ThreadPoolExecutor
    from pyruns.web import runtime as runtime_module

    runtime = _build_runtime(_make_workspace(tmp_path, "main"), owns_task_lifecycle=False)
    runtime.ensure_tasks_loaded(full_refresh=False)
    cancelled, waiting, armed = threading.Event(), threading.Event(), threading.Event()
    sorted_tasks, proceed = threading.Event(), threading.Event()
    original_lock = runtime._workspace_lock

    class ObservedLock:
        def acquire(self, *args, **kwargs):
            if armed.is_set():
                waiting.set()
            return original_lock.acquire(*args, **kwargs)

        def release(self):
            original_lock.release()

        def __enter__(self):
            self.acquire()

        def __exit__(self, *_exc):
            self.release()

    monkeypatch.setattr(runtime, "_workspace_lock", ObservedLock())
    original_sort = runtime_module.sort_tasks_for_manager

    def sort_before_page(*args):
        result = original_sort(*args)
        sorted_tasks.set()
        assert proceed.wait(5)
        return result

    if phase == "page":
        monkeypatch.setattr(runtime_module, "sort_tasks_for_manager", sort_before_page)
    pool = ThreadPoolExecutor(1)
    try:
        with patch.object(runtime, "ensure_tasks_loaded", wraps=runtime.ensure_tasks_loaded) as refresh:
            if phase == "page":
                future = pool.submit(runtime.search_tasks, query="absent", cancelled=cancelled, refresh=False)
                assert sorted_tasks.wait(5)
            with original_lock:
                armed.set()
                if phase == "snapshot":
                    future = pool.submit(runtime.search_tasks, query="absent", cancelled=cancelled)
                else:
                    proceed.set()
                assert waiting.wait(5)
                cancelled.set()
                with pytest.raises(CancelledError):
                    future.result(timeout=1)
                assert refresh.call_count == (0 if phase == "snapshot" else 1)
                # Both admission slots must be available before the unrelated
                # workspace operation releases its lock.
                assert runtime._log_search.slots.acquire(blocking=False)
                assert runtime._log_search.slots.acquire(blocking=False)
                runtime._log_search.slots.release()
                runtime._log_search.slots.release()
    finally:
        cancelled.set()
        proceed.set()
        pool.shutdown(wait=True)
        runtime.shutdown()


def test_tasks_endpoint_exposes_persisted_structured_gpu_wait_state(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "gpu-wait", status="queued")
    task_dir = workspace / TASKS_DIR / "gpu-wait"
    started_at = time.time() - 5
    update_task_info(
        str(task_dir),
        lambda info: info.update(
            {
                "queued_at": started_at,
                "gpu_wait": {
                    "state": "waiting",
                    "run_index": 1,
                    "started_at": started_at,
                    "deadline_at": started_at + 60,
                    "max_wait_seconds": 60,
                    "requested_gpu_count": 1,
                    "eligible_gpu_count": 0,
                    "total_gpu_count": 1,
                    "reason": "GPU 0 free 23.0 GiB < 40 GiB",
                    "devices": [
                        {
                            "index": 0,
                            "uuid": "GPU-0",
                            "eligible": False,
                            "reason": "GPU 0 free 23.0 GiB < 40 GiB",
                        }
                    ],
                    "updated_at": started_at,
                },
            }
        ),
    )
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/tasks", params={"summary": True, "limit": 1})

    assert response.status_code == 200
    wait = response.json()["items"][0]["gpu_wait"]
    assert wait["waited_seconds"] >= 4
    assert wait["remaining_seconds"] > 0
    assert wait["requested_gpu_count"] == 1
    assert wait["eligible_gpu_count"] == 0
    assert wait["devices"][0]["reason"]


def test_launcher_endpoints_discover_scripts_configs_and_workspaces(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    secondary = tmp_path / "secondary.py"
    secondary.write_text("print('secondary')\n", encoding="utf-8")
    config_path = tmp_path / "secondary.yaml"
    config_path.write_text("epochs: 2\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    monkeypatch.chdir(tmp_path)

    scripts = client.get("/api/launcher/scripts")
    assert scripts.status_code == 200
    script_items = scripts.json()["items"]
    assert any(item["script_name"] == "main" for item in script_items)
    assert any(item["script_name"] == "secondary" for item in script_items)

    configs = client.get("/api/launcher/configs", params={"script": str(secondary)})
    assert configs.status_code == 200
    assert any(item["label"] == "secondary.yaml" for item in configs.json()["items"])

    workspaces = client.get(
        "/api/launcher/workspaces",
        params={"script": str(secondary), "config": str(config_path)},
    )
    assert workspaces.status_code == 200
    workspace_items = workspaces.json()["items"]
    assert workspace_items[0]["script_name"] == "secondary"
    assert workspace_items[0]["config_name"] == "secondary.yaml"


def test_launcher_configs_reports_when_load_script_needs_first_yaml(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    script_path = tmp_path / "load_train.py"
    script_path.write_text("import pyruns\ncfg = pyruns.load()\n", encoding="utf-8")

    response = client.get("/api/launcher/configs", params={"script": str(script_path)})

    assert response.status_code == 200
    payload = response.json()
    assert payload["requires_config_template"] is True
    assert payload["config_source"] == "pyruns_load"
    assert not (tmp_path / "_pyruns_" / "load_train").exists()


def test_launcher_open_load_script_with_yaml_import_clears_first_launch_requirement(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    script_path = tmp_path / "load_train.py"
    script_path.write_text("import pyruns\ncfg = pyruns.load()\n", encoding="utf-8")
    config_path = tmp_path / "configs" / "base.yaml"
    config_path.parent.mkdir()
    config_path.write_text("lr: 0.01\nepochs: 1\n", encoding="utf-8")

    before = client.get("/api/launcher/configs", params={"script": str(script_path)}).json()
    assert before["requires_config_template"] is True

    response = client.post(
        "/api/launcher/open",
        json={"script_path": str(script_path), "config_path": str(config_path)},
    )

    assert response.status_code == 200
    payload = response.json()
    workspace_root = Path(payload["run_root"])
    assert payload["script_name"] == "load_train"
    assert (workspace_root / "config_default.yaml").read_text(encoding="utf-8") == "lr: 0.01\nepochs: 1\n"
    after = client.get("/api/launcher/configs", params={"script": str(script_path)}).json()
    assert after["requires_config_template"] is False
    assert after["items"][0]["kind"] == "workspace_default"


def test_launcher_open_load_script_replaces_workspace_default_with_selected_yaml(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    script_path = tmp_path / "load_train.py"
    script_path.write_text("import pyruns\ncfg = pyruns.load()\n", encoding="utf-8")
    old_config = tmp_path / "configs" / "old.yaml"
    new_config = tmp_path / "configs" / "base.yaml"
    old_config.parent.mkdir()
    old_config.write_text("experiment:\n  name: stale\ntraining:\n  lr: 0.01\n", encoding="utf-8")
    new_config.write_text("experiment:\n  name: nested-smoke\ntraining:\n  lr: 0.001\n", encoding="utf-8")

    first = client.post(
        "/api/launcher/open",
        json={"script_path": str(script_path), "config_path": str(old_config)},
    )
    second = client.post(
        "/api/launcher/open",
        json={"script_path": str(script_path), "config_path": str(new_config)},
    )

    assert first.status_code == 200
    assert second.status_code == 200
    payload = second.json()
    workspace_root = Path(payload["run_root"])
    assert (workspace_root / "config_default.yaml").read_text(encoding="utf-8") == new_config.read_text(
        encoding="utf-8"
    )
    assert payload["config_default_source"] == str(new_config).replace("\\", "/")
    assert payload["config_default_source_name"] == "base.yaml"
    assert any(
        item["label"] == "config_default.yaml (from base.yaml)"
        for item in payload["templates"]
    )


def test_launcher_open_argparse_script_generates_default_config_without_yaml(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    script_path = tmp_path / "train.py"
    script_path.write_text(
        "\n".join(
            [
                "import argparse",
                "parser = argparse.ArgumentParser()",
                "parser.add_argument('--epochs', type=int, default=3)",
                "args = parser.parse_args()",
                "",
            ]
        ),
        encoding="utf-8",
    )

    info = client.get("/api/launcher/configs", params={"script": str(script_path)}).json()
    assert info["config_source"] == "argparse"
    assert info["requires_config_template"] is False

    response = client.post("/api/launcher/open", json={"script_path": str(script_path)})

    assert response.status_code == 200
    payload = response.json()
    workspace_root = Path(payload["run_root"])
    assert payload["script_name"] == "train"
    assert (workspace_root / "tasks").is_dir()
    default_text = (workspace_root / "config_default.yaml").read_text(encoding="utf-8")
    assert "epochs: 3" in default_text


def test_launcher_configs_endpoint_rejects_invalid_script_path(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/launcher/configs", params={"script": str(tmp_path / "missing.py")})

    assert response.status_code == 400
    assert "Python script" in response.json()["detail"]


def test_launcher_open_endpoint_activates_selected_workspace(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    script_path = tmp_path / "alt.py"
    script_path.write_text("print('alt')\n", encoding="utf-8")
    config_path = tmp_path / "alt.yaml"
    config_path.write_text("lr: 0.02\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    response = client.post(
        "/api/launcher/open",
        json={"script_path": str(script_path), "config_path": str(config_path)},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["script_name"] == "alt"
    assert payload["run_root"].endswith("_pyruns_/alt")
    assert client.get("/api/workspace").json()["script_name"] == "alt"


def test_launcher_pick_config_path_returns_native_yaml_selection(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    script_path = tmp_path / "train.py"
    script_path.write_text("import pyruns\ncfg = pyruns.load()\n", encoding="utf-8")
    config_path = tmp_path / "configs" / "base.yaml"
    config_path.parent.mkdir()
    config_path.write_text("lr: 0.01\n", encoding="utf-8")

    with (
        patch("pyruns.web.runtime.native_picker_available", return_value=True),
        patch("pyruns.web.runtime.choose_config_file", return_value=str(config_path)) as choose_config_mock,
    ):
        response = client.post(
            "/api/launcher/pick-config-path",
            json={"script_path": str(script_path)},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["path"] == str(config_path).replace("\\", "/")
    assert payload["label"] == "base.yaml"
    assert payload["kind"] == "manual"
    choose_config_mock.assert_called_once()


def test_launcher_pick_config_path_reports_unavailable_native_picker(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    script_path = tmp_path / "train.py"
    script_path.write_text("import pyruns\ncfg = pyruns.load()\n", encoding="utf-8")

    with (
        patch("pyruns.web.runtime.native_picker_available", return_value=False),
        patch("pyruns.web.runtime.choose_config_file") as choose_config_mock,
    ):
        response = client.post(
            "/api/launcher/pick-config-path",
            json={"script_path": str(script_path)},
        )

    assert response.status_code == 400
    assert "Enter the path manually" in response.json()["detail"]
    choose_config_mock.assert_not_called()


def test_launcher_pick_config_path_reports_cancelled_yaml_selection(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    script_path = tmp_path / "train.py"
    script_path.write_text("import pyruns\ncfg = pyruns.load()\n", encoding="utf-8")

    with (
        patch("pyruns.web.runtime.native_picker_available", return_value=True),
        patch("pyruns.web.runtime.choose_config_file", return_value=None),
    ):
        response = client.post(
            "/api/launcher/pick-config-path",
            json={"script_path": str(script_path)},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "No YAML config selected."


@pytest.mark.parametrize("target_kind", ["file", "directory"])
def test_launcher_open_endpoint_rejects_non_python_target(tmp_path, target_kind):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    target = tmp_path / ("notes.txt" if target_kind == "file" else "configs")
    if target_kind == "file":
        target.write_text("not a script\n", encoding="utf-8")
    else:
        target.mkdir()

    response = client.post("/api/launcher/open", json={"script_path": str(target)})

    assert response.status_code == 400
    assert "Python script" in response.json()["detail"]


def test_pick_script_endpoint_reports_missing_load_yaml_as_bad_request(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime), raise_server_exceptions=False)
    script_path = tmp_path / "load_train.py"
    script_path.write_text("import pyruns\ncfg = pyruns.load()\n", encoding="utf-8")

    with (
        patch("pyruns.web.runtime.native_picker_available", return_value=True),
        patch("pyruns.web.runtime.choose_script_file", return_value=str(script_path)),
    ):
        response = client.post("/api/launcher/pick-script")

    assert response.status_code == 400
    assert "needs a YAML template" in response.json()["detail"]


def test_pick_script_path_endpoint_selects_script_without_bootstrapping(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    script_path = tmp_path / "load_train.py"
    script_path.write_text("import pyruns\ncfg = pyruns.load()\n", encoding="utf-8")

    with (
        patch("pyruns.web.runtime.native_picker_available", return_value=True),
        patch("pyruns.web.runtime.choose_script_file", return_value=str(script_path)),
    ):
        response = client.post("/api/launcher/pick-script-path")

    assert response.status_code == 200
    payload = response.json()
    assert payload["script_name"] == "load_train"
    assert payload["script_path"] == str(script_path).replace("\\", "/")
    assert not (tmp_path / "_pyruns_" / "load_train" / "config_default.yaml").exists()


def test_run_root_switch_endpoint_reloads_workspace(tmp_path):
    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    _add_task(workspace_b, "task-b")
    runtime = _build_runtime(workspace_a)
    client = TestClient(create_app(runtime))

    response = client.post("/api/workspace/run-root", json={"path": str(workspace_b)})

    assert response.status_code == 200
    payload = response.json()
    assert payload["script_name"] == "alt"
    tasks = client.get("/api/tasks").json()
    assert tasks["items"][0]["name"] == "task-b"


def test_workspace_switch_keeps_in_flight_start_on_its_original_manager(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    _add_task(workspace_a, "same-name")
    _add_task(workspace_b, "same-name")
    runtime = _build_runtime(workspace_a, owns_task_lifecycle=False)
    entered = threading.Event()
    release = threading.Event()
    started_in: list[str] = []
    original_require_task = runtime.require_task

    def blocked_require_task(task_name, *, refresh=True, summary=False):
        task = original_require_task(task_name, refresh=refresh, summary=summary)
        entered.set()
        if not release.wait(5):
            raise TimeoutError("task start test did not release")
        return task

    def record_start(manager, task_name):
        started_in.append(str(Path(manager.tasks_dir).parent))
        return True

    original_manager = runtime.task_manager
    monkeypatch.setattr(runtime, "require_task", blocked_require_task)
    monkeypatch.setattr(TaskManager, "start_task_now", record_start)
    try:
        with ThreadPoolExecutor(2) as pool:
            start = pool.submit(runtime.start_task, "same-name")
            try:
                assert entered.wait(2)
                assert Path(pool.submit(runtime.change_run_root, str(workspace_b)).result(2)["run_root"]) == workspace_b
                assert original_manager in runtime._managed_task_managers()
                current = pool.submit(runtime.get_task, "same-name", refresh=False).result(2)
                assert Path(current["dir"]).parent.parent == workspace_b
            finally:
                release.set()
            assert Path(start.result(3)["dir"]).parent.parent == workspace_a
        assert started_in == [str(workspace_a)]
        assert original_manager not in runtime._managed_task_managers()
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("shared_settings", [False, True])
def test_blocked_settings_save_is_bound_to_its_project(tmp_path, monkeypatch, shared_settings):
    from concurrent.futures import ThreadPoolExecutor
    from pyruns.web import runtime as runtime_module

    a = _make_workspace(tmp_path, "main")
    b = _make_workspace(tmp_path if shared_settings else tmp_path / "other", "alt")
    runtime = _build_runtime(a, owns_task_lifecycle=False)
    entered, release = threading.Event(), threading.Event()
    save = runtime_module.save_settings_for_root

    def blocked_save(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        save(*args, **kwargs)

    monkeypatch.setattr(runtime_module, "save_settings_for_root", blocked_save)
    monkeypatch.setattr(runtime_module, "WORKSPACE_IO_JOIN_SECONDS", 0.1)
    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(runtime.update_runtime_settings, {"conda_env": "training-a"})
        try:
            assert entered.wait(3)
            rejected = pool.submit(runtime.update_runtime_settings, {"conda_env": "training-b"})
            with pytest.raises(runtime_module.WorkspaceBusyError, match="Settings are still saving"):
                rejected.result(2)
            assert Path(pool.submit(runtime.change_run_root, str(b)).result(2)["run_root"]) == b
            assert runtime.settings["conda_env"] != "training-a"
        finally:
            release.set()
        with pytest.raises(runtime_module.WorkspaceChangedError):
            pending.result(3)
    assert runtime_module.read_settings(str(a))["conda_env"] == "training-a"
    assert (runtime.settings["conda_env"] == "training-a") == shared_settings
    assert runtime.settings == runtime_module.read_settings(str(b))
    runtime.shutdown()


def test_slow_task_creation_keeps_reads_and_workspace_switch_available(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    _add_task(workspace_a, "existing")
    runtime = _build_runtime(workspace_a, owns_task_lifecycle=False)
    runtime.list_tasks(summary=True, refresh=False)
    generator = runtime.task_generator
    entered = threading.Event()
    release = threading.Event()
    create = generator.create_tasks

    def blocked_create(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return create(*args, **kwargs)

    monkeypatch.setattr(generator, "create_tasks", blocked_create)
    try:
        with ThreadPoolExecutor(2) as pool:
            saving = pool.submit(runtime.create_tasks_from_template, name_prefix="created", mode="yaml",
                                 yaml_text="lr: 0.1\n", append_timestamp=False)
            try:
                assert entered.wait(3)
                page = pool.submit(runtime.list_tasks, summary=True, refresh=False).result(2)
                assert [item["name"] for item in page.items] == ["existing"]
                assert Path(pool.submit(runtime.change_run_root, str(workspace_b)).result(2)["run_root"]) == workspace_b
            finally:
                release.set()
            result = saving.result(3)
            assert result["count"] == 1
            assert result["recent_tasks"] == []
            task_dir = Path(result["items"][0]["dir"])
            assert task_dir.parent == workspace_a / TASKS_DIR
            assert task_dir.is_dir()
            assert not runtime.list_tasks(refresh=False).items
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("kind", ["shell", "argparse", "yaml"])
def test_launcher_reopens_initialized_workspace_without_writes(tmp_path, monkeypatch, kind):
    runtime = _build_runtime(_make_workspace(tmp_path, "main"))
    client = TestClient(create_app(runtime))
    if kind == "shell":
        endpoint, payload = "/api/launcher/open-shell-root", {"path": str(tmp_path)}
    else:
        script = tmp_path / "train.py"
        script.write_text("import argparse\np = argparse.ArgumentParser()\np.add_argument('--epochs', default=3)\n")
        endpoint, payload = "/api/launcher/open", {"script_path": str(script)}
        if kind == "yaml":
            config = tmp_path / "custom.yaml"
            config.write_bytes(b"\xef\xbb\xbfepochs: 7\r\n")
            payload["config_path"] = str(config)
    response = client.post(endpoint, json=payload)
    assert response.status_code == 200
    root = Path(response.json()["run_root"])
    info_path = root / SCRIPT_INFO_FILENAME
    metadata = {**json.loads(info_path.read_bytes()), "created_at": "original", "last_used_template": "chosen"}
    info_path.write_text(json.dumps(metadata), encoding="utf-8")
    if kind == "argparse":
        (root / CONFIG_DEFAULT_FILENAME).write_text("epochs: 99\n", encoding="utf-8")
    if kind == "yaml":
        assert (root / CONFIG_DEFAULT_FILENAME).read_bytes() == config.read_bytes()

    def unexpected_replace(source, destination):
        pytest.fail(f"reopening an initialized workspace replaced {destination}")

    monkeypatch.setattr(os, "replace", unexpected_replace)
    assert client.post(endpoint, json=payload).status_code == 200
    assert json.loads(info_path.read_bytes()) == metadata


@pytest.mark.parametrize("slow_stage", ["settings", "response"])
def test_workspace_open_timeout_never_activates_late_directory(tmp_path, monkeypatch, slow_stage):
    from concurrent.futures import ThreadPoolExecutor
    import pyruns._config as cfg
    from pyruns.web import app as web_app, runtime as runtime_module

    original = _make_workspace(tmp_path, "main")
    target = _make_workspace(tmp_path / "other", "train")
    runtime = _build_runtime(original)
    original_settings = runtime.settings
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    owner, method = ((runtime_module, "read_settings") if slow_stage == "settings" else (runtime, "_workspace_info"))
    read = getattr(owner, method)
    switch = runtime.change_run_root

    def delayed(root, *args):
        if Path(root) == target:
            entered.set()
            assert release.wait(8)
        return read(root, *args)

    def tracked(*args, **kwargs):
        try:
            return switch(*args, **kwargs)
        finally:
            if Path(args[0]) == target:
                done.set()

    monkeypatch.setattr(owner, method, delayed)
    monkeypatch.setattr(runtime, "change_run_root", tracked)
    monkeypatch.setattr(web_app, "WORKSPACE_OPEN_TIMEOUT_SEC", 0.5)
    with TestClient(create_app(runtime)) as client, ThreadPoolExecutor(1) as pool:
        pending = pool.submit(client.post, "/api/workspace/run-root", json={"path": str(target)})
        try:
            assert entered.wait(3)
            assert pending.result(3).status_code == 504
            assert client.get("/api/workspace").json()["script_name"] == "main"
            assert not done.is_set()
            monkeypatch.setattr(runtime_module, "MAX_OPENING_WORKSPACES", 1)
            retry = client.post("/api/workspace/run-root", json={"path": str(original)})
            assert retry.status_code == 503
        finally:
            release.set()
        assert done.wait(3)
        assert Path(runtime.root_dir) == Path(cfg.ROOT_DIR) == Path(os.environ[ENV_KEY_ROOT]) == original
        assert runtime.settings is original_settings
        assert client.post("/api/workspace/run-root", json={"path": str(target)}).status_code == 200


@pytest.mark.parametrize("kind", ["script", "shell"])
def test_open_synced_workspace_with_missing_optional_files_is_read_only(tmp_path, monkeypatch, kind):
    from pyruns.launcher import bootstrap_shell_workspace, bootstrap_workspace

    initial = _make_workspace(tmp_path, "initial")
    local = tmp_path / "local"
    local.mkdir()
    script = local / "train.py"
    script.write_text("import argparse\np = argparse.ArgumentParser()\np.add_argument('--n', default=1)\n")
    root = Path(bootstrap_workspace(str(script)) if kind == "script" else
                bootstrap_shell_workspace(str(local / "_pyruns_")))
    metadata = root / SCRIPT_INFO_FILENAME
    saved = json.loads(metadata.read_bytes())
    field = "script_path" if kind == "script" else "project_root"
    saved[field] = str(tmp_path / "previous-mount" / ("train.py" if kind == "script" else "project"))
    metadata.write_text(json.dumps(saved), encoding="utf-8")
    (root / TASKS_DIR).rmdir()
    (root.parent / "_pyruns_settings.yaml").unlink()
    runtime = PyrunsRuntime(str(initial))
    runtime.detached_task_runs = True

    def unexpected(*args, **kwargs):
        pytest.fail(f"browsing wrote to disk: {args}")
    try:
        with monkeypatch.context() as patch:
            for operation in ("mkdir", "replace", "link", "fsync"):
                patch.setattr(os, operation, unexpected)
            result = (runtime.open_launcher_workspace(str(script)) if kind == "script"
                      else runtime.open_shell_workspace_at(str(local)))
            assert Path(result["working_root"]) == local
            assert runtime.list_tasks().total == 0
        assert json.loads(metadata.read_bytes()) == saved
        assert not (root / TASKS_DIR).exists()
        assert not (root.parent / "_pyruns_settings.yaml").exists()
    finally:
        runtime.shutdown()


def test_launcher_rejects_unreadable_metadata_without_overwriting_it(tmp_path):
    original = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(original)
    root = tmp_path / "other" / "_pyruns_" / SHELL_WORKSPACE_NAME
    root.mkdir(parents=True)
    info = root / SCRIPT_INFO_FILENAME
    info.write_bytes(b'{"incomplete":')
    client = TestClient(create_app(runtime))
    response = client.post("/api/launcher/open-shell-root", json={"path": str(root.parent.parent)})
    assert response.status_code == 400
    assert SCRIPT_INFO_FILENAME in response.json()["detail"]
    assert info.read_bytes() == b'{"incomplete":'
    assert Path(runtime.root_dir) == Path(os.environ[ENV_KEY_ROOT]) == original


def test_slow_launcher_replace_leaves_current_workspace_available(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import pyruns._config as cfg

    original = _make_workspace(tmp_path, "main")
    _add_task(original, "already-here", status="completed")
    runtime = _build_runtime(original, owns_task_lifecycle=False)
    client = TestClient(create_app(runtime))
    ready = _make_workspace(tmp_path, "ready")
    slow_project = tmp_path / "slow"
    slow_project.mkdir()
    target = slow_project / "_pyruns_" / SHELL_WORKSPACE_NAME / SCRIPT_INFO_FILENAME
    entered, release = threading.Event(), threading.Event()
    replace = os.replace

    def slow_replace(source, destination):
        if Path(destination) == target:
            entered.set()
            assert release.wait(10)
        replace(source, destination)

    monkeypatch.setattr(os, "replace", slow_replace)
    headers = {"X-Pyruns-Workspace": quote(str(original), safe=""), "X-Pyruns-Include-Templates": "false"}
    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(client.post, "/api/launcher/open-shell-root", json={"path": str(slow_project)}, headers=headers)
        try:
            assert entered.wait(4)
            duplicate = pool.submit(client.post, "/api/launcher/open-shell-root", json={"path": str(slow_project)}, headers=headers)
            assert duplicate.result(3).status_code == 400
            assert pool.submit(client.get, "/api/workspace", headers=headers).result(3).json()["script_name"] == "main"
            page = pool.submit(client.get, "/api/tasks", headers=headers).result(3)
            assert [task["name"] for task in page.json()["items"]] == ["already-here"]
            assert Path(cfg.ROOT_DIR) == Path(os.environ[ENV_KEY_ROOT]) == original
            switched = pool.submit(client.post, "/api/workspace/run-root", json={"path": str(ready)}, headers=headers)
            assert switched.result(3).json()["script_name"] == "ready"
        finally:
            release.set()
        assert pending.result(3).status_code == 409
    assert Path(runtime.root_dir) == Path(cfg.ROOT_DIR) == Path(os.environ[ENV_KEY_ROOT]) == ready


def test_workspace_switch_can_finish_during_slow_workspace_read(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from pyruns.web import runtime as runtime_module

    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    runtime = _build_runtime(workspace_a, owns_task_lifecycle=False)
    entered = threading.Event()
    release = threading.Event()
    original_load_script_info = runtime_module.load_script_info

    def blocked_load_script_info(root):
        if Path(root) == workspace_a:
            entered.set()
            if not release.wait(5):
                raise TimeoutError("workspace read test did not release")
        return original_load_script_info(root)

    monkeypatch.setattr(runtime_module, "load_script_info", blocked_load_script_info)
    with ThreadPoolExecutor(2) as pool:
        old = pool.submit(runtime.get_workspace_info, include_templates=False)
        try:
            assert entered.wait(2)
            assert pool.submit(runtime.change_run_root, str(workspace_b)).result(2)["script_name"] == "alt"
        finally:
            release.set()
        with pytest.raises(runtime_module.WorkspaceChangedError):
            old.result(2)


def test_slow_log_read_allows_another_selection_and_rejects_old_workspace(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from pyruns.web import runtime as runtime_module

    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    _add_task(workspace_a, "same-name", status="completed", log_text="workspace-a\n")
    _add_task(workspace_a, "other", status="completed", log_text="other\n")
    _add_task(workspace_b, "same-name", status="completed", log_text="workspace-b\n")
    runtime = _build_runtime(workspace_a, owns_task_lifecycle=False)
    entered = threading.Event()
    release = threading.Event()
    original_get_log_options = runtime_module.get_log_options

    def blocked_get_log_options(task_dir):
        if Path(task_dir) == workspace_a / TASKS_DIR / "same-name":
            entered.set()
            if not release.wait(5):
                raise TimeoutError("log read test did not release")
        return original_get_log_options(task_dir)

    monkeypatch.setattr(runtime_module, "get_log_options", blocked_get_log_options)
    try:
        with ThreadPoolExecutor(2) as pool:
            old = pool.submit(runtime.get_task_logs, "same-name", tail_lines=20)
            try:
                assert entered.wait(2)
                other = pool.submit(runtime.get_task_logs, "other", tail_lines=20)
                assert other.result(timeout=2)["content"].splitlines() == ["other"]
                runtime.change_run_root(str(workspace_b))
            finally:
                release.set()
            with pytest.raises(runtime_module.WorkspaceChangedError):
                old.result(timeout=2)
        assert runtime.get_task_logs("same-name", tail_lines=20)["content"].splitlines() == ["workspace-b"]
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("operation", ["cold_manager", "download", "template", "export"])
def test_slow_workspace_reads_leave_another_project_available(tmp_path, monkeypatch, operation):
    from concurrent.futures import ThreadPoolExecutor
    from pyruns.web import runtime as runtime_module

    a = _make_workspace(tmp_path, "a")
    b = _make_workspace(tmp_path, "b")
    _add_task(a, "same", status="completed", log_text="first")
    _add_task(b, "same", status="completed", log_text="second")
    runtime = _build_runtime(a, owns_task_lifecycle=False)
    entered, release = threading.Event(), threading.Event()
    opened = []

    def pause():
        entered.set()
        assert release.wait(8)

    if operation == "cold_manager":
        factory = runtime._task_manager_factory

        def delayed_factory(path):
            if Path(path).parent == a:
                pause()
            return factory(path)

        monkeypatch.setattr(runtime, "_task_manager_factory", delayed_factory)
        read = runtime.list_tasks
    elif operation == "download":
        def delayed_open(*args, **kwargs):
            handle = open(*args, **kwargs)
            opened.append(handle)
            pause()
            return handle

        monkeypatch.setattr(runtime_module, "open", delayed_open, raising=False)
        read = lambda: runtime.open_task_log_download("same", "run1.log")
    elif operation == "template":
        load_text = runtime._read_template_text
        def delayed_template(*args):
            pause()
            return load_text(*args)
        monkeypatch.setattr(runtime, "_read_template_text", delayed_template)
        read = lambda: runtime.get_template_content(CONFIG_DEFAULT_FILENAME)
    else:
        load_export = runtime_module.load_export_metadata
        def delayed_export(*args):
            pause()
            return load_export(*args)
        monkeypatch.setattr(runtime_module, "load_export_metadata", delayed_export)
        read = lambda: runtime.export_tasks_json(["same"], set())

    try:
        with ThreadPoolExecutor(2) as pool:
            pending = pool.submit(read)
            try:
                assert entered.wait(3)
                assert Path(pool.submit(runtime.change_run_root, str(b)).result(3)["run_root"]) == b
                assert runtime.list_tasks().total == 1
            finally:
                release.set()
            with pytest.raises(runtime_module.WorkspaceChangedError):
                pending.result(3)
        assert all(handle.closed for handle in opened)
    finally:
        runtime.shutdown()


def test_runtime_provider_refresh_uses_snapshot_without_blocking_workspace_switch(tmp_path, monkeypatch):
    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    runtime = _build_runtime(workspace_a, owns_task_lifecycle=False)
    runtime.settings.update({
        "python_executable": "python-a",
        "conda_executable": "conda-a",
    })
    entered = threading.Event()
    release = threading.Event()
    switched = threading.Event()
    responses: list[dict] = []
    errors: list[BaseException] = []

    def blocked_provider(settings, *, workspace_epoch, refresh, cached):
        assert refresh is True
        entered.set()
        if not release.wait(5):
            raise TimeoutError("provider snapshot test did not release")
        return {
            "available": False,
            "executable": settings.get("conda_executable", "conda"),
            "envs": [],
            "error": "not installed",
        }

    def read_runtime():
        try:
            responses.append(runtime.get_runtime_info(refresh_providers=True))
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    def switch_workspace():
        try:
            runtime.change_run_root(str(workspace_b))
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)
        finally:
            switched.set()

    monkeypatch.setattr(runtime, "_list_conda_envs_for_snapshot", blocked_provider)
    read_thread = threading.Thread(target=read_runtime)
    switch_thread = threading.Thread(target=switch_workspace)
    try:
        read_thread.start()
        assert entered.wait(2)
        switch_thread.start()
        assert switched.wait(2), "provider discovery held the workspace lock"
    finally:
        release.set()
        read_thread.join(timeout=5)
        switch_thread.join(timeout=5)
        runtime.shutdown()

    assert not read_thread.is_alive()
    assert not switch_thread.is_alive()
    assert errors == []
    assert responses[0]["python_executable"] == "python-a"
    assert responses[0]["conda"]["executable"] == "conda-a"


def test_generator_picker_does_not_block_switch_and_rejects_stale_workspace(tmp_path, monkeypatch):
    from pyruns.web import runtime as runtime_module

    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    shell_file = workspace_a / "seed.sh"
    shell_file.write_text("echo from-a\n", encoding="utf-8")
    runtime = _build_runtime(workspace_a, owns_task_lifecycle=False)
    entered = threading.Event()
    release = threading.Event()
    switched = threading.Event()
    errors: list[BaseException] = []

    def blocked_picker(initial_dir):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("picker test did not release")
        return str(shell_file)

    def pick_file():
        try:
            runtime.pick_generator_shell_file()
        except BaseException as exc:
            errors.append(exc)

    def switch_workspace():
        try:
            runtime.change_run_root(str(workspace_b))
        finally:
            switched.set()

    monkeypatch.setattr(runtime_module, "native_picker_available", lambda: True)
    monkeypatch.setattr(runtime_module, "choose_shell_file", blocked_picker)
    picker_thread = threading.Thread(target=pick_file)
    switch_thread = threading.Thread(target=switch_workspace)
    try:
        picker_thread.start()
        assert entered.wait(2)
        switch_thread.start()
        assert switched.wait(2), "native picker held the workspace lock"
    finally:
        release.set()
        picker_thread.join(timeout=5)
        switch_thread.join(timeout=5)
        runtime.shutdown()

    assert not picker_thread.is_alive()
    assert not switch_thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], runtime_module.WorkspaceChangedError)
    assert "Workspace changed" in str(errors[0])


def test_runtime_reload_reclaims_idle_workspace_managers(tmp_path):
    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    managers = []

    class DummyTaskManager:
        def __init__(self, tasks_dir: str):
            self.tasks_dir = tasks_dir
            self.shutdown_count = 0

        def shutdown(self) -> None:
            self.shutdown_count += 1

    def make_task_manager(tasks_dir: str):
        manager = DummyTaskManager(tasks_dir)
        managers.append(manager)
        return manager

    runtime = PyrunsRuntime(root_dir=str(workspace_a), task_manager_factory=make_task_manager)
    first_manager = runtime.task_manager

    runtime.reload(str(workspace_b))

    assert first_manager.shutdown_count == 1
    assert managers == [first_manager]
    second_manager = runtime.task_manager
    runtime.reload(str(workspace_a))

    assert second_manager.shutdown_count == 1
    replacement_manager = runtime.task_manager
    assert replacement_manager is not first_manager
    runtime.shutdown()
    assert first_manager.shutdown_count == 1
    assert second_manager.shutdown_count == 1
    assert replacement_manager.shutdown_count == 1


def test_runtime_reclaims_a_background_manager_after_its_active_task_finishes(tmp_path):
    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")

    class DummyTaskManager:
        def __init__(self, tasks_dir: str):
            self.tasks_dir = tasks_dir
            self.tasks = [{"name": "active", "status": "running"}]
            self.is_processing = True
            self.shutdown_count = 0
            self.callbacks = []

        def on_change(self, callback) -> None:
            self.callbacks.append(callback)

        def off_change(self, callback) -> None:
            self.callbacks.remove(callback)

        def shutdown(self) -> None:
            self.shutdown_count += 1

        def finish(self) -> None:
            self.tasks[0]["status"] = "completed"
            self.is_processing = False
            for callback in list(self.callbacks):
                callback()

    runtime = PyrunsRuntime(
        root_dir=str(workspace_a),
        task_manager_factory=DummyTaskManager,
    )
    background_manager = runtime.task_manager

    runtime.reload(str(workspace_b))
    assert background_manager.shutdown_count == 0

    background_manager.finish()

    assert background_manager.shutdown_count == 1
    assert background_manager.callbacks == []
    runtime.shutdown()


def test_workspace_switch_does_not_terminate_running_task(tmp_path):
    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    (tmp_path / "main.py").write_text(
        "import time\nimport pyruns\npyruns.load()\nprint('started', flush=True)\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    _add_task(workspace_a, "slow")
    runtime = _build_runtime(workspace_a)

    try:
        runtime.start_task("slow")
        task_dir = workspace_a / TASKS_DIR / "slow"
        deadline = time.monotonic() + 10
        pid = None
        while time.monotonic() < deadline:
            info = load_task_info(str(task_dir))
            pids = list(info.get("pids", []) or [])
            if info.get("status") == "running" and pids and pids[-1]:
                pid = int(pids[-1])
                break
            time.sleep(0.05)
        assert pid is not None

        runtime.change_run_root(str(workspace_b))

        assert psutil.pid_exists(pid)
        assert load_task_info(str(task_dir))["status"] == "running"
    finally:
        runtime.shutdown()


def test_web_main_shutdowns_runtime_after_uvicorn_returns(monkeypatch):
    from pyruns.web import app as web_app

    events = []

    class DummyRuntime:
        settings = {"ui_port": 8099}

        def shutdown(self) -> None:
            events.append("shutdown")

    monkeypatch.setattr(web_app, "PyrunsRuntime", DummyRuntime)
    monkeypatch.setattr(
        web_app,
        "find_available_port",
        lambda port, host="127.0.0.1", max_attempts=100: port,
    )
    monkeypatch.setattr(web_app.uvicorn, "run", lambda *args, **kwargs: events.append("run"))

    web_app.main(open_browser=False, port=8123)

    assert events == ["run", "shutdown"]


@pytest.mark.parametrize("stall_on_startup", [True, False], ids=["startup", "refresh"])
def test_ui_serves_logs_and_accepts_tasks_while_update_snapshot_stalls(tmp_path, monkeypatch, stall_on_startup):
    from pyruns import update_release
    from pyruns.web import self_update

    installation = tmp_path / "installation"
    installation.mkdir()
    monkeypatch.setattr(update_release, "installation_root", lambda: installation)
    monkeypatch.setattr(update_release, "current_release_root", lambda: None)

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "finished", status="completed", log_text="visible during the outage\n")
    _add_task(workspace, "pending")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    runtime.detached_task_runs = True
    submitted = []

    def submit_detached_runs(names, **_kwargs):
        submitted.extend(names)
        return names

    monkeypatch.setattr(runtime, "_submit_detached_runs", submit_detached_runs)
    shutdowns = []
    coordinator = self_update.UiUpdateCoordinator(
        lambda: shutdowns.append("shutdown"), current_version=__version__,
    )
    original_read = self_update.selected_release
    stall, entered, recover = threading.Event(), threading.Event(), threading.Event()
    first_read = threading.Event()
    if stall_on_startup:
        stall.set()

    def wait_for_server_reply(fallback):
        if threading.current_thread() is coordinator._version_monitor:
            if stall.is_set():
                entered.set()
                assert recover.wait(timeout=8), "simulated NFS read never returned"
            first_read.set()
        return original_read(fallback)

    monkeypatch.setattr(self_update, "selected_release", wait_for_server_reply)
    monkeypatch.setattr(self_update, "INSTALLED_VERSION_CHECK_SECONDS", 0.05)
    try:
        with TestClient(create_app(runtime, update_coordinator=coordinator)) as client:
            try:
                if not stall_on_startup:
                    assert first_read.wait(4)
                    stall.set()
                assert entered.wait(timeout=4)
                state = client.get("/api/system/info").json()
                assert state["restart_supported"] and state["update_supported"]
                assert state["update_state"] == "idle"
                assert client.get("/api/workspace").json()["workspace_ready"]
                logs = client.get("/api/tasks/finished/logs?log_file_name=run1.log").json()
                log_path = workspace / TASKS_DIR / "finished" / "run_logs" / "run1.log"
                assert logs["content"] == log_path.read_bytes().decode("utf-8")
                created = client.post("/api/generator/create", json={
                    "mode": "yaml", "name_prefix": "during-outage", "append_timestamp": False,
                    "yaml_text": "lr: 0.02\n",
                })
                assert created.status_code == 200, created.text
                name = created.json()["items"][0]["name"]
                assert load_task_info(str(workspace / TASKS_DIR / name))["status"] == "pending"
                assert submitted == []
                response = client.post("/api/tasks/pending/run")
                assert response.status_code == 200, response.text
                response = client.post("/api/tasks/batch/run", json={"task_names": [name]})
                assert response.status_code == 200, response.text
                assert submitted == ["pending", name]

                installed = "9999.0.0"
                metadata = installation / f"pyruns-{installed}.dist-info"
                metadata.mkdir()
                (metadata / "METADATA").write_text(f"Name: pyruns\nVersion: {installed}\n", encoding="utf-8")
                # An explicit probe can see the new version even while the periodic scan is stuck.
                checked = client.get("/api/system/update/check")
                assert checked.status_code == 200 and checked.json()["operation"] == "restart"
                state = client.get("/api/system/info").json()
                assert state["installed_version"] == installed
                assert state["version"] == __version__
                assert state["update_state"] == "restart_required"
                assert state["restart_required"] and state["restart_supported"]
                assert state["update_supported"]
                updated = client.post("/api/system/update", json={"target_version": installed})
                assert updated.status_code == 202 and updated.json()["operation"] == "restart"
                assert shutdowns == ["shutdown"]
                assert not recover.is_set()
            finally:
                recover.set()
            assert client.get("/api/system/info").json()["update_supported"]
    finally:
        coordinator.close()
        runtime.shutdown()


def test_web_main_replaces_idle_server_with_updater_after_shutdown(monkeypatch, tmp_path):
    from pyruns.web import app as web_app

    events = []
    captured = {}

    class DummyRuntime:
        settings = {"ui_port": 8099}
        root_dir = str(tmp_path / "initial-workspace")

        def active_task_count(self) -> int:
            return 0

        def shutdown(self) -> None:
            events.append("runtime-shutdown")

    def fake_run(app_target, **_kwargs):
        events.append("server-run")
        captured["session_state"] = app_target.state.session_recovery.path
        captured["session_scope"] = app_target.state.session_scope
        client = TestClient(app_target, base_url="http://127.0.0.1")
        assert client.get("/?token=private-token", follow_redirects=False).status_code == 303
        response = client.post(
            "/api/system/update",
            json={"target_version": "9999.0.0"},
        )
        assert response.status_code == 202
        app_target.state.runtime.root_dir = str(tmp_path / "switched-workspace")

    def fake_replace(**kwargs):
        captured["handoff_state"] = web_app.os.environ.get(web_app._UI_SESSION_STATE_ENV)
        captured["handoff_scope"] = web_app.os.environ.get(web_app._UI_SESSION_SCOPE_ENV)
        events.append(("replace", kwargs))

    monkeypatch.setattr(web_app, "PyrunsRuntime", DummyRuntime)
    monkeypatch.setattr(
        web_app,
        "find_available_port",
        lambda port, host="127.0.0.1", max_attempts=100: port,
    )
    monkeypatch.setattr(web_app, "_request_server_shutdown", lambda: events.append("server-stop"))
    monkeypatch.setattr(web_app.uvicorn, "run", fake_run)
    monkeypatch.setattr(web_app, "replace_process_with_updater", fake_replace)
    monkeypatch.delenv(web_app._UI_SESSION_STATE_ENV, raising=False)
    monkeypatch.delenv(web_app._UI_SESSION_SCOPE_ENV, raising=False)

    web_app.main(open_browser=False, port=8123, access_token="private-token")

    assert events[:3] == ["server-run", "server-stop", "runtime-shutdown"]
    assert events[3][0] == "replace"
    replacement = events[3][1]
    assert replacement["port"] == 8123
    assert replacement["token"] == "private-token"
    assert replacement["previous_version"] == __version__
    assert set(replacement) == {"port", "token", "previous_version", "target_version"}
    assert replacement["target_version"] == "9999.0.0"
    assert captured["handoff_state"] == captured["session_state"]
    assert captured["handoff_scope"] == captured["session_scope"]
    assert web_app._UI_SESSION_STATE_ENV not in web_app.os.environ
    assert web_app._UI_SESSION_SCOPE_ENV not in web_app.os.environ


def test_web_main_restarts_idle_server_after_external_package_change(monkeypatch):
    from pyruns.web import app as web_app

    # Keep both sides of the simulated upgrade independent of the installed package.
    monkeypatch.setattr(web_app, "__version__", "0.3.33")
    events = []

    class DummyRuntime:
        settings = {"ui_port": 8099}

        def active_task_count(self) -> int:
            return 0

        def shutdown(self) -> None:
            events.append("runtime-shutdown")

    def fake_run(app_target, **_kwargs):
        events.append("server-run")
        with TestClient(app_target, base_url="http://127.0.0.1") as client:
            assert client.get("/?token=private-token", follow_redirects=False).status_code == 303
            deadline = time.monotonic() + 3
            while not app_target.state.update_coordinator.restart_required and time.monotonic() < deadline:
                time.sleep(0.01)
            info = client.get("/api/system/info")
            assert info.json()["version"] == "0.3.33"
            assert info.json()["installed_version"] == "0.4.0"
            assert info.json()["restart_required"] is True
            assert client.post("/api/system/restart").status_code == 202

    def fake_restart(**kwargs):
        events.append(("restart", kwargs))

    monkeypatch.setattr(web_app, "PyrunsRuntime", DummyRuntime)
    monkeypatch.setattr(
        web_app,
        "find_available_port",
        lambda port, host="127.0.0.1", max_attempts=100: port,
    )
    monkeypatch.setattr(
        "pyruns.web.self_update.selected_release",
        lambda _fallback: ("0.4.0", None),
    )
    monkeypatch.setattr(web_app, "_request_server_shutdown", lambda: events.append("server-stop"))
    monkeypatch.setattr(web_app.uvicorn, "run", fake_run)
    monkeypatch.setattr(web_app, "restart_ui_after_handoff", fake_restart)

    web_app.main(open_browser=False, port=8123, access_token="private-token")

    assert events[:3] == ["server-run", "server-stop", "runtime-shutdown"]
    assert events[3][0] == "restart"
    restart = events[3][1]
    assert restart["installed_version"] == ""
    assert set(restart) == {"port", "token", "previous_version", "installed_version"}


@pytest.mark.parametrize("slow_request", [False, True])
def test_live_web_server_gracefully_hands_idle_update_to_replacer(tmp_path, slow_request):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])

    token = "live-update-smoke-token"
    code = f"""
import asyncio, faulthandler, json
from fastapi.responses import StreamingResponse
from pyruns.web import app
faulthandler.dump_traceback_later(5, repeat=True)
original_create_app = app.create_app
def create_app(*args, **kwargs):
    result = original_create_app(*args, **kwargs)
    @result.get('/api/slow-update-test')
    async def slow_response():
        async def chunks():
            yield b'started\\n'
            await asyncio.sleep(60)
        return StreamingResponse(chunks())
    result.router.routes.insert(0, result.router.routes.pop())
    return result
app.create_app = create_app
app.replace_process_with_updater = lambda **kwargs: print(
    'REPLACED=' + json.dumps(kwargs, sort_keys=True), flush=True)
app.main(open_browser=False, port={port}, access_token={token!r})
"""
    environment = os.environ.copy()
    environment[ENV_KEY_ROOT] = str(tmp_path)
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    pending_response = None
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client_socket:
                client_socket.settimeout(0.1)
                if client_socket.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.05)
        assert process.poll() is None

        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        opener.open(f"http://127.0.0.1:{port}/?token={token}", timeout=5).read()
        if slow_request:
            pending_response = opener.open(
                f"http://127.0.0.1:{port}/api/slow-update-test", timeout=5,
            )
            assert pending_response.read(1) == b"s"
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/system/update",
            data=b"",
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with opener.open(request, timeout=5) as response:
            assert response.status == 202

        try:
            stdout, stderr = process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate(timeout=5)
            pytest.fail(f"UI handoff exceeded 15 seconds.\nstdout:\n{stdout}\nstderr:\n{stderr}")
    finally:
        if pending_response is not None:
            pending_response.close()
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)

    assert process.returncode == 0, stdout + stderr
    replacement = next(
        json.loads(line.removeprefix("REPLACED="))
        for line in stdout.splitlines()
        if line.startswith("REPLACED=")
    )
    assert replacement["port"] == port
    assert replacement["previous_version"] == __version__
    assert replacement["token"] == token
    assert set(replacement) == {"port", "token", "previous_version", "target_version"}


def test_tasks_and_task_detail_endpoints_return_data(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="completed", log_text="epoch 1\n")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    tasks_response = client.get("/api/tasks", params={"limit": 10})
    detail_response = client.get("/api/tasks/alpha")

    assert tasks_response.status_code == 200
    assert tasks_response.json()["items"][0]["name"] == "alpha"
    assert detail_response.status_code == 200
    assert detail_response.json()["config"]["model"] == "tiny"


@pytest.mark.parametrize("has_receipt", [True, False], ids=["remote-receipt", "local-exited"])
def test_manager_reads_finished_attempt_without_taking_task_file_lock(tmp_path, monkeypatch, capsys, has_receipt):
    from pyruns.cli.app import main as cli_main
    from pyruns.utils import info_io
    from pyruns.utils.runner_device import local_runner_device, local_runner_host
    from pyruns.utils.run_result import write_run_result

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "train", status="running")
    task_dir = workspace / TASKS_DIR / "train"
    if has_receipt:
        owner = {"runner_id": "node:42:first", "runner_host": "node"}
    else:
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        assert child.wait(timeout=5) == 0
        owner = {"runner_host": local_runner_host(), "runner_device": local_runner_device(),
                 "runner_id": f"{local_runner_host()}:{child.pid}:first", "pids": [child.pid]}
    info_io.update_task_metadata(str(task_dir), lambda row: row.update(
        **owner, run_index=1, _attempt_id="first", run_attempt_ids=["first"],
    ))
    original = (task_dir / "task_info.json").read_bytes()
    monkeypatch.setattr(TaskManager, "_scheduler_loop", lambda self: None)
    runtime = PyrunsRuntime(str(workspace))
    runtime.detached_task_runs = True
    try:
        client = TestClient(create_app(runtime))
        exit_code = 137 if has_receipt else None
        observed_status = "failed" if has_receipt else "running"
        if has_receipt:
            write_run_result(str(task_dir), dict(
                run_index=1, runner_id=owner["runner_id"], attempt_id="first", status="failed",
                finish_time="2026-11-29_10-00-00", exit_code=exit_code,
            ))
        with monkeypatch.context() as patcher:
            patcher.setattr(info_io.RevisionFile, "edit", lambda *_a, **_kw: pytest.fail("viewer took a task file lock"))
            assert client.get("/api/tasks?summary=true").json()["items"][0]["status"] == observed_status
            detail = client.get("/api/tasks/train").json()
            assert (detail["status"], detail["exit_codes"]) == (observed_status, [exit_code])
            compared = client.get("/api/tasks/train/runs/1/compare?other_run=1").json()["right"]
            exported = json.loads(runtime.export_tasks_json(["train"], set()))["tasks"][0]["runs"][0]
            for run in (compared, exported):
                assert (run["status"], run["exit_code"]) == (observed_status, exit_code)
            args = ["-w", str(workspace)]
            capsys.readouterr()
            assert cli_main([*args, "show", "train", "--json"]) == 0
            assert json.loads(capsys.readouterr().out)["status"] == "failed"
            assert cli_main([*args, "wait", "train", "--timeout", "1"]) == 1
            assert "failed" in capsys.readouterr().out
            assert (task_dir / "task_info.json").read_bytes() == original
        if not has_receipt:
            runtime.task_manager._publish_next_local_recovery()
            assert client.get("/api/tasks?summary=true").json()["items"][0]["status"] == "failed"
            assert info_io.load_task_metadata(str(task_dir))["status"] == "failed"
        assert runtime.rename_task("train", "finished")["status"] == "failed"
        assert info_io.load_task_metadata(str(task_dir.parent / "finished"))["exit_codes"] == [exit_code]
    finally:
        runtime.shutdown()


def test_slow_manager_scan_keeps_workspace_and_cached_list_responsive(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from pyruns.core import task_manager as task_manager_module

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "visible", status="completed")
    runtime = PyrunsRuntime(str(workspace))
    runtime.detached_task_runs = True
    entered, release = threading.Event(), threading.Event()
    try:
        assert runtime.list_tasks(summary=True).total == 1
        save_yaml(str(workspace / TASKS_DIR / "visible" / CONFIG_FILENAME), {"model": "changed"})
        read = task_manager_module.read_task_payload_snapshot

        def paused(*args, **kwargs):
            entered.set()
            assert release.wait(5)
            return read(*args, **kwargs)

        monkeypatch.setattr(task_manager_module, "read_task_payload_snapshot", paused)
        with ThreadPoolExecutor(2) as pool:
            slow = pool.submit(runtime.list_tasks, summary=True, force_refresh=True)
            try:
                assert entered.wait(2)
                assert pool.submit(runtime.get_workspace_info, include_templates=False).result(1)["run_root"]
                assert pool.submit(runtime.list_tasks, summary=True).result(1).items[0]["name"] == "visible"
            finally:
                release.set()
            assert slow.result(2).total == 1
        assert runtime.get_task("visible", refresh=False)["config"]["model"] == "changed"
    finally:
        release.set()
        runtime.shutdown()


@pytest.mark.parametrize("operation", ["manager", "refresh", "templates"])
def test_followers_of_a_blocked_workspace_read_can_retry(tmp_path, monkeypatch, operation):
    from concurrent.futures import ThreadPoolExecutor

    from pyruns.web import runtime as runtime_module

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "visible")
    runtime = PyrunsRuntime(str(workspace))
    runtime.detached_task_runs = True
    monkeypatch.setattr(runtime_module, "WORKSPACE_IO_JOIN_SECONDS", 0.1)
    entered, release = threading.Event(), threading.Event()

    route = "/api/tasks?summary=true&force_refresh=true"
    owner, method = runtime, "_task_manager_factory"
    if operation == "refresh":
        runtime.ensure_tasks_loaded()
        owner, method = runtime.task_manager, "refresh_from_disk"
    elif operation == "templates":
        route = "/api/templates"
        owner, method = runtime, "_read_template_options"
    read = getattr(owner, method)

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return read(*args, **kwargs)

    monkeypatch.setattr(owner, method, paused)
    try:
        with TestClient(create_app(runtime)) as client, ThreadPoolExecutor(2) as pool:
            ongoing = pool.submit(client.get, route)
            try:
                assert entered.wait(3)
                blocked = pool.submit(client.get, route).result(2)
                assert blocked.status_code == 503 and "still" in blocked.json()["detail"]
                assert not ongoing.done()
                assert client.get("/api/system/info").status_code == 200
                if operation == "refresh":
                    assert client.get("/api/tasks?summary=true").json()["items"][0]["name"] == "visible"
                if operation == "manager":
                    created = client.post("/api/generator/create", json={
                        "name_prefix": "created", "mode": "yaml", "yaml_text": "epochs: 1", "append_timestamp": False,
                    })
                    assert created.status_code == 200 and created.json()["count"] == 1
                    assert (workspace / TASKS_DIR / "created" / TASK_INFO_FILENAME).is_file()
            finally:
                release.set()
            assert ongoing.result(3).status_code == 200
            assert client.get(route).status_code == 200
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("route, method", [
    ("/api/workspace", "get_workspace_info"),
    ("/api/templates", "list_templates"),
    ("/api/tasks", "list_tasks"),
])
def test_workspace_read_deadline_covers_the_first_request(tmp_path, monkeypatch, route, method):
    from pyruns.web import app as web_app

    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    entered, release, finished = (threading.Event() for _ in range(3))
    read = getattr(runtime, method)
    calls = []

    def blocked(**kwargs):
        calls.append(method)
        entered.set()
        try:
            assert release.wait(5)
            return read(**kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(runtime, method, blocked)
    monkeypatch.setattr(web_app, "WORKSPACE_READ_TIMEOUT_SEC", 0.3)
    monkeypatch.setattr(web_app, "MAX_WORKSPACE_READS", 1)
    try:
        with TestClient(create_app(runtime)) as client:
            try:
                assert client.get(route).status_code == 504
                assert entered.is_set() and not finished.is_set()
                for _ in range(3):
                    assert client.get(route).status_code == 503
                assert calls == [method]
                assert client.get("/api/system/info").status_code == 200
            finally:
                release.set()
            assert finished.wait(3)
            assert client.get(route).status_code == 200
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("include_tracks", [True, False])
def test_run_and_cancel_task_endpoints_delegate_to_runtime(tmp_path, include_tracks):
    from pyruns.utils import track_store
    from pyruns.utils.info_io import update_task_metadata

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    values = list(range(track_store.INLINE_TRACK_POINTS))
    update_task_info(str(workspace / TASKS_DIR / "alpha"), lambda info: info.update(tracks=[{"loss": values}]))
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    params = {} if include_tracks else {"include_tracks": False}

    def fake_start(task_name: str) -> bool:
        read.assert_not_called()
        task_dir = workspace / TASKS_DIR / task_name

        def apply(info):
            now = time.time()
            info.update(
                {
                    "status": "running",
                    "runner_id": "other-host:123:test-runner",
                    "runner_host": "other-host",
                    "lease_heartbeat": now,
                    "lease_until": now + 60,
                }
            )

        update_task_metadata(str(task_dir), apply)
        return True

    def fake_cancel(task_name: str, **_identity: object) -> bool:
        read.assert_not_called()
        task_dir = workspace / TASKS_DIR / task_name

        def apply(info):
            info["status"] = "cancelled"

        update_task_metadata(str(task_dir), apply)
        return True

    with patch.object(track_store, "read_tracks", wraps=track_store.read_tracks) as read:
        with patch.object(runtime.task_manager, "start_task_now", side_effect=fake_start):
            run_response = client.post("/api/tasks/alpha/run", params=params, json={})
        assert read.call_count == int(include_tracks)
        read.reset_mock()
        with patch.object(runtime.task_manager, "request_task_cancel", side_effect=fake_cancel):
            cancel_response = client.post("/api/tasks/alpha/cancel", params=params)
        assert read.call_count == int(include_tracks)

    assert run_response.status_code == 200
    assert run_response.json()["task"]["status"] == "running"
    assert cancel_response.status_code == 200
    assert cancel_response.json()["task"]["status"] == "cancelled"
    expected_tracks = [{"loss": values}] if include_tracks else []
    assert run_response.json()["task"]["tracks"] == cancel_response.json()["task"]["tracks"] == expected_tracks


@pytest.mark.parametrize("published", [False, True])
def test_stop_timeout_keeps_other_requests_responsive_and_preserves_its_run(tmp_path, monkeypatch, published):
    from concurrent.futures import ThreadPoolExecutor

    from pyruns.core import task_manager as manager_module
    from pyruns.utils.info_io import load_task_metadata
    from pyruns.web import app as web_app

    workspace = _make_workspace(tmp_path, "main")
    for name in ("blocked", "other"):
        _add_task(workspace, name)
        update_task_info(str(workspace / TASKS_DIR / name), lambda info: info.update(
            status="queued", runner_id="other-host:123:runner", runner_host="other-host",
            lease_until=time.time() + 60,
        ))
    target = workspace / TASKS_DIR / "blocked"
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    update = manager_module.update_task_metadata

    def stall(path, change, **kwargs):
        if Path(path) != target or change.__name__ != "_prepare_request":
            return update(path, change, **kwargs)
        result = update(path, change, **kwargs) if published else None
        entered.set()
        try:
            assert release.wait(6)
            return result if published else update(path, change, **kwargs)
        finally:
            done.set()

    monkeypatch.setattr(web_app, "STOP_REQUEST_TIMEOUT_SEC", 0.5)
    monkeypatch.setattr(manager_module, "update_task_metadata", stall)
    try:
        with TestClient(create_app(runtime)) as client, ThreadPoolExecutor(2) as pool:
            stop = pool.submit(client.post, "/api/tasks/blocked/cancel?include_tracks=false")
            try:
                assert entered.wait(3)
                assert stop.result(3).status_code == 504
                assert client.post("/api/tasks/blocked/cancel").status_code == 409
                assert pool.submit(client.get, "/api/tasks?refresh=false").result(2).status_code == 200
                other = pool.submit(client.post, "/api/tasks/other/cancel?include_tracks=false").result(3)
                assert other.status_code == 200
                if not published:
                    update(str(target), lambda info: info.update(run_index=2, _attempt_id="next-run"))
            finally:
                release.set()
            assert done.wait(4)
        assert bool(load_task_metadata(str(target)).get("cancel_requested_at")) is published
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("lease_offset", [-60, 60])
@pytest.mark.parametrize("curve_failure", [False, True], ids=["readable-curves", "unreadable-curves"])
def test_cancel_task_endpoint_requests_foreign_runner_cancellation(tmp_path, monkeypatch, lease_offset, curve_failure):
    from pyruns.utils import track_store
    from pyruns.utils.info_io import load_task_metadata

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    runtime = _build_runtime(workspace)
    runtime.ensure_tasks_loaded()
    task_dir = workspace / TASKS_DIR / "alpha"
    update_task_info(
        str(task_dir),
        lambda info: info.update(
            {
                "runner_id": "other-host:123:abcdef",
                "runner_host": "other-host",
                "lease_heartbeat": time.time(),
                "lease_until": time.time() + lease_offset,
                "pids": [987654],
                "tracks": [{"loss": list(range(track_store.INLINE_TRACK_POINTS))}],
            }
        ),
    )
    runtime.task_manager.refresh_from_disk(task_ids=["alpha"], force_all=True)
    client = TestClient(create_app(runtime))
    local_stop = client.post("/api/tasks/alpha/cancel", params={"local_only": True})
    assert local_stop.status_code == 400
    assert local_stop.json()["detail"] == "Stop this task on other-host."
    assert not load_task_metadata(str(task_dir)).get("cancel_requested_at")
    requested_before_read = []
    original_read = track_store.read_tracks

    def read(*args, **kwargs):
        requested_before_read.append(bool(load_task_metadata(str(task_dir))["cancel_requested_at"]))
        if curve_failure:
            raise OSError("curve storage unavailable")
        return original_read(*args, **kwargs)

    with monkeypatch.context() as patcher:
        patcher.setattr(track_store, "read_tracks", read)
        response = client.post("/api/tasks/alpha/cancel")

    assert response.status_code == 200, response.text
    assert requested_before_read == [True]
    assert response.json()["task"]["status"] == "running"
    assert bool(response.json()["task"]["_load_error"]) is curve_failure
    info = load_task_info(str(task_dir))
    assert info["cancel_requested_at"]
    assert info["runner_id"] == "other-host:123:abcdef"


def test_cancel_task_endpoint_reconciles_expired_local_runner(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    runtime = _build_runtime(workspace)
    runtime.ensure_tasks_loaded()
    task_dir = workspace / TASKS_DIR / "alpha"
    update_task_info(
        str(task_dir),
        lambda info: info.update(
            {
                "runner_id": f"{runtime.task_manager.runner_host}:987654320:expired",
                "runner_host": runtime.task_manager.runner_host,
                "runner_device": local_runner_device(),
                "lease_heartbeat": time.time() - 120,
                "lease_until": time.time() - 60,
                "pids": [987654321],
            }
        ),
    )
    client = TestClient(create_app(runtime))

    with patch("pyruns.core.task_manager.kill_process") as kill_process:
        response = client.post("/api/tasks/alpha/cancel")

    assert response.status_code == 200, response.text
    assert response.json()["task"]["status"] == "cancelled"
    info = load_task_info(str(task_dir))
    assert info["status"] == "cancelled"
    assert info["cancel_requested_at"]
    assert "runner_id" not in info
    kill_process.assert_not_called()


def test_run_task_endpoint_rejects_unclaimed_start(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    with patch.object(runtime.task_manager, "start_task_now", return_value=False):
        response = client.post("/api/tasks/alpha/run", json={})

    assert response.status_code == 400
    assert "could not be started" in response.json()["detail"]

def test_batch_run_rejects_removed_execution_mode_field(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    runtime = _build_runtime(workspace)
    runtime.task_manager.max_workers = 1
    client = TestClient(create_app(runtime))

    response = client.post(
        "/api/tasks/batch/run",
        json={
            "task_names": ["alpha"],
            "execution_mode": "proces",
            "max_workers": 4,
        },
    )

    assert response.status_code == 422
    assert runtime.task_manager.max_workers == 1
    assert runtime.get_task("alpha", refresh=True)["status"] == "pending"
    info = json.loads((workspace / TASKS_DIR / "alpha" / TASK_INFO_FILENAME).read_text(encoding="utf-8"))
    assert info["status"] == "pending"


def test_run_task_rejects_removed_execution_mode_field(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.post("/api/tasks/alpha/run", json={"execution_mode": "proces"})

    assert response.status_code == 422
    assert runtime.get_task("alpha", refresh=True)["status"] == "pending"
    info = json.loads((workspace / TASKS_DIR / "alpha" / TASK_INFO_FILENAME).read_text(encoding="utf-8"))
    assert info["status"] == "pending"


def test_logs_endpoint_returns_history_and_available_logs(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running", log_text="line 1\nline 2\n")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/tasks/alpha/logs")

    assert response.status_code == 200
    payload = response.json()
    assert payload["selected_log"] == "run1.log"
    assert "run1.log" in payload["available_logs"]
    assert "line 1" in payload["content"]


def test_tasks_endpoint_discovers_external_task_dirs_on_refresh(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    assert client.get("/api/tasks", params={"limit": 10_000}).json()["total"] == 1

    _add_task(workspace, "beta")
    runtime.invalidate_cache()
    response = client.get("/api/tasks", params={"limit": 10_000, "refresh": True, "summary": True})

    assert response.status_code == 200
    names = {task["name"] for task in response.json()["items"]}
    assert names == {"alpha", "beta"}


@pytest.mark.parametrize("route, expected_status", [
    ("/api/tasks/alpha", 200),
    ("/api/tasks/alpha?refresh=false", 200),
    ("/api/tasks/missing", 404),
    ("/api/tasks/missing?refresh=false", 404),
    ("/api/tasks/alpha/logs", 200),
])
def test_default_runtime_first_task_read_loads_only_requested_task(
    tmp_path, monkeypatch, route, expected_status,
):
    workspace = _make_workspace(tmp_path, "main")
    for name in ("alpha", "beta", "gamma"):
        _add_task(workspace, name, status="completed", log_text="finished\n")
    monkeypatch.setattr(TaskManager, "_scheduler_loop", lambda self: None)
    original_load = TaskManager._load_task_dir
    original_scan = TaskManager._scan_task_dir_names
    with patch.object(TaskManager, "_load_task_dir", autospec=True, side_effect=original_load) as load:
        with patch.object(TaskManager, "_scan_task_dir_names", autospec=True, side_effect=original_scan) as scan:
            # Use the production factory: the usual test helper scans eagerly.
            runtime = PyrunsRuntime(str(workspace))
            try:
                with TestClient(create_app(runtime)) as client:
                    response = client.get(route)
                assert response.status_code == expected_status
                requested = "missing" if "/missing" in route else "alpha"
                assert [call.args[1] for call in load.call_args_list] == [requested]
                scan.assert_not_called()
                if expected_status == 200:
                    if route.endswith("/logs"):
                        assert "finished" in response.json()["content"]
                    else:
                        assert response.json()["config"] == {"lr": 0.01, "model": "tiny"}
            finally:
                runtime.shutdown()


def test_config_views_preserve_complete_web_responses(tmp_path, monkeypatch):
    from pyruns.core import task_manager as manager_mod

    workspace = _make_workspace(tmp_path, "main")
    documents = {
        "plain": "value: 7\nnested: {items: [1, 2]}\n",
        "environment": "value: ${oc.env:PYRUNS_VIEW_ENV}\n",
        "nonstring": "1: one\nfalse: no\n0.5: ratio\n",
        "invalid_interpolation": "value: ${broken\n",
    }
    for name, document in documents.items():
        _add_task(workspace, name)
        (workspace / TASKS_DIR / name / CONFIG_FILENAME).write_text(document, encoding="utf-8")

    original_read = manager_mod.read_task_payload_snapshot

    def full_config_read(task_dir, info, **_kwargs):
        return original_read(task_dir, info, config_view=False)

    captures = []
    for reader in (full_config_read, original_read):
        monkeypatch.setattr(manager_mod, "read_task_payload_snapshot", reader)
        monkeypatch.setenv("PYRUNS_VIEW_ENV", "first")
        runtime = PyrunsRuntime(str(workspace))
        captured = []
        try:
            with TestClient(create_app(runtime)) as client:
                for summary in (True, False):
                    response = client.get("/api/tasks", params={
                        "summary": summary, "refresh": False, "sort": "name_asc", "limit": 100,
                    })
                    assert response.status_code == 200
                    payload = response.json()
                    assert {task["name"] for task in payload["items"]} == set(documents)
                    captured.append(payload)
                monkeypatch.setenv("PYRUNS_VIEW_ENV", "second")
                for name in documents:
                    response = client.get(f"/api/tasks/{name}")
                    assert response.status_code == 200
                    payload = response.json()
                    assert bool(payload.get("_load_error")) is name.startswith("invalid_")
                    if name == "environment":
                        assert payload["config"]["value"] == "${oc.env:PYRUNS_VIEW_ENV}"
                    if name == "nonstring":
                        assert payload["config"] == {"1": "one", "false": False, "0.5": "ratio"}
                    captured.append(payload)
                for query in ("value", "oc.env", "items"):
                    response = client.get("/api/tasks", params={
                        "query": query, "search_field": "config", "summary": True, "refresh": False,
                    })
                    assert response.status_code == 200
                    assert response.json()["total"] > 0
                    captured.append(response.json())
        finally:
            runtime.shutdown()
        captures.append(captured)
    assert captures[0] == captures[1]


def test_default_runtime_partial_task_cache_preserves_refresh_behavior(
    tmp_path, monkeypatch, freeze_file_attributes,
):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    _add_task(workspace, "beta")
    monkeypatch.setattr(TaskManager, "_scheduler_loop", lambda self: None)
    runtime = PyrunsRuntime(str(workspace))
    try:
        assert runtime.get_task("alpha", refresh=False)["config"]["lr"] == 0.01
        task_dir = workspace / TASKS_DIR / "alpha"
        config_path = task_dir / CONFIG_FILENAME
        original_size = config_path.stat().st_size
        freeze_file_attributes(config_path)
        config_path.write_text("lr: 0.2\n".ljust(original_size), encoding="utf-8", newline="")
        assert runtime.get_task("alpha", refresh=False)["config"]["lr"] == 0.01
        assert runtime.get_task("alpha", refresh=True)["config"] == {"lr": 0.2}
        assert runtime.get_task("beta", refresh=False)["name"] == "beta"
        (task_dir / TASK_INFO_FILENAME).unlink()
        assert runtime.get_task("alpha", refresh=False) is not None
        assert runtime.get_task("alpha", refresh=True) is None
        assert runtime.list_tasks(refresh=False).total == 1

        _add_task(workspace, "external")
        assert runtime.get_task("external", refresh=False) is None
        assert runtime.get_task("external", refresh=True)["name"] == "external"
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("operation", ["list", "search", "events", "count"])
def test_default_runtime_workspace_reads_discover_tasks_after_partial_load(
    tmp_path, monkeypatch, operation,
):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="completed")
    _add_task(workspace, "beta", status="queued")
    monkeypatch.setattr(TaskManager, "_scheduler_loop", lambda self: None)
    runtime = PyrunsRuntime(str(workspace))
    try:
        assert runtime.get_task("alpha", refresh=False)["name"] == "alpha"
        assert [task["name"] for task in runtime.task_manager.tasks] == ["alpha"]
        if operation in {"list", "search"}:
            with TestClient(create_app(runtime)) as client:
                response = client.get("/api/tasks", params={
                    "query": "beta" if operation == "search" else "",
                    "refresh": False, "summary": True,
                })
            assert response.status_code == 200
            payload = response.json()
            expected = {"beta"} if operation == "search" else {"alpha", "beta"}
            assert {task["name"] for task in payload["items"]} == expected
            assert payload["total"] == len(expected)
        elif operation == "events":
            root, manager = runtime.get_task_event_stream_context()
            assert {task["name"] for task in manager.tasks} == {"alpha", "beta"}
            runtime.release_task_event_stream_context(root, manager)
        else:
            assert runtime.active_task_count() == 1
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("operation", ["run", "batch_run", "batch_delete", "export"])
def test_default_runtime_actions_discover_workspace_once(tmp_path, monkeypatch, operation):
    workspace = _make_workspace(tmp_path, "main")
    for name in ("alpha", "beta", "gamma"):
        _add_task(workspace, name)
    monkeypatch.setattr(TaskManager, "_scheduler_loop", lambda self: None)
    runtime = PyrunsRuntime(str(workspace))
    try:
        # Reading one task must not leave later workspace actions partially loaded.
        assert runtime.get_task("alpha", refresh=False)["name"] == "alpha"
        manager = runtime.task_manager
        submitted = []

        def submit(task, run_index, *, independent=False):
            assert {item["name"] for item in manager.tasks} == {"alpha", "beta", "gamma"}
            submitted.append(task["name"])

        monkeypatch.setattr(manager, "_submit_task", submit)
        with patch.object(manager, "_scan_task_dir_names", wraps=manager._scan_task_dir_names) as scan:
            with patch.object(manager, "load_task_by_name", wraps=manager.load_task_by_name) as load:
                if operation == "run":
                    assert runtime.start_task("beta")["status"] == "running"
                    assert submitted == ["beta"]
                elif operation == "batch_run":
                    result = runtime.start_tasks_batch(["beta", "gamma"], max_workers=1)
                    assert result["count"] == 2
                    assert [item["status"] for item in result["items"]] == ["running", "queued"]
                    assert submitted == ["beta"]
                elif operation == "batch_delete":
                    assert runtime.delete_tasks_batch(["beta", "gamma"])["count"] == 2
                    assert runtime.list_tasks(refresh=False).total == 1
                else:
                    for name in ("beta", "gamma"):
                        update_task_info(str(workspace / TASKS_DIR / name), lambda info: info.update(
                            {"records": [{"loss": 0.5}]},
                        ))
                    csv_text = runtime.export_tasks_csv(["beta", "gamma"])
                    assert "beta" in csv_text and "gamma" in csv_text and "loss" in csv_text
                if operation == "export":
                    scan.assert_not_called()
                    assert [args.args[0] for args in load.call_args_list] == ["beta", "gamma"]
                else:
                    assert scan.call_count == 1
                    load.assert_not_called()
    finally:
        runtime.shutdown()


def test_default_runtime_partial_load_and_log_context_follow_workspace_switch(tmp_path, monkeypatch):
    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    _add_task(workspace_a, "alpha")
    _add_task(workspace_a, "unread")
    _add_task(workspace_b, "alpha")
    save_yaml(str(workspace_b / TASKS_DIR / "alpha" / CONFIG_FILENAME), {"lr": 0.3})
    monkeypatch.setattr(TaskManager, "_scheduler_loop", lambda self: None)
    runtime = PyrunsRuntime(str(workspace_a))
    try:
        root, task = runtime.get_task_log_stream_context("alpha")
        assert Path(root) == workspace_a
        assert Path(task["dir"]) == workspace_a / TASKS_DIR / "alpha"
        first = runtime.task_manager
        assert {item["name"] for item in first.tasks} == {"alpha"}
        runtime.reload(str(workspace_b))
        assert first._shutdown_event.is_set()
        assert runtime.get_task("alpha", refresh=False)["config"]["lr"] == 0.3
        runtime.reload(str(workspace_a))
        assert runtime.task_manager is not first
        assert runtime.list_tasks(refresh=False).total == 2
    finally:
        runtime.shutdown()


def test_default_runtime_retains_partially_loaded_active_manager(tmp_path, monkeypatch):
    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    _add_task(workspace_a, "alpha", status="queued")
    _add_task(workspace_a, "unread")
    monkeypatch.setattr(TaskManager, "_scheduler_loop", lambda self: None)
    runtime = PyrunsRuntime(str(workspace_a))
    try:
        assert runtime.get_task("alpha")["status"] == "queued"
        manager = runtime.task_manager
        runtime.reload(str(workspace_b))
        assert not manager._shutdown_event.is_set()
        update_task_info(str(workspace_a / TASKS_DIR / "alpha"), lambda info: info.update(
            {"status": "completed"},
        ))
        manager.refresh_from_disk(task_ids=["alpha"])
        manager.trigger_update()
        assert manager._shutdown_event.is_set()
    finally:
        runtime.shutdown()


def test_default_runtime_dispatches_full_batch_after_partial_read_and_workspace_switch(tmp_path):
    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    release_file = tmp_path / "release-tasks"
    (tmp_path / "main.py").write_text(
        "import time\nfrom pathlib import Path\nimport pyruns\npyruns.load()\n"
        "deadline = time.monotonic() + 15\n"
        f"while not Path({str(release_file)!r}).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.01)\nprint('finished', flush=True)\n",
        encoding="utf-8",
    )
    _add_task(workspace_a, "read-only", status="completed")
    for name in ("alpha", "beta"):
        _add_task(workspace_a, name)
    runtime = PyrunsRuntime(str(workspace_a))
    try:
        assert runtime.get_task("read-only")["status"] == "completed"
        result = runtime.start_tasks_batch(["alpha", "beta"], max_workers=1)
        assert [item["status"] for item in result["items"]] == ["running", "queued"]
        manager = runtime.task_manager
        runtime.reload(str(workspace_b))
        assert not manager._shutdown_event.is_set()
        release_file.touch()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            tasks = [manager.get_task(name) for name in ("alpha", "beta")]
            if all(task["status"] == "completed" for task in tasks) and manager._shutdown_event.is_set():
                break
            time.sleep(0.02)
        assert [task["status"] for task in tasks] == ["completed", "completed"]
        assert manager._shutdown_event.is_set()
        for name in ("alpha", "beta"):
            task_dir = workspace_a / TASKS_DIR / name
            assert load_task_info(str(task_dir))["exit_codes"] == [0]
            assert "finished" in (task_dir / "run_logs" / "run1.log").read_text(encoding="utf-8")
    finally:
        release_file.touch()
        runtime.shutdown()


def test_task_endpoint_lazy_loads_external_task_by_name(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    assert client.get("/api/tasks", params={"limit": 10_000}).json()["total"] == 0

    _add_task(workspace, "external")
    response = client.get("/api/tasks/external")

    assert response.status_code == 200
    assert response.json()["name"] == "external"


@pytest.mark.parametrize("status", ["pending", "queued"])
def test_task_endpoint_does_not_return_removed_cached_task(tmp_path, status):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "removed", status=status)
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    assert client.get("/api/tasks/removed").status_code == 200

    (workspace / TASKS_DIR / "removed" / TASK_INFO_FILENAME).unlink()
    assert client.get("/api/tasks/removed", params={"refresh": False}).status_code == 200
    assert client.get("/api/tasks/removed", params={"refresh": True}).status_code == 404
    assert client.get("/api/tasks", params={"force_refresh": True}).json()["total"] == 0
    assert runtime.task_manager.is_processing is False


def test_task_list_force_refresh_discards_missing_metadata(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "removed")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    assert client.get("/api/tasks", params={"summary": True}).json()["total"] == 1

    (workspace / TASKS_DIR / "removed" / TASK_INFO_FILENAME).unlink()
    assert client.get("/api/tasks", params={"refresh": False, "summary": True}).json()["total"] == 1
    assert client.get("/api/tasks", params={"force_refresh": True, "summary": True}).json()["total"] == 0


def test_task_list_isolates_invalid_environment_metadata_and_recovers(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "broken")
    _add_task(workspace, "healthy", status="completed")
    info_path = workspace / TASKS_DIR / "broken" / TASK_INFO_FILENAME
    original = json.loads(info_path.read_text(encoding="utf-8"))
    healthy = None

    with TestClient(create_app(PyrunsRuntime(str(workspace))), raise_server_exceptions=False) as client:
        # Exercise a cold load, repair, a corrupt refresh, and legacy null env.
        for environment in ("BROKEN", {"COUNT": 2}, "BROKEN", None):
            contents = json.dumps({**original, "env": environment}).encode("utf-8")
            info_path.write_bytes(contents)
            response = client.get("/api/tasks", params={"summary": True, "force_refresh": True})
            assert response.status_code == 200, response.text
            assert response.json()["total"] == 2
            tasks = {task["name"]: task for task in response.json()["items"]}
            if healthy is None:
                healthy = tasks["healthy"]
            assert tasks["healthy"] == healthy
            if environment == "BROKEN":
                assert "Invalid task environment" in tasks["broken"]["_load_error"]
                assert isinstance(tasks["broken"]["env"], dict)
            else:
                assert tasks["broken"]["_load_error"] == ""
                assert (tasks["broken"]["env"] or {}) == (environment or {})
            assert info_path.read_bytes() == contents


def test_task_endpoint_refresh_checks_only_selected_pending_payload(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    for name in ("alpha", "beta", "gamma"):
        _add_task(workspace, name)
    runtime = _build_runtime(workspace)
    runtime.ensure_tasks_loaded()
    client = TestClient(create_app(runtime))

    manager = runtime.task_manager
    with patch.object(manager, "_payload_signature", wraps=manager._payload_signature) as signature:
        response = client.get("/api/tasks/alpha")

    assert response.status_code == 200
    assert response.json()["name"] == "alpha"
    assert [Path(call.args[0]).name for call in signature.call_args_list] == ["alpha"]


def test_task_endpoint_refresh_skips_unrelated_active_metadata(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    _add_task(workspace, "beta", status="queued")
    _add_task(workspace, "gamma", status="running")
    runtime = _build_runtime(workspace)
    runtime.ensure_tasks_loaded()
    client = TestClient(create_app(runtime))

    original_stat = os.stat
    metadata_stats = []

    def track_stat(path, *args, **kwargs):
        if Path(path).name == TASK_INFO_FILENAME:
            metadata_stats.append(Path(path).parent.name)
        return original_stat(path, *args, **kwargs)

    with patch("pyruns.core.task_manager.os.stat", side_effect=track_stat):
        response = client.get("/api/tasks/alpha")

    assert response.status_code == 200
    assert metadata_stats and set(metadata_stats) == {"alpha"}


def test_logs_endpoint_prefers_active_run_log_even_before_file_exists(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running", log_text="old run\n")
    task_dir = workspace / TASKS_DIR / "alpha"

    def set_second_run(info):
        info["run_index"] = 2
        info["start_times"] = ["2026-03-17_12-00-00", "2026-03-17_12-10-00"]
        info["finish_times"] = ["2026-03-17_12-05-00", ""]
        info["pids"] = [111, __import__("os").getpid()]

    update_task_info(str(task_dir), set_second_run)
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/tasks/alpha/logs")

    assert response.status_code == 200
    payload = response.json()
    assert payload["selected_log"] == "run2.log"
    assert payload["content"] == ""
    assert "run2.log" in payload["available_logs"]
    assert "run1.log" in payload["available_logs"]


@pytest.mark.parametrize(("total_lines", "tail_lines"), [(5, 2), (1_250, 1_000)])
def test_logs_endpoint_can_tail_history_by_lines(tmp_path, total_lines, tail_lines):
    workspace = _make_workspace(
        tmp_path,
        "main",
    )
    _add_task(
        workspace,
        "alpha",
        status="running",
        log_text="".join(f"line {index} {'x' * 512}\n" for index in range(1, total_lines + 1)),
    )
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/tasks/alpha/logs", params={"tail_lines": tail_lines})

    assert response.status_code == 200
    payload = response.json()
    assert payload["content"].splitlines() == [
        f"line {index} {'x' * 512}" for index in range(total_lines - tail_lines + 1, total_lines + 1)
    ]
    assert payload["tail_truncated"] is True
    assert payload["tail_byte_limited"] is False


def test_incremental_log_reader_revalidates_directory_and_reads_live_file(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="completed", log_text="one\n")
    path = workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log"
    path.write_bytes(b"one\n")
    endpoint = "/api/tasks/alpha/logs"
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    client = TestClient(create_app(runtime))

    def read(**params):
        response = client.get(endpoint, params={"log_file_name": "run1.log", "tail_lines": 1, **params})
        assert response.status_code == 200
        return response.json()

    first = read(offset=0, known_log_options="")
    revision = first["log_options_revision"]
    assert first["available_logs"] == ["run1.log"]
    cursor = {"offset": first["offset"], "log_identity": first["log_identity"], "known_log_options": revision}
    with monkeypatch.context() as patcher:
        patcher.setattr("pyruns.web.runtime.get_log_options", lambda _: pytest.fail("enumerated unchanged logs"))
        with path.open("ab") as handle:
            handle.write(b"two\n")
        appended = read(**cursor)
        assert appended["log_options_revision"] == revision and appended["available_logs"] == []
        assert appended["content"] == "two\n" and not appended["reset"]

    (path.parent / "run2.log").touch()
    changed = read(**cursor)
    assert changed["log_options_revision"] != revision
    assert changed["available_logs"] == ["run1.log", "run2.log"]
    # A manual history read always enumerates even with a current validator.
    assert read(known_log_options=changed["log_options_revision"])["available_logs"] == changed["available_logs"]
    # A stale directory attribute must never authorize reading a different file or skip a reset.
    with monkeypatch.context() as patcher:
        patcher.setattr("pyruns.web.runtime.log_directory_revision", lambda _: revision.rsplit(":", 1)[0])
        replacement = path.with_suffix(".new")
        replacement.write_bytes(b"rotated\n")
        replacement.replace(path)
        rotated = read(**cursor)
        assert rotated["reset"] and rotated["content"] == "rotated\n"
        assert rotated["log_identity"] != first["log_identity"]
    (path.parent / "run2.log").unlink()
    assert read(offset=0, known_log_options=changed["log_options_revision"])["available_logs"] == ["run1.log"]
    with monkeypatch.context() as patcher:
        patcher.setattr("pyruns.web.runtime.log_directory_revision", lambda _: "")
        uncertain = read(**cursor)
        assert "log_options_revision" not in uncertain and uncertain["available_logs"] == ["run1.log"]


def test_monitor_revalidates_the_open_file_and_requested_line_window(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="completed", log_text="one\ntwo\n")
    path = workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log"
    path.write_bytes(b"one\ntwo\n")
    client = TestClient(create_app(_build_runtime(workspace)))

    def read(revision="", lines=1):
        response = client.get("/api/tasks/alpha/logs", params={
            "log_file_name": "run1.log", "tail_lines": lines, "known_preview": revision,
        })
        assert response.status_code == 200
        return response.json()

    first = read()
    revision = first["preview_revision"]
    assert first["content"] == "two\n" and first["tail_truncated"]
    with monkeypatch.context() as patcher:
        patcher.setattr("pyruns.utils.log_io.decode_log_bytes", lambda _: pytest.fail("unchanged tail was decoded"))
        (path.parent / "error.log").write_bytes(b"details")
        warm = read(revision)
        assert warm["preview_unchanged"] and warm["content"] == ""
        assert warm["offset"] == first["offset"] and "error.log" in warm["available_logs"]
    assert read(revision, lines=2)["content"] == "one\ntwo\n"
    for contents in (b"one\ntwo\nnew\n", b"same\n", b"edit\n"):
        old_stat = path.stat()
        path.write_bytes(contents)
        os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 2_000_000_000))
        changed = read(revision)
        assert not changed["preview_unchanged"] and changed["content"] == contents.decode().splitlines()[-1] + "\n"
        revision = changed["preview_revision"]
    rotated = path.with_suffix(".new")
    rotated.write_bytes(b"next\n")
    os.utime(rotated, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
    os.replace(rotated, path)
    assert read(revision)["content"] == "next\n"


def test_large_monitor_preview_compresses_without_changing_raw_log_or_cursor(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="completed", log_text="ready")
    content = ("\r100% ██████" * 10_000) + "\n"
    raw = content.encode()
    path = workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log"
    path.write_bytes(raw)
    client = TestClient(create_app(_build_runtime(workspace)))
    params = {"known_preview": "", "tail_lines": 1000}
    endpoint = "/api/tasks/alpha/logs"
    zipped = client.get(endpoint, params=params, headers={"Accept-Encoding": "gzip"})
    plain = client.get(endpoint, params=params, headers={"Accept-Encoding": "gzip;q=0, identity"})
    assert zipped.headers["content-encoding"] == "gzip" and "content-encoding" not in plain.headers
    assert int(zipped.headers["content-length"]) < len(raw) // 10
    assert zipped.json() == plain.json()
    assert zipped.json()["content"] == content and zipped.json()["offset"] == len(raw)
    first = client.get(endpoint, params={**params, "tail_bytes": 65536}, headers={"Accept-Encoding": "gzip"})
    assert first.headers["content-encoding"] == "gzip" and first.json()["tail_byte_limited"]
    assert first.json()["offset"] == len(raw) and content.endswith(first.json()["content"].lstrip("\ufffd"))


def test_logs_endpoint_caps_large_initial_tail_by_server_byte_budget(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    log_text = "first\n" + ("x" * 5_000_001) + "\nlast\n"
    _add_task(workspace, "alpha", status="running", log_text=log_text)
    (workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log").write_bytes(log_text.encode("utf-8"))
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/tasks/alpha/logs", params={"tail_lines": 100})

    assert response.status_code == 200
    payload = response.json()
    content = payload["content"].replace("\r", "")
    assert payload["tail_truncated"] is True
    assert payload["tail_byte_limited"] is True
    assert payload["tail_limit_bytes"] == 4 * 1024 * 1024
    assert len(payload["content"].encode("utf-8")) <= payload["tail_limit_bytes"]
    assert content.endswith("\nlast\n")
    assert not content.startswith("first\n")
    assert payload["offset"] == len(log_text)

    oversized = client.get(
        "/api/tasks/alpha/logs",
        params={"tail_lines": 100, "tail_bytes": 50_000_000},
    )
    assert oversized.status_code == 422
    assert any(
        item["loc"][-1] == "tail_bytes" and item["type"] == "less_than_equal"
        for item in oversized.json()["detail"]
    )


def test_logs_endpoint_only_caps_tail_lines_when_tail_bytes_is_explicit(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    log_text = ("A" * 40 + "\n") + ("B" * 40 + "\n")
    _add_task(workspace, "alpha", status="running", log_text=log_text)
    (workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log").write_bytes(log_text.encode("utf-8"))
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/tasks/alpha/logs", params={"tail_lines": 100, "tail_bytes": 16})

    assert response.status_code == 200
    payload = response.json()
    assert payload["content"].replace("\r", "") == "B" * 15 + "\n"
    assert payload["offset"] == len(log_text)
    assert payload["tail_truncated"] is True
    assert payload["tail_limit_bytes"] == 16


def test_logs_endpoint_tails_terminal_rows_without_counting_progress_carriage_returns(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    log_text = "prepare\nprogress 1%\rprogress 50%\rprogress 100%\nfinish\n"
    _add_task(workspace, "alpha", status="running", log_text=log_text)
    (workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log").write_bytes(log_text.encode("utf-8"))
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/tasks/alpha/logs", params={"tail_lines": 3})

    assert response.status_code == 200
    payload = response.json()
    assert payload["content"].replace("\r\n", "\n") == log_text
    assert payload["offset"] == len(log_text)


def test_logs_endpoint_caps_incremental_reads_by_chunk_size(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running", log_text="line 1\nline 2\n")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/tasks/alpha/logs", params={"offset": 0, "chunk_size": 8})

    assert response.status_code == 200
    payload = response.json()
    assert payload["content"].replace("\r", "") == "line 1\n"
    assert payload["offset"] == len(payload["content"].encode("utf-8"))


def test_logs_endpoint_preserves_unicode_across_incremental_chunks(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running", log_text="ab测试c")
    client = TestClient(create_app(_build_runtime(workspace)))

    offset = 0
    chunks = []
    while offset < len("ab测试c".encode("utf-8")):
        response = client.get("/api/tasks/alpha/logs", params={"offset": offset, "chunk_size": 3})
        assert response.status_code == 200
        payload = response.json()
        assert payload["offset"] > offset
        chunks.append(payload["content"])
        offset = payload["offset"]
    assert "".join(chunks) == "ab测试c"


def test_logs_endpoint_resets_incremental_reader_after_truncate_and_rotation(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running", log_text="old output that is deliberately long\n")
    log_file = workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log"
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    initial = client.get(
        "/api/tasks/alpha/logs",
        params={"log_file_name": "run1.log", "tail_lines": 20},
    ).json()
    assert initial["log_identity"]

    log_file.write_text("new\n", encoding="utf-8")
    truncated = client.get(
        "/api/tasks/alpha/logs",
        params={
            "log_file_name": "run1.log",
            "offset": initial["offset"],
            "log_identity": initial["log_identity"],
            "chunk_size": 64 * 1024,
        },
    ).json()
    assert truncated["reset"] is True
    assert truncated["content"].replace("\r", "") == "new\n"
    assert truncated["offset"] == log_file.stat().st_size

    rotated_path = log_file.with_suffix(".previous")
    log_file.replace(rotated_path)
    replacement_text = "replacement file is longer than the previous offset\n"
    log_file.write_text(replacement_text, encoding="utf-8")
    rotated = client.get(
        "/api/tasks/alpha/logs",
        params={
            "log_file_name": "run1.log",
            "offset": truncated["offset"],
            "log_identity": truncated["log_identity"],
            "chunk_size": 64 * 1024,
        },
    ).json()
    assert rotated["reset"] is True
    assert rotated["log_identity"] != truncated["log_identity"]
    assert rotated["content"].replace("\r", "") == replacement_text
    assert rotated["offset"] == log_file.stat().st_size


def test_template_content_and_generator_create_endpoints(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    template_response = client.get("/api/templates/content", params={"value": "config_default.yaml"})

    assert template_response.status_code == 200
    assert "lr: 0.01" in template_response.json()["content"]

    create_response = client.post(
        "/api/generator/create",
        json={
            "name_prefix": "demo",
            "mode": "form",
            "yaml_text": "lr: 0.1 | 0.2\nmodel: tiny\n",
            "template_value": "config_default.yaml",
            "append_timestamp": False,
        },
    )

    assert create_response.status_code == 200
    payload = create_response.json()
    assert payload["count"] == 2
    assert {item["name"] for item in payload["items"]} == {"demo_1-of-2", "demo_2-of-2"}
    assert payload["recent_tasks"]
    assert payload["recent_tasks"][0]["config"] == {}
    assert payload["recent_tasks"][0]["records"] == []


def test_template_content_and_preview_do_not_scan_the_catalog(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    monkeypatch.setattr(runtime, "list_templates", lambda: pytest.fail("unexpected template catalog scan"))
    client = TestClient(create_app(runtime))

    response = client.get("/api/workspace", headers={"X-Pyruns-Include-Templates": "false"})
    default = response.json()["default_template"]
    assert default["value"].endswith("/config_default.yaml")
    assert client.get("/api/templates/content", params={"value": default["value"]}).json()["label"] == default["label"]
    preview = client.post("/api/generator/preview", json={"mode": "form", "yaml_text": "lr: 0.1 | 0.2\nmodel: tiny"})
    assert preview.status_code == 200, preview.text
    assert preview.json()["count"] == 2
    switched = client.post("/api/workspace/run-root", json={"path": str(workspace)}, headers={"X-Pyruns-Include-Templates": "false"})
    assert switched.status_code == 200
    assert switched.json()["templates"] == []


def test_slow_template_catalog_releases_workspace_and_rejects_stale_results(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from pyruns.web.runtime import WorkspaceChangedError

    first = _make_workspace(tmp_path, "first")
    second = _make_workspace(tmp_path, "second")
    runtime = _build_runtime(first)
    entered, joined, release = threading.Event(), threading.Event(), threading.Event()
    original_read = runtime._read_template_options
    calls = []

    def read(root, tasks):
        calls.append(root)
        if Path(root) == first:
            entered.set()
            assert release.wait(5)
        return original_read(root, tasks)

    monkeypatch.setattr(runtime, "_read_template_options", read)
    with ThreadPoolExecutor(3) as pool:
        try:
            old_read = pool.submit(runtime.list_templates)
            assert entered.wait(2)
            future = runtime._template_scan[1]
            original_result = future.result

            def joined_result(timeout=None):
                joined.set()
                return original_result(timeout=timeout)

            monkeypatch.setattr(future, "result", joined_result)
            same_read = pool.submit(runtime.list_templates)
            assert joined.wait(2)
            assert pool.submit(runtime.get_workspace_info, include_templates=False).result(timeout=2)["templates"] == []
            pool.submit(runtime.change_run_root, str(second), include_templates=False).result(timeout=2)
            new_options = pool.submit(runtime.list_templates).result(timeout=2)
            assert Path(new_options[0]["value"]).parent == second
        finally:
            release.set()
        for pending in (old_read, same_read):
            with pytest.raises(WorkspaceChangedError):
                pending.result(timeout=2)
    assert [Path(path) for path in calls] == [first, second]


def test_template_content_rejects_paths_outside_workspace_boundary(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    outside = tmp_path / "secret.yaml"
    outside.write_text("token: do-not-read\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    with pytest.raises(ValueError, match="outside the allowed workspace"):
        runtime.get_template_content(str(outside))
    with pytest.raises(ValueError, match="outside the allowed workspace"):
        runtime.get_template_content("../../secret.yaml")
    response = client.get("/api/templates/content", params={"value": str(outside)})
    assert response.status_code == 400
    assert "outside the allowed workspace" in response.json()["detail"]
    preview = client.post(
        "/api/generator/preview",
        json={"mode": "form", "yaml_text": "lr: 1", "template_value": str(outside)},
    )
    assert preview.status_code == 400


def test_template_content_rejects_symlink_escape(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    outside = tmp_path / "secret.yaml"
    outside.write_text("token: do-not-read\n", encoding="utf-8")
    link = workspace / "linked.yaml"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")

    runtime = _build_runtime(workspace)
    with pytest.raises(ValueError, match="outside the allowed workspace"):
        runtime.get_template_content("linked.yaml")


def test_shell_template_boundary_does_not_trust_project_root_metadata(tmp_path):
    workspace = _make_workspace(tmp_path, SHELL_WORKSPACE_NAME)
    outside_root = tmp_path.parent
    outside = outside_root / f"pyruns-outside-template-{tmp_path.name}.sh"
    outside.write_text("echo secret\n", encoding="utf-8")
    (workspace / SCRIPT_INFO_FILENAME).write_text(
        json.dumps({"workspace_kind": WORKSPACE_KIND_SHELL, "project_root": str(outside_root)}),
        encoding="utf-8",
    )
    runtime = _build_runtime(workspace)

    try:
        with pytest.raises(ValueError, match="outside the allowed workspace"):
            runtime.get_template_content(str(outside))
    finally:
        outside.unlink(missing_ok=True)


def test_template_and_generator_inputs_have_hard_size_limits(tmp_path, monkeypatch):
    from pyruns.web import runtime as runtime_mod

    workspace = _make_workspace(tmp_path, "main")
    oversized = workspace / "oversized.yaml"
    oversized.write_text("value: 123456789\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    monkeypatch.setattr(runtime_mod, "MAX_TASK_PAYLOAD_BYTES", 8)

    with pytest.raises(ValueError, match="too large"):
        runtime.get_template_content("oversized.yaml")
    with pytest.raises(ValueError, match="too large"):
        runtime.preview_tasks_from_template(mode="yaml", yaml_text="value: 123456789")


def test_generator_config_path_consumers_validate_and_search_literal_keys(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    (workspace / CONFIG_DEFAULT_FILENAME).write_text("a.b: 1\na:\n  b: text\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    try:
        with TestClient(create_app(runtime)) as client:
            rejected = client.post("/api/generator/preview", json={
                "mode": "form", "yaml_text": "a.b: wrong-type\na:\n  b: text\n",
                "template_value": CONFIG_DEFAULT_FILENAME,
            })
            assert rejected.status_code == 400
            assert "a.b" in rejected.json()["detail"]
            created = client.post("/api/generator/create", json={
                "name_prefix": "literal-key", "mode": "form",
                "yaml_text": "a.b: 111042\na:\n  b: text\n",
                "template_value": CONFIG_DEFAULT_FILENAME, "append_timestamp": False,
            })
            assert created.status_code == 200
            assert created.json()["items"][0]["config"]["a.b"] == 111042
            for field in ("all", "config"):
                response = client.get("/api/tasks", params={
                    "query": "111042", "search_field": field, "summary": True, "refresh": False,
                })
                assert response.status_code == 200
                assert response.json()["total"] == 1
                task = response.json()["items"][0]
                assert task["name"] == "literal-key"
                assert task["search_match_count"] == 1
                assert task["search_matches"][0]["location"] == "a.b"
    finally:
        runtime.shutdown()


def test_generator_batch_structure_survives_preview_create_and_disk(tmp_path):
    import yaml

    from pyruns.utils.config_utils import load_yaml_strict

    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    yaml_text = "a.b: 1 | 2\na:\n  b: (x | y)\nempty: {}\n"
    expected = [
        {"a.b": a, "a": {"b": b}, "empty": {}}
        for a in (1, 2) for b in ("x", "y")
    ]
    try:
        with TestClient(create_app(runtime)) as client:
            preview = client.post(
                "/api/generator/preview", json={"mode": "form", "yaml_text": yaml_text},
            )
            assert preview.status_code == 200
            assert preview.json()["count"] == 4
            assert [
                {k: v for k, v in item["config"].items() if k != "_meta_desc"}
                for item in preview.json()["items"]
            ] == expected
            assert [
                {k: v for k, v in yaml.safe_load(item["config_text"]).items() if k != "_meta_desc"}
                for item in preview.json()["items"]
            ] == expected
            created = client.post(
                "/api/generator/create",
                json={"name_prefix": "keys", "mode": "form", "yaml_text": yaml_text, "append_timestamp": False},
            )
            assert created.status_code == 200
            assert created.json()["count"] == 4
            assert [item["config"] for item in created.json()["items"]] == expected
            assert [
                load_yaml_strict(str(workspace / TASKS_DIR / item["name"] / CONFIG_FILENAME))
                for item in created.json()["items"]
            ] == expected
    finally:
        runtime.shutdown()


def test_generator_preview_endpoint_returns_expansion_summary(tmp_path, monkeypatch):
    from omegaconf import OmegaConf

    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    original_create = OmegaConf.create
    full_config_builds = []

    def count_full_config_builds(*args, **kwargs):
        value = args[0] if args else kwargs.get("obj")
        if isinstance(value, dict) and "lr" in value and "model" in value:
            full_config_builds.append(None)
        return original_create(*args, **kwargs)

    monkeypatch.setattr(OmegaConf, "create", count_full_config_builds)

    response = client.post(
        "/api/generator/preview",
        json={
            "mode": "form",
            "yaml_text": "lr: 0:128\nmodel: tiny\n",
            "template_value": "config_default.yaml",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 128
    assert [item["config"]["lr"] for item in payload["items"]] == list(range(6))
    assert payload["items"][0]["preview"]
    # One input, one template and six samples; cost must not follow all 128 tasks.
    assert len(full_config_builds) <= 8
    full_config_builds.clear()
    invalid = client.post(
        "/api/generator/preview",
        json={"mode": "form", "yaml_text": (
            "lr: >-\n  " + " | ".join(map(str, range(128)))
            + " | ${oc.select:missing,'a|b'}\nmodel: tiny\n"
        )},
    )
    assert invalid.status_code == 400
    assert "lr" in invalid.json()["detail"]
    assert len(full_config_builds) <= 2  # Input and the first failing combination.


def test_yaml_mode_rejects_batch_syntax_without_expanding(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)

    def fail_if_expanded(_config):
        raise AssertionError("YAML mode should reject batch syntax without expansion")

    monkeypatch.setattr("pyruns.web.runtime.generate_batch_configs", fail_if_expanded)

    with pytest.raises(ValueError, match="YAML mode does not support batch syntax"):
        runtime.preview_tasks_from_template(
            mode="yaml",
            yaml_text="epochs: 0:1000000:1\nmodel: tiny\n",
            template_value="config_default.yaml",
        )


@pytest.mark.parametrize("mode,count", [("yaml", 1), ("shell", 1), ("form", 2)])
@pytest.mark.parametrize("default,override", [("shared", "local"), ("local", "shared")])
def test_generator_storage_override_applies_only_to_this_creation(tmp_path, mode, count, default, override):
    from pyruns.utils.task_storage import new_task_root

    runtime = _build_runtime(_make_workspace(tmp_path, "main"), owns_task_lifecycle=False)
    with TestClient(create_app(runtime)) as client:
        if mode == "shell":
            assert client.post("/api/workspace/shell").is_success
        assert client.patch("/api/runtime", json={"task_storage": default}).is_success
        payload = {"mode": mode, "name_prefix": "trial", "append_timestamp": False,
                   "yaml_text": "x: 1 | 2" if mode == "form" else "x: 1", "shell_text": "echo hello"}
        assert client.post("/api/generator/create", json={**payload, "task_storage": "../elsewhere"}).status_code == 422
        for chosen, extra in [(override, {"task_storage": override}), (default, {})]:
            result = client.post("/api/generator/create", json={**payload, **extra})
            assert result.is_success, result.text
            items = result.json()["items"]
            assert len(items) == count
            for item in items:
                path = Path(item["dir"])
                assert path.parent == Path(new_task_root(runtime.tasks_dir, chosen))
                assert (path / item["config_file"]).is_file()
                assert runtime.get_task(item["name"])["task_source"] == chosen
        assert client.get("/api/runtime").json()["task_storage"] == default


def test_generator_range_syntax_survives_yaml_parsing(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.post(
        "/api/generator/create",
        json={
            "name_prefix": "range-demo",
            "mode": "form",
            "yaml_text": "epochs: 30:40:1\nmodel: tiny\n",
            "template_value": "config_default.yaml",
            "append_timestamp": False,
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 10
    assert payload["items"][0]["name"] == "range-demo_1-of-10"
    assert payload["items"][-1]["name"] == "range-demo_10-of-10"


def test_shell_workspace_endpoint_and_generator_shell_mode(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    shell_file = tmp_path / "run_smoke.sh"
    shell_file.write_text("echo smoke\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    shell_response = client.post("/api/workspace/shell")

    assert shell_response.status_code == 200
    shell_payload = shell_response.json()
    assert shell_payload["workspace_kind"] == WORKSPACE_KIND_SHELL
    assert shell_payload["script_name"] == "_shell_"
    assert shell_payload["templates"] == []

    template_response = client.get("/api/templates/content", params={"value": str(shell_file)})
    assert template_response.status_code == 200
    template_payload = template_response.json()
    assert template_payload["mode_hint"] == "shell"
    assert template_payload["content"] == "echo smoke\n"

    with patch(
        "pyruns.core.task_generator.get_shell_config_filename_for_workspace",
        return_value=SHELL_CONFIG_FILENAME,
    ):
        create_response = client.post(
            "/api/generator/create",
            json={
                "name_prefix": "shell-demo",
                "mode": "shell",
                "shell_text": "echo hello from shell\n",
                "append_timestamp": False,
            },
        )

    assert create_response.status_code == 200
    payload = create_response.json()
    assert payload["count"] == 1
    assert payload["task_kind"] == TASK_KIND_SHELL
    task = payload["items"][0]
    assert task["task_kind"] == TASK_KIND_SHELL
    task_dir = Path(task["dir"])
    assert (task_dir / SHELL_CONFIG_FILENAME).read_text(encoding="utf-8") == "echo hello from shell\n"


def test_generator_creation_ignores_unavailable_legacy_name_lock(tmp_path, monkeypatch):
    import errno

    from pyruns.utils import file_io

    runtime = _build_runtime(_make_workspace(tmp_path, "main"))
    runtime.open_shell_workspace()
    tasks_root = Path(runtime.tasks_dir)
    guard = tasks_root / ".pyruns-create.lock.guard"
    reservation = tasks_root / ".pyruns-create-shell-demo.lock"
    guard.touch()
    reservation.write_text("old reservation\n", encoding="utf-8")
    open_regular_file = file_io.os.open

    def leased_guard_opener(path, flags, *args, **kwargs):
        if Path(path) == guard or (Path(path).parent.name.startswith(".pyruns-task-") and path.endswith(".guard")):
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable", path)
        return open_regular_file(path, flags, *args, **kwargs)

    monkeypatch.setattr(file_io.os, "open", leased_guard_opener)
    with TestClient(create_app(runtime)) as client:
        response = client.post("/api/generator/create", json={
            "name_prefix": "shell-demo", "mode": "shell", "shell_text": "echo hello\n",
            "append_timestamp": False,
        })
    assert response.status_code == 200, response.text
    task = response.json()["items"][0]
    assert task["name"] == "shell-demo"
    task_dir = Path(task["dir"])
    assert (task_dir / task["config_file"]).read_text(encoding="utf-8") == "echo hello\n"
    assert (task_dir / "task_info.json").is_file()
    assert not list(task_dir.glob("*.guard"))
    assert guard.is_file()
    assert reservation.read_text(encoding="utf-8") == "old reservation\n"


def test_generator_create_reports_busy_filesystem_and_can_retry(tmp_path, monkeypatch):
    import errno

    from pyruns.core import task_generator

    runtime = _build_runtime(_make_workspace(tmp_path, "main"))
    runtime.open_shell_workspace()
    payload = {"name_prefix": "busy", "mode": "shell", "shell_text": "echo ok\n", "append_timestamp": False}

    def busy(*_args, **_kwargs):
        raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

    with TestClient(create_app(runtime)) as client:
        with monkeypatch.context() as patch:
            patch.setattr(task_generator, "publish_task_directory", busy)
            failed = client.post("/api/generator/create", json=payload)
        assert failed.status_code == 503
        assert "workspace filesystem is busy" in failed.json()["detail"]
        assert not list(Path(runtime.tasks_dir).iterdir())

        created = client.post("/api/generator/create", json=payload)
        assert created.status_code == 200
        assert created.json()["items"][0]["name"] == "busy"


def test_shell_workspace_templates_include_existing_shell_task_payloads_first(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    shell_file = tmp_path / "run_smoke.sh"
    shell_file.write_text("echo smoke\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    runtime.open_shell_workspace()
    task = runtime.task_generator.create_shell_task("shell_seed", "echo from task\n")
    client = TestClient(create_app(runtime))

    response = client.get("/api/templates")

    assert response.status_code == 200
    items = response.json()["items"]
    assert items[0]["label"] == task["name"]
    assert items[0]["value"] == f"tasks/{task['name']}/{task['config_file']}"
    assert {"value": str(shell_file).replace("\\", "/"), "label": "run_smoke.sh"} not in items

    content_response = client.get("/api/templates/content", params={"value": items[0]["value"]})
    assert content_response.status_code == 200
    payload = content_response.json()
    assert payload["mode_hint"] == "shell"
    assert payload["content"] == "echo from task\n"


def test_pick_generator_shell_file_returns_selected_script_content(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    shell_file = tmp_path / "scripts" / "launch.sh"
    shell_file.parent.mkdir()
    shell_file.write_text("bash train.sh\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    runtime.open_shell_workspace()
    client = TestClient(create_app(runtime))

    with (
        patch("pyruns.web.runtime.native_picker_available", return_value=True),
        patch("pyruns.web.runtime.choose_shell_file", return_value=str(shell_file)),
    ):
        response = client.post("/api/generator/pick-shell-file")

    assert response.status_code == 200
    payload = response.json()
    assert payload["value"] == str(shell_file).replace("\\", "/")
    assert payload["label"] == "scripts/launch.sh"
    assert payload["mode_hint"] == "shell"
    assert payload["content"] == "bash train.sh\n"


def test_pick_shell_root_endpoint_opens_directory_shell_workspace(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    target_dir = tmp_path / "shell_project"
    target_dir.mkdir(parents=True, exist_ok=True)

    with (
        patch("pyruns.web.runtime.native_picker_available", return_value=True),
        patch("pyruns.web.runtime.choose_directory", return_value=str(target_dir)),
    ):
        response = client.post("/api/launcher/pick-shell-root")

    assert response.status_code == 200
    payload = response.json()
    assert payload["workspace_kind"] == WORKSPACE_KIND_SHELL
    assert payload["run_root"].endswith("_pyruns_/_shell_")
    assert Path(payload["run_root"]).parent == target_dir / "_pyruns_"
    assert payload["project_root"] == str(target_dir).replace("\\", "/")
    assert payload["working_root"] == str(target_dir).replace("\\", "/")


def test_pick_shell_root_endpoint_rejects_unavailable_native_picker(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    with (
        patch("pyruns.web.runtime.native_picker_available", return_value=False),
        patch("pyruns.web.runtime.choose_directory") as choose_directory_mock,
    ):
        response = client.post("/api/launcher/pick-shell-root")

    assert response.status_code == 400
    assert "Enter the path manually" in response.json()["detail"]
    choose_directory_mock.assert_not_called()


def test_open_shell_root_endpoint_accepts_manual_directory_path(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    target_dir = tmp_path / "manual_shell_project"
    target_dir.mkdir(parents=True, exist_ok=True)

    response = client.post("/api/launcher/open-shell-root", json={"path": str(target_dir)})

    assert response.status_code == 200
    payload = response.json()
    assert payload["workspace_kind"] == WORKSPACE_KIND_SHELL
    assert payload["run_root"].endswith("_pyruns_/_shell_")
    assert Path(payload["run_root"]).parent == target_dir / "_pyruns_"
    assert payload["project_root"] == str(target_dir).replace("\\", "/")
    assert payload["working_root"] == str(target_dir).replace("\\", "/")


def test_open_shell_root_endpoint_rejects_missing_manual_directory(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.post("/api/launcher/open-shell-root", json={"path": str(tmp_path / "missing")})

    assert response.status_code == 400
    assert "Shell folder" in response.json()["detail"]


def test_launcher_validate_path_endpoint_checks_manual_paths(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    script_path = tmp_path / "train.py"
    script_path.write_text("print('train')\n", encoding="utf-8")
    shell_dir = tmp_path / "shell_project"
    shell_dir.mkdir()

    script_response = client.get(
        "/api/launcher/validate-path",
        params={"kind": "python", "path": str(script_path)},
    )
    shell_response = client.get(
        "/api/launcher/validate-path",
        params={"kind": "shell", "path": str(shell_dir)},
    )
    missing_response = client.get(
        "/api/launcher/validate-path",
        params={"kind": "shell", "path": str(tmp_path / "missing")},
    )

    assert script_response.status_code == 200
    assert script_response.json()["ok"] is True
    assert script_response.json()["normalized_path"] == str(script_path).replace("\\", "/")
    assert shell_response.status_code == 200
    assert shell_response.json()["ok"] is True
    assert shell_response.json()["normalized_path"] == str(shell_dir).replace("\\", "/")
    assert missing_response.status_code == 200
    assert missing_response.json()["ok"] is False
    assert "does not exist" in missing_response.json()["message"]


def test_launcher_validate_config_path_resolves_relative_to_script_dir(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    script_path = tmp_path / "train.py"
    script_path.write_text("import pyruns\ncfg = pyruns.load()\n", encoding="utf-8")
    config_path = tmp_path / "configs" / "base.yaml"
    config_path.parent.mkdir()
    config_path.write_text("lr: 0.001\n", encoding="utf-8")

    response = client.get(
        "/api/launcher/validate-path",
        params={"kind": "config", "path": "configs/base.yaml", "script": str(script_path)},
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert response.json()["normalized_path"] == str(config_path).replace("\\", "/")


def test_tasks_endpoint_supports_offset_pagination(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    _add_task(workspace, "beta")
    _add_task(workspace, "gamma")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/tasks", params={"offset": 1, "limit": 1})

    assert response.status_code == 200
    payload = response.json()
    assert payload["limit"] == 1
    assert payload["offset"] == 1
    assert len(payload["items"]) == 1
    assert payload["total"] == 3


@pytest.mark.parametrize("include_tracks", [True, False])
def test_batch_run_and_delete_endpoints(tmp_path, include_tracks):
    from pyruns.utils import track_store
    from pyruns.utils.info_io import update_task_metadata

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    _add_task(workspace, "beta")
    values = list(range(track_store.INLINE_TRACK_POINTS))
    for name in ("alpha", "beta"):
        update_task_info(str(workspace / TASKS_DIR / name), lambda info: info.update(tracks=[{"loss": values}]))
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    calls = []

    def fake_start_batch(task_names, max_workers=None):
        read.assert_not_called()
        calls.append((list(task_names), max_workers))
        for task_name in task_names:
            task_dir = workspace / TASKS_DIR / task_name

            def apply(info):
                info["status"] = "queued"

            update_task_metadata(str(task_dir), apply)
        return list(task_names)

    with patch.object(track_store, "read_tracks", wraps=track_store.read_tracks) as read:
        with patch.object(runtime.task_manager, "start_batch_tasks", side_effect=fake_start_batch):
            run_response = client.post(
                "/api/tasks/batch/run",
                params={} if include_tracks else {"include_tracks": False},
                json={
                    "task_names": ["alpha", "beta"],
                    "max_workers": 5,
                },
            )
        assert read.call_count == (2 if include_tracks else 0)

    delete_response = client.post("/api/tasks/batch/delete", json={"task_names": ["alpha"]})

    assert run_response.status_code == 200
    assert calls == [(["alpha", "beta"], 5)]
    assert run_response.json()["count"] == 2
    assert {item["status"] for item in run_response.json()["items"]} == {"queued"}
    for item in run_response.json()["items"]:
        assert item["tracks"] == ([{"loss": values}] if include_tracks else [])
    assert delete_response.status_code == 200
    assert delete_response.json()["deleted"] == ["alpha"]


def test_batch_run_reports_only_claimed_tasks(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    _add_task(workspace, "beta", status="running")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    with patch.object(runtime.task_manager, "start_batch_tasks", return_value=["alpha"]):
        response = client.post(
            "/api/tasks/batch/run",
            json={"task_names": ["alpha", "beta"]},
        )

    assert response.status_code == 200
    assert response.json()["count"] == 1
    assert [item["name"] for item in response.json()["items"]] == ["alpha"]
    assert response.json()["skipped"] == ["beta"]


def test_batch_run_rejects_when_no_task_is_claimed(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    with patch.object(runtime.task_manager, "start_batch_tasks", return_value=[]):
        response = client.post(
            "/api/tasks/batch/run",
            json={"task_names": ["alpha"]},
        )

    assert response.status_code == 400
    assert "could be started" in response.json()["detail"]

@pytest.mark.parametrize(("base", "draft"), [("", "手写备注"), ("原来的内容", ""), ("original", "edited")])
def test_notes_save_keeps_records_appended_while_editing(tmp_path, monkeypatch, base, draft):
    import pyruns

    workspace = _make_workspace(tmp_path, "notes")
    _add_task(workspace, "alpha")
    task_dir = workspace / TASKS_DIR / "alpha"
    monkeypatch.setenv(pyruns.ENV_KEY_METRIC_TASK_DIR, str(task_dir))
    monkeypatch.setenv(pyruns.ENV_KEY_RUN_INDEX, "1")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    try:
        with TestClient(create_app(runtime)) as client:
            def save(notes, expected):
                return client.patch("/api/tasks/alpha/notes?include_tracks=false",
                                    json={"notes": notes, "expected_notes": expected})

            assert save(base, "").status_code == 200
            pyruns.record("first\nline", score=1)
            pyruns.record("second", score=2)
            tail = "[Run #1]\nfirst\nline\n\n[Run #1]\nsecond"
            with monkeypatch.context() as limited:
                limited.setattr("pyruns.core.task_manager.MAX_TASK_NOTES_CHARS", len(tail))
                assert save("too long to fit with the new entries", base).status_code == 400
                assert client.get("/api/tasks/alpha").json()["notes"] == (base + "\n\n" if base else "") + tail
            merged = (draft + "\n\n" if draft else "") + tail
            response = save(draft, base)
            assert response.status_code == 200, response.text
            assert response.json()["task"]["notes"] == merged
            assert response.json()["task"]["record_notes_start"] == len(draft)
            assert save(draft, base).json()["task"]["notes"] == merged
            # Continued typing during the first save still uses its submitted draft as the base.
            assert save("continued", draft).json()["task"]["notes"] == "continued\n\n" + tail
            saved = "continued\n\n" + tail
            manual = saved + "\n\n[Run #1]\nhandwritten"
            assert save(manual, saved).status_code == 200
            pyruns.record("later")
            assert save("stale draft", saved).status_code == 409
            final = client.get("/api/tasks/alpha").json()
            assert final["notes"] == manual + "\n\n[Run #1]\nlater"
            assert final["record_notes_start"] == len(manual)
            assert final["records"][0]["score"] == 2
    finally:
        runtime.shutdown()


def test_note_draft_identical_to_unseen_script_append_keeps_both(tmp_path, monkeypatch):
    import pyruns

    workspace = _make_workspace(tmp_path, "notes")
    _add_task(workspace, "alpha")
    monkeypatch.setenv(pyruns.ENV_KEY_METRIC_TASK_DIR, str(workspace / TASKS_DIR / "alpha"))
    monkeypatch.setenv(pyruns.ENV_KEY_RUN_INDEX, "1")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    try:
        with TestClient(create_app(runtime)) as client:
            note = "[Run #1]\nfinished"
            payload = {"notes": note, "expected_notes": "", "save_id": "manual", "expected_notes_revision": ""}
            pyruns.record("finished")
            for _ in range(2):
                response = client.patch("/api/tasks/alpha/notes", json=payload)
                assert response.status_code == 200
                assert response.json()["task"]["notes"] == note + "\n\n" + note
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("next_record", ["new observation", "same observation"])
def test_notes_delete_seen_record_during_append_and_retry(tmp_path, monkeypatch, next_record):
    import pyruns

    workspace = _make_workspace(tmp_path, "notes")
    _add_task(workspace, "alpha")
    monkeypatch.setenv(pyruns.ENV_KEY_METRIC_TASK_DIR, str(workspace / TASKS_DIR / "alpha"))
    monkeypatch.setenv(pyruns.ENV_KEY_RUN_INDEX, "1")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    try:
        with TestClient(create_app(runtime)) as client:
            def save(draft, expected, save_id, base_revision):
                response = client.patch("/api/tasks/alpha/notes", json={
                    "notes": draft, "expected_notes": expected, "save_id": save_id,
                    "expected_notes_revision": base_revision,
                })
                assert response.status_code == 200, response.text
                return response.json()["task"]["notes"]

            assert save("manual", "", "initial", "") == "manual"
            pyruns.record("same observation")
            seen = client.get("/api/tasks/alpha").json()["notes"]
            pyruns.record(next_record)
            merged = "manual\n\n[Run #1]\n" + next_record
            assert save("manual", seen, "delete-first", "initial") == merged
            assert save("manual", seen, "delete-first", "initial") == merged
            assert save("manual", merged, "delete-second", "delete-first") == "manual"
            # Another editor deliberately restores the original text before a lost-response retry.
            assert save(seen, "manual", "restore", "delete-second") == seen
            retry = client.patch("/api/tasks/alpha/notes", json={
                "notes": "manual", "expected_notes": seen, "save_id": "delete-first",
                "expected_notes_revision": "initial",
            })
            assert retry.status_code == 409
            latest = client.get("/api/tasks/alpha").json()
            assert (latest["notes"], latest["notes_revision"]) == (seen, "restore")
    finally:
        runtime.shutdown()


def test_pin_notes_env_and_rename_endpoints(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    pin_response = client.post("/api/tasks/alpha/pin", json={"pinned": True})
    notes_response = client.patch(
        "/api/tasks/alpha/notes",
        json={"notes": "needs review", "expected_notes": ""},
    )
    env_response = client.patch(
        "/api/tasks/alpha/env",
        json={"env": {"CUDA_VISIBLE_DEVICES": "0"}, "expected_env": {}},
    )
    gpu_queue_response = client.patch(
        "/api/tasks/alpha/gpu-queue",
        json={"rule": "1-8-70-0-1", "expected_rule": None},
    )
    rename_response = client.post("/api/tasks/alpha/rename", json={"new_name": "alpha-renamed"})

    assert pin_response.status_code == 200
    assert pin_response.json()["task"]["pinned"] is True
    assert notes_response.status_code == 200
    assert notes_response.json()["task"]["notes"] == "needs review"
    assert env_response.status_code == 200
    assert env_response.json()["task"]["env"]["CUDA_VISIBLE_DEVICES"] == "0"
    assert gpu_queue_response.status_code == 200
    assert gpu_queue_response.json()["task"]["gpu_queue"] == "1-8-70-0-1"
    assert rename_response.status_code == 200
    assert rename_response.json()["task"]["name"] == "alpha-renamed"
    assert client.get("/api/tasks/alpha-renamed").status_code == 200


@pytest.mark.parametrize(
    ("endpoint", "field", "first_value", "stale_value"),
    [
        ("notes", "notes", "first", "stale"),
        ("env", "env", {"FIRST": "1"}, {"STALE": "1"}),
    ],
)
def test_task_metadata_endpoint_rejects_stale_write_without_overwriting_disk(
    tmp_path,
    endpoint,
    field,
    first_value,
    stale_value,
):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    expected_field = f"expected_{field}"
    empty_value = {} if field == "env" else ""

    first = client.patch(
        f"/api/tasks/alpha/{endpoint}",
        json={field: first_value, expected_field: empty_value},
    )
    stale = client.patch(
        f"/api/tasks/alpha/{endpoint}",
        json={field: stale_value, expected_field: empty_value},
    )
    blind = client.patch(
        f"/api/tasks/alpha/{endpoint}",
        json={field: stale_value},
    )

    assert first.status_code == 200
    assert stale.status_code == 409
    assert "changed" in stale.json()["detail"]
    assert blind.status_code == 422
    task_dir = workspace / TASKS_DIR / "alpha"
    assert load_task_info(str(task_dir))[field] == first_value


@pytest.mark.parametrize("field, baseline, edited", [
    ("notes", "original note", "updated note"),
    ("env", {"DATA": "original"}, {"DATA": "updated"}),
])
def test_task_metadata_endpoint_rejects_replaced_task_after_manager_refresh(tmp_path, field, baseline, edited):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    client = TestClient(create_app(runtime))
    endpoint = f"/api/tasks/alpha/{field}?include_tracks=false"
    task_dir = workspace / TASKS_DIR / "alpha"
    original_dir = workspace / "original-alpha"
    try:
        original = client.get("/api/tasks/alpha?include_tracks=false").json()
        original_identity = original["task_identity"]
        assert original_identity
        saved = client.patch(endpoint, json={
            field: baseline, f"expected_{field}": {} if field == "env" else "",
            "expected_task_identity": original_identity,
        })
        assert saved.status_code == 200, saved.text
        assert saved.json()["task"]["task_identity"] == original_identity

        # Another writer replaces the directory with an otherwise identical task.
        task_dir.rename(original_dir)
        _add_task(workspace, "alpha")
        update_task_info(str(task_dir), lambda info: info.update({field: baseline}))
        runtime.task_manager.scan_disk()
        refreshed = client.get("/api/tasks/alpha?include_tracks=false").json()
        assert refreshed["task_identity"] != original_identity
        assert refreshed[field] == baseline
        before = (task_dir / TASK_INFO_FILENAME).read_bytes()

        stale = client.patch(endpoint, json={
            field: edited, f"expected_{field}": baseline,
            "expected_task_identity": original_identity,
        })
        assert stale.status_code == 409, stale.text
        assert "identity changed" in stale.json()["detail"].lower()
        assert (task_dir / TASK_INFO_FILENAME).read_bytes() == before
        assert load_task_info(str(original_dir))[field] == baseline

        current = client.patch(endpoint, json={
            field: edited, f"expected_{field}": baseline,
            "expected_task_identity": refreshed["task_identity"],
        })
        assert current.status_code == 200, current.text
        assert current.json()["task"][field] == edited
        assert current.json()["task"]["task_identity"] == refreshed["task_identity"]
    finally:
        runtime.shutdown()


@pytest.mark.parametrize(
    "env",
    [
        {"BAD=KEY": "x"},
        {"GOOD": "bad\x00value"},
    ],
)
def test_task_env_endpoint_rejects_values_that_subprocess_cannot_use(tmp_path, env):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.patch("/api/tasks/alpha/env", json={"env": env, "expected_env": {}})

    assert response.status_code == 400
    assert load_task_info(str(workspace / TASKS_DIR / "alpha")).get("env", {}) == {}


@pytest.mark.parametrize("include_items", [True, False])
def test_reorder_tasks_endpoint_persists_manual_order_and_pin_state(tmp_path, include_items):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    _add_task(workspace, "beta")
    _add_task(workspace, "gamma")
    created_at_by_task = {
        "alpha": "2026-05-29_12-00-00",
        "beta": "2026-05-31_12-00-00",
        "gamma": "2026-05-30_12-00-00",
    }
    for task_name, created_at in created_at_by_task.items():
        task_dir = workspace / TASKS_DIR / task_name

        def apply(info, value=created_at):
            info["created_at"] = value

        update_task_info(str(task_dir), apply)

    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.post(
        "/api/tasks/reorder",
        params={"include_items": "false"} if not include_items else None,
        json={
            "items": [
                {"name": "gamma", "pinned": True},
                {"name": "alpha", "pinned": False},
                {"name": "beta", "pinned": False},
            ]
        },
    )
    listed = client.get(
        "/api/tasks",
        params={"limit": 10_000, "refresh": True, "sort": "manual"},
    ).json()["items"]
    gamma_info = json.loads(
        (workspace / TASKS_DIR / "gamma" / "task_info.json").read_text(encoding="utf-8")
    )

    assert response.status_code == 200
    assert response.json()["count"] == 3
    if include_items:
        assert [item["name"] for item in response.json()["items"]] == ["gamma", "alpha", "beta"]
        assert response.json()["items"][0]["pinned"] is True
    else:
        assert response.json()["items"] == []
    assert [item["name"] for item in listed[:3]] == ["gamma", "alpha", "beta"]
    assert gamma_info["pinned"] is True
    assert gamma_info["task_order"] == 0


def test_tasks_endpoint_keeps_active_and_new_tasks_ahead_of_old_manual_order(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "completed-old", status="completed")
    _add_task(workspace, "pending-old")
    _add_task(workspace, "running-old", status="running")
    _add_task(workspace, "new-pending")

    updates = {
        "completed-old": {
            "created_at": "2026-05-28_02-25-46",
            "task_order": 0,
        },
        "pending-old": {
            "created_at": "2026-05-28_02-25-47",
            "task_order": 1,
        },
        "running-old": {
            "created_at": "2026-05-28_02-25-48",
            "start_times": ["2026-05-28_02-25-48"],
            "task_order": 2,
        },
        "new-pending": {
            "created_at": "2026-05-31_22-50-00",
        },
    }
    for task_name, patch_data in updates.items():
        task_dir = workspace / TASKS_DIR / task_name

        def apply(info, data=patch_data):
            info.update(data)

        update_task_info(str(task_dir), apply)

    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get("/api/tasks", params={"limit": 10_000, "refresh": True})

    assert response.status_code == 200
    names = [item["name"] for item in response.json()["items"]]
    assert names[:4] == ["running-old", "new-pending", "completed-old", "pending-old"]


def test_tasks_endpoint_applies_selected_sort_before_pagination(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    _add_task(workspace, "beta")
    _add_task(workspace, "gamma")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    response = client.get(
        "/api/tasks",
        params={"sort": "name_desc", "offset": 1, "limit": 1},
    )
    invalid = client.get("/api/tasks", params={"sort": "unsupported"})

    assert response.status_code == 200
    assert [item["name"] for item in response.json()["items"]] == ["beta"]
    assert invalid.status_code == 422


@pytest.mark.parametrize("disconnected", [True, False])
def test_websocket_close_survives_disconnect_and_legacy_handshake_failure(disconnected):
    import asyncio

    from pyruns.web.app import _close_stream_socket

    sent = []
    incoming = iter([{"type": "websocket.connect"}, {"type": "websocket.disconnect", "code": 1006}])

    async def receive():
        return next(incoming)

    async def send(message):
        sent.append(message["type"])
        if message["type"] == "websocket.close":
            raise AttributeError("legacy transport has no transfer task", name="transfer_data_task")

    async def close():
        websocket = WebSocket({"type": "websocket"}, receive, send)
        await websocket.accept()
        if disconnected:
            await websocket.receive()
        await _close_stream_socket(websocket)

    asyncio.run(close())
    assert sent == (["websocket.accept"] if disconnected else ["websocket.accept", "websocket.close"])


def test_logs_websocket_streams_live_chunks(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    log_file = workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log"
    log_file.write_text("existing\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    initialized = _watch_log_stream_initialization(runtime)
    client = TestClient(create_app(runtime))

    with client.websocket_connect("/api/tasks/alpha/logs/stream") as websocket:
        assert initialized.wait(2)
        with log_file.open("a", encoding="utf-8") as handle:
            handle.write("hello from stream")
        log_emitter.emit(
            "alpha",
            "hello from stream",
            offset=log_file.stat().st_size,
            task_dir=str(workspace / TASKS_DIR / "alpha"),
        )
        payload = _receive_stream_data(websocket)

    assert payload["type"] == "chunk"
    assert payload["task_name"] == "alpha"
    assert payload["content"] == "hello from stream"
    assert payload["offset"] == log_file.stat().st_size
    assert payload["activity"] is True


def test_logs_websocket_closes_when_active_workspace_changes(tmp_path):
    workspace_a = _make_workspace(tmp_path, "main")
    workspace_b = _make_workspace(tmp_path, "alt")
    _add_task(workspace_a, "same-name", status="completed", log_text="workspace-a\n")
    _add_task(workspace_b, "same-name", status="completed", log_text="workspace-b\n")
    runtime = _build_runtime(workspace_a)
    initialized = _watch_log_stream_initialization(runtime)
    client = TestClient(create_app(runtime))

    with client.websocket_connect("/api/tasks/same-name/logs/stream") as websocket:
        assert initialized.wait(2)
        runtime.change_run_root(str(workspace_b))
        with pytest.raises(WebSocketDisconnect):
            _receive_stream_data(websocket)


def test_logs_websocket_stream_catches_up_from_client_offset(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    log_file = workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log"
    log_file.write_text("initial\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    initial = client.get("/api/tasks/alpha/logs", params={"log_file_name": "run1.log", "tail_lines": 20})
    assert initial.status_code == 200
    offset = initial.json()["offset"]
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write("gap-before-ws\n")

    with client.websocket_connect(f"/api/tasks/alpha/logs/stream?log_file_name=run1.log&offset={offset}") as websocket:
        payload = _receive_stream_data(websocket)

    assert payload["type"] == "chunk"
    assert payload["task_name"] == "alpha"
    assert "gap-before-ws" in payload["content"]
    assert payload["offset"] == log_file.stat().st_size
    assert payload["log_file_name"] == "run1.log"
    assert not payload.get("activity")


def test_logs_websocket_replays_backlog_without_poll_delay(tmp_path):
    import pyruns.web.runtime as runtime_module

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    log_file = workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log"
    log_file.write_text("A" * (5 * 1024), encoding="utf-8")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    original_get_logs = runtime.get_task_logs
    reads_complete = threading.Event()
    read_count = 0

    def tracked_get_logs(*args, **kwargs):
        nonlocal read_count
        payload = original_get_logs(*args, **kwargs)
        if kwargs.get("offset") is not None:
            read_count += 1
            if read_count >= 5:
                reads_complete.set()
        return payload

    with (
        patch.object(runtime, "get_task_logs", side_effect=tracked_get_logs),
        patch.object(runtime_module, "get_log_options", wraps=runtime_module.get_log_options) as get_options,
        patch("pyruns.web.app.LOG_STREAM_TAIL_CHUNK_SIZE", 1024),
        patch("pyruns.web.app.LOG_STREAM_TAIL_INTERVAL_SEC", 1.0),
    ):
        with client.websocket_connect(
            "/api/tasks/alpha/logs/stream?log_file_name=run1.log&offset=0"
        ) as websocket:
            assert reads_complete.wait(1.5)
            chunks = [_receive_stream_data(websocket) for _ in range(5)]

    assert "".join(chunk["content"] for chunk in chunks) == "A" * (5 * 1024)
    assert all(chunk["type"] == "chunk" for chunk in chunks)
    assert not any(chunk.get("activity") for chunk in chunks)
    assert chunks[-1]["offset"] == log_file.stat().st_size
    get_options.assert_not_called()


def test_logs_websocket_replay_waits_for_full_send_queue(tmp_path):
    import asyncio

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    log_file = workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log"
    log_file.write_text("".join(char * 1024 for char in "ABCD"), encoding="utf-8")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    original_get_logs = runtime.get_task_logs
    original_send_json = WebSocket.send_json
    reads_complete = threading.Event()
    send_started = threading.Event()
    release_send = threading.Event()
    read_count = 0

    def tracked_get_logs(*args, **kwargs):
        nonlocal read_count
        payload = original_get_logs(*args, **kwargs)
        if kwargs.get("offset") is not None:
            read_count += 1
            if read_count >= 4:
                reads_complete.set()
        return payload

    async def blocked_send(self, data, mode="text"):
        if data.get("type") == "chunk" and not send_started.is_set():
            send_started.set()
            assert await asyncio.to_thread(release_send.wait, 2)
        await original_send_json(self, data, mode=mode)

    with (
        patch.object(runtime, "get_task_logs", side_effect=tracked_get_logs),
        patch.object(WebSocket, "send_json", blocked_send),
        patch("pyruns.web.app.LOG_STREAM_TAIL_CHUNK_SIZE", 1024),
        patch("pyruns.web.app.LOG_STREAM_QUEUE_LIMIT", 2),
    ):
        with client.websocket_connect(
            "/api/tasks/alpha/logs/stream?log_file_name=run1.log&offset=0"
        ) as websocket:
            try:
                assert send_started.wait(2)
                assert reads_complete.wait(2)
            finally:
                release_send.set()
            first_three = [_receive_stream_data(websocket) for _ in range(3)]
            assert [item["content"] for item in first_three] == [char * 1024 for char in "ABC"]
            fourth = _receive_stream_data(websocket)

    assert fourth["content"] == "D" * 1024
    assert fourth["offset"] == log_file.stat().st_size


def test_logs_websocket_replays_live_chunks_when_send_queue_fills(tmp_path, log_stream_idle):
    import asyncio

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    task_dir = workspace / TASKS_DIR / "alpha"
    log_file = task_dir / "run_logs" / "run1.log"
    log_file.write_text("", encoding="utf-8")
    client = TestClient(create_app(_build_runtime(workspace)))
    original_send_json = WebSocket.send_json
    idle = log_stream_idle
    send_started = threading.Event()
    release_send = threading.Event()

    async def blocked_send(self, data, mode="text"):
        if data.get("content") == "A" and not send_started.is_set():
            send_started.set()
            assert await asyncio.to_thread(release_send.wait, 3)
        await original_send_json(self, data, mode=mode)

    with (
        patch.object(WebSocket, "send_json", blocked_send),
        patch.object(log_emitter, "subscribe", wraps=log_emitter.subscribe) as subscribe,
        patch("pyruns.web.app.LOG_STREAM_QUEUE_LIMIT", 2),
        patch("pyruns.web.app.LOG_STREAM_TAIL_INTERVAL_SEC", 10.0),
    ):
        with client.websocket_connect(
            "/api/tasks/alpha/logs/stream?log_file_name=run1.log&offset=0"
        ) as websocket:
            try:
                assert idle.wait(2)
                with log_file.open("a", encoding="utf-8") as handle:
                    handle.write("A")
                log_emitter.emit(
                    "alpha", "A", offset=1, log_file_name="run1.log", task_dir=str(task_dir),
                )
                assert send_started.wait(2)
                for offset, char in enumerate("BCD", start=2):
                    with log_file.open("a", encoding="utf-8") as handle:
                        handle.write(char)
                    log_emitter.emit(
                        "alpha", char, offset=offset, log_file_name="run1.log", task_dir=str(task_dir),
                    )
                delivered = threading.Event()
                subscribe.call_args.kwargs["loop"].call_soon_threadsafe(delivered.set)
                assert delivered.wait(2)
            finally:
                release_send.set()
            first_three = [_receive_stream_data(websocket) for _ in range(3)]
            assert [item["content"] for item in first_three] == ["A", "B", "C"]
            fourth = _receive_stream_data(websocket)

    assert fourth["content"] == "D"
    assert fourth["offset"] == 4


@pytest.mark.parametrize("during_initial_read", [False, True], ids=["ready", "initial-read"])
@pytest.mark.parametrize("oversized", [False, True], ids=["burst", "oversized"])
@pytest.mark.parametrize("resume", [False, True], ids=["live", "resume"])
def test_logs_websocket_recovers_dispatch_overflow(tmp_path, during_initial_read, oversized, resume, log_stream_idle):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    task_dir = workspace / TASKS_DIR / "alpha"
    log_file = task_dir / "run_logs" / "run1.log"
    log_file.write_bytes(b"")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    original_get_logs = runtime.get_task_logs
    original_send = WebSocket.send_json
    initial_read = threading.Event()
    release_initial = threading.Event()
    idle = log_stream_idle
    loop_blocked = threading.Event()
    release_loop = threading.Event()
    sent_all = threading.Event()
    sent_messages = []
    chunks = ["中" * 32] if oversized else [f"{index:03d}\n" for index in range(30)]
    expected = "".join(chunks)
    expected_bytes = len(expected.encode("utf-8"))

    def get_logs(*args, **kwargs):
        if during_initial_read and not initial_read.is_set():
            initial_read.set()
            assert release_initial.wait(3)
        return original_get_logs(*args, **kwargs)

    def block_loop():
        loop_blocked.set()
        assert release_loop.wait(3)

    async def send_json(self, data, mode="text"):
        await original_send(self, data, mode=mode)
        sent_messages.append(data)
        if data.get("offset") == expected_bytes:
            sent_all.set()

    with (
        patch.object(runtime, "get_task_logs", side_effect=get_logs),
        patch.object(WebSocket, "send_json", send_json),
        patch.object(log_emitter, "subscribe", wraps=log_emitter.subscribe) as subscribe,
        patch("pyruns.web.app.LOG_STREAM_QUEUE_LIMIT", 2),
        patch("pyruns.web.app.LOG_STREAM_PENDING_CHARS", 8),
        patch("pyruns.web.app.LOG_STREAM_TAIL_INTERVAL_SEC", 0.01),
    ):
        url = "/api/tasks/alpha/logs/stream?log_file_name=run1.log" + ("&offset=0" if resume else "")
        with client.websocket_connect(url) as websocket:
            try:
                assert (initial_read if during_initial_read else idle).wait(3)
                loop = subscribe.call_args.kwargs["loop"]
                loop.call_soon_threadsafe(block_loop)
                assert loop_blocked.wait(3)
                offset = 0
                for chunk in chunks:
                    data = chunk.encode("utf-8")
                    with log_file.open("ab") as handle:
                        handle.write(data)
                    offset += len(data)
                    log_emitter.emit(
                        "alpha", chunk, offset=offset, byte_length=len(data),
                        log_file_name="run1.log", task_dir=str(task_dir),
                    )
                delivered = threading.Event()
                loop.call_soon_threadsafe(delivered.set)
                release_loop.set()
                assert delivered.wait(3)
                release_initial.set()
                assert sent_all.wait(3)
                messages = [_receive_stream_data(websocket) for message in sent_messages
                            if message.get("type") not in {"ready", "heartbeat"}]
            finally:
                release_loop.set()
                release_initial.set()

    assert "".join(message["content"] for message in messages) == expected
    assert all(message["type"] == "chunk" for message in messages)
    assert messages[-1]["offset"] == expected_bytes


def test_logs_websocket_replay_preserves_order_when_emitter_fires(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    task_dir = workspace / TASKS_DIR / "alpha"
    log_file = task_dir / "run_logs" / "run1.log"
    log_file.write_text("A" * 2048, encoding="utf-8")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    original_get_logs = runtime.get_task_logs
    first_read = threading.Event()
    release_read = threading.Event()

    def pause_first_read(*args, **kwargs):
        payload = original_get_logs(*args, **kwargs)
        if kwargs.get("offset") == 0 and not first_read.is_set():
            first_read.set()
            assert release_read.wait(2)
        return payload

    with (
        patch.object(runtime, "get_task_logs", side_effect=pause_first_read),
        patch.object(log_emitter, "subscribe", wraps=log_emitter.subscribe) as subscribe,
        patch("pyruns.web.app.LOG_STREAM_TAIL_CHUNK_SIZE", 1024),
    ):
        with client.websocket_connect(
            "/api/tasks/alpha/logs/stream?log_file_name=run1.log&offset=0"
        ) as websocket:
            try:
                assert first_read.wait(2)
                with log_file.open("a", encoding="utf-8") as handle:
                    handle.write("B" * 1024)
                log_emitter.emit(
                    "alpha", "B" * 1024, offset=log_file.stat().st_size,
                    log_file_name="run1.log", task_dir=str(task_dir),
                )
                delivered = threading.Event()
                subscribe.call_args.kwargs["loop"].call_soon_threadsafe(delivered.set)
                assert delivered.wait(2)
            finally:
                release_read.set()
            chunks = [_receive_stream_data(websocket) for _ in range(3)]

    assert "".join(chunk["content"] for chunk in chunks) == "A" * 2048 + "B" * 1024
    assert [chunk["offset"] for chunk in chunks] == [1024, 2048, 3072]


def test_logs_websocket_keeps_emitter_chunk_during_initial_selection(tmp_path):
    from pyruns.utils.info_io import stat_task_log

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    task_dir = workspace / TASKS_DIR / "alpha"
    log_file = task_dir / "run_logs" / "run1.log"
    log_file.write_text("initial\n", encoding="utf-8")
    initial_offset = log_file.stat().st_size
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    initial_read = threading.Event()
    release_read = threading.Event()
    stale_read = threading.Event()
    polled = threading.Event()
    poll_count = 0
    original_get_logs = runtime.get_task_logs

    def pause_initial_read(*args, **kwargs):
        payload = original_get_logs(*args, **kwargs)
        if kwargs.get("tail_lines") == 0 and not initial_read.is_set():
            initial_read.set()
            assert release_read.wait(2)
        if kwargs.get("offset") == initial_offset:
            stale_read.set()
        return payload

    def track_stat(task_dir, name):
        nonlocal poll_count
        poll_count += 1
        if poll_count >= 3:
            polled.set()
        return stat_task_log(task_dir, name)

    with (
        patch.object(runtime, "get_task_logs", side_effect=pause_initial_read),
        patch.object(log_emitter, "subscribe", wraps=log_emitter.subscribe) as subscribe,
        patch("pyruns.web.app.stat_task_log", side_effect=track_stat),
        patch("pyruns.web.app.LOG_STREAM_TAIL_INTERVAL_SEC", 0.01),
        patch("pyruns.web.app.LOG_STREAM_EMITTER_QUIET_SEC", 0),
    ):
        with client.websocket_connect("/api/tasks/alpha/logs/stream") as websocket:
            try:
                assert initial_read.wait(2)
                with log_file.open("a", encoding="utf-8") as handle:
                    handle.write("live\n")
                log_emitter.emit(
                    "alpha", "live\r\n", offset=log_file.stat().st_size,
                    byte_length=log_file.stat().st_size - initial_offset,
                    log_file_name="run1.log", task_dir=str(task_dir),
                )
                delivered = threading.Event()
                subscribe.call_args.kwargs["loop"].call_soon_threadsafe(delivered.set)
                assert delivered.wait(2)
            finally:
                release_read.set()
            payload = _receive_stream_data(websocket)
            assert polled.wait(2)

    assert payload["content"] == "live\r\n"
    assert payload["offset"] == log_file.stat().st_size
    assert not stale_read.is_set()


def test_logs_websocket_replays_gap_during_initial_selection(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    task_dir = workspace / TASKS_DIR / "alpha"
    log_file = task_dir / "run_logs" / "run1.log"
    log_file.write_text("initial\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    initial_read = threading.Event()
    release_read = threading.Event()
    original_get_logs = runtime.get_task_logs

    def pause_initial_read(*args, **kwargs):
        payload = original_get_logs(*args, **kwargs)
        if kwargs.get("tail_lines") == 0 and not initial_read.is_set():
            initial_read.set()
            assert release_read.wait(2)
        return payload

    with (
        patch.object(runtime, "get_task_logs", side_effect=pause_initial_read),
        patch.object(log_emitter, "subscribe", wraps=log_emitter.subscribe) as subscribe,
    ):
        with client.websocket_connect("/api/tasks/alpha/logs/stream") as websocket:
            try:
                assert initial_read.wait(2)
                with log_file.open("a", encoding="utf-8") as handle:
                    handle.write("silent\nlive\n")
                log_emitter.emit(
                    "alpha", "live\n", offset=log_file.stat().st_size,
                    byte_length=len("live\n"), log_file_name="run1.log", task_dir=str(task_dir),
                )
                delivered = threading.Event()
                subscribe.call_args.kwargs["loop"].call_soon_threadsafe(delivered.set)
                assert delivered.wait(2)
            finally:
                release_read.set()
            payload = _receive_stream_data(websocket)

    assert payload["type"] == "chunk"
    assert payload["content"].replace("\r", "") == "silent\nlive\n"
    assert payload["offset"] == log_file.stat().st_size


@pytest.mark.parametrize(
    ("file_suffix", "emitter_text"),
    [
        ("silent\nlive\n", "live\n"),
        ("Xa\nb\n", "a\r\nb\r\n"),
    ],
)
def test_logs_websocket_replays_file_gap_before_emitter_chunk(tmp_path, file_suffix, emitter_text, log_stream_idle):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    task_dir = workspace / TASKS_DIR / "alpha"
    log_file = task_dir / "run_logs" / "run1.log"
    log_file.write_text("base\n", encoding="utf-8")
    offset = log_file.stat().st_size
    client = TestClient(create_app(_build_runtime(workspace)))
    idle = log_stream_idle

    with patch("pyruns.web.app.LOG_STREAM_TAIL_INTERVAL_SEC", 1.0):
        with client.websocket_connect(
            f"/api/tasks/alpha/logs/stream?log_file_name=run1.log&offset={offset}"
        ) as websocket:
            assert idle.wait(2)
            with log_file.open("a", encoding="utf-8") as handle:
                handle.write(file_suffix)
            log_emitter.emit(
                "alpha", emitter_text, offset=log_file.stat().st_size,
                log_file_name="run1.log", task_dir=str(task_dir),
            )
            payload = _receive_stream_data(websocket)

    assert payload["type"] == "chunk"
    assert payload["content"].replace("\r", "") == file_suffix
    assert payload["offset"] == log_file.stat().st_size


def test_logs_websocket_uses_written_byte_length_for_crlf_emitter(tmp_path, log_stream_idle):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    task_dir = workspace / TASKS_DIR / "alpha"
    log_file = task_dir / "run_logs" / "run1.log"
    log_file.write_text("base\n", encoding="utf-8")
    offset = log_file.stat().st_size
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    idle = log_stream_idle

    with (
        patch.object(runtime, "get_task_logs", wraps=runtime.get_task_logs) as get_logs,
        patch("pyruns.web.app.LOG_STREAM_TAIL_INTERVAL_SEC", 1.0),
    ):
        with client.websocket_connect(
            f"/api/tasks/alpha/logs/stream?log_file_name=run1.log&offset={offset}"
        ) as websocket:
            assert idle.wait(2)
            with log_file.open("ab") as handle:
                handle.write(b"raw\r\n")
            log_emitter.emit(
                "alpha", "raw\r\n", offset=log_file.stat().st_size,
                byte_length=len(b"raw\r\n"), log_file_name="run1.log", task_dir=str(task_dir),
            )
            payload = _receive_stream_data(websocket)
            assert get_logs.call_count == 1

    assert payload["content"] == "raw\r\n"
    assert payload["offset"] == log_file.stat().st_size


def test_logs_websocket_ignores_emitter_for_another_run_log(tmp_path, log_stream_idle):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    task_dir = workspace / TASKS_DIR / "alpha"
    run_log = task_dir / "run_logs" / "run1.log"
    run_log.write_text("base\n", encoding="utf-8")
    other_log = task_dir / "run_logs" / "run2.log"
    offset = run_log.stat().st_size
    client = TestClient(create_app(_build_runtime(workspace)))
    idle = log_stream_idle

    with patch("pyruns.web.app.LOG_STREAM_TAIL_INTERVAL_SEC", 0.01):
        with client.websocket_connect(
            f"/api/tasks/alpha/logs/stream?log_file_name=run1.log&offset={offset}"
        ) as websocket:
            assert idle.wait(2)
            other_log.write_text("other run\n", encoding="utf-8")
            log_emitter.emit(
                "alpha", "other run\n", offset=other_log.stat().st_size,
                log_file_name="run2.log", task_dir=str(task_dir),
            )
            with run_log.open("a", encoding="utf-8") as handle:
                handle.write("current run\n")
            payload = _receive_stream_data(websocket)

    assert payload["type"] == "chunk"
    assert payload["log_file_name"] == "run1.log"
    assert payload["content"].replace("\r", "") == "current run\n"


def test_cancelled_log_read_does_not_hold_event_loop_shutdown(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", log_text="first\n")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    entered, release, finished = (threading.Event() for _ in range(3))
    read = runtime.get_task_logs

    def blocked(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(8)
            return read(*args, **kwargs)
        finally:
            finished.set()

    def close_client():
        with TestClient(create_app(runtime)) as client:
            with client.websocket_connect("/api/tasks/alpha/logs/stream"):
                assert entered.wait(3)

    monkeypatch.setattr(runtime, "get_task_logs", blocked)
    try:
        with ThreadPoolExecutor(1) as pool:
            try:
                pool.submit(close_client).result(4)
                assert not finished.is_set()
            finally:
                release.set()
        assert finished.wait(3)
    finally:
        runtime.shutdown()


def test_logs_websocket_initial_lookup_does_not_block_http(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="completed", log_text="first\nsecond\n")
    runtime = _build_runtime(workspace)
    entered = threading.Event()
    release = threading.Event()
    original_lookup = runtime.get_task_log_stream_context

    def slow_lookup(name):
        entered.set()
        assert release.wait(10), "test did not release the task lookup"
        return original_lookup(name)

    monkeypatch.setattr(runtime, "get_task_log_stream_context", slow_lookup)
    # A shared TestClient lifespan keeps HTTP and WebSocket on the same loop.
    with TestClient(create_app(runtime)) as client:
        def receive_log():
            with client.websocket_connect(
                "/api/tasks/alpha/logs/stream?log_file_name=run1.log&offset=0"
            ) as websocket:
                return _receive_stream_data(websocket)

        with ThreadPoolExecutor(max_workers=2) as workers:
            stream = workers.submit(receive_log)
            try:
                assert entered.wait(5)
                request = workers.submit(client.get, "/api/system/info")
                response = request.result(timeout=2)
                assert response.status_code == 200
                assert response.json()["version"] == __version__
                assert not release.is_set()
            finally:
                release.set()
            message = stream.result(timeout=5)

    assert message["type"] == "chunk"
    assert message["content"].replace("\r", "") == "first\nsecond\n"
    assert message["log_file_name"] == "run1.log"
    assert message["offset"] == (workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log").stat().st_size


@pytest.mark.parametrize("operation", ["workspace", "stat", "queue_switch"])
def test_logs_websocket_slow_poll_does_not_block_http(tmp_path, monkeypatch, log_stream_idle, operation):
    from concurrent.futures import ThreadPoolExecutor
    from pyruns.web import app as app_mod

    workspace = _make_workspace(tmp_path, "main")
    queued = operation == "queue_switch"
    _add_task(workspace, "alpha", status="queued" if queued else "completed", log_text="first\n")
    task_dir = workspace / TASKS_DIR / "alpha"
    queue_log = task_dir / "run_logs" / "queue.log"
    queue_log.write_text("waiting\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    entered = threading.Event()
    release = threading.Event()
    close = threading.Event()

    if operation == "workspace":
        owner, attribute = runtime, "workspace_stream_is_current"
    else:
        owner, attribute = app_mod, "stat_task_log"
    original = getattr(owner, attribute)

    def slow_operation(*args, **kwargs):
        if not release.is_set():
            entered.set()
            assert release.wait(10), "test did not release log I/O"
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, attribute, slow_operation)
    monkeypatch.setattr(app_mod, "LOG_STREAM_TAIL_INTERVAL_SEC", 60 if queued else 0.01)
    filename = "queue.log" if queued else "run1.log"
    resume = "" if queued else "&offset=0"
    sessions = []
    with TestClient(create_app(runtime)) as client:
        def receive_log():
            with client.websocket_connect(
                f"/api/tasks/alpha/logs/stream?log_file_name={filename}{resume}"
            ) as websocket:
                sessions.append(websocket)
                message = _receive_stream_data(websocket)
                assert close.wait(10)
                return message

        with ThreadPoolExecutor(max_workers=2) as workers:
            stream = workers.submit(receive_log)
            responsive = False
            try:
                if queued:
                    assert log_stream_idle.wait(5)
                    run_log = task_dir / "run_logs" / "run1.log"
                    run_log.write_text("run start\n", encoding="utf-8")
                    log_emitter.emit("alpha", "run start\r\n", offset=run_log.stat().st_size,
                                     log_file_name="run1.log", task_dir=str(task_dir))
                assert entered.wait(5)
                response = workers.submit(client.get, "/api/system/info").result(timeout=2)
                assert response.status_code == 200
                assert not release.is_set()
                responsive = True
            finally:
                release.set()
                close.set()
                if not responsive and sessions:
                    sessions[0].close()
            message = stream.result(timeout=5)
    assert message["type"] == "chunk"
    if queued:
        assert message["content"] == "run start\r\n"
    else:
        assert message["content"].replace("\r", "") == "first\n"
    assert message["log_file_name"] == "run1.log"


def test_logs_websocket_discards_poll_size_older_than_a_live_chunk(tmp_path, monkeypatch, log_stream_idle):
    from concurrent.futures import ThreadPoolExecutor
    from pyruns.utils.info_io import stat_task_log
    from pyruns.web import app as app_mod

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="completed", log_text="first\n")
    task_dir = workspace / TASKS_DIR / "alpha"
    log = task_dir / "run_logs" / "run1.log"
    runtime = _build_runtime(workspace)
    entered, release, polled_again = (threading.Event() for _ in range(3))
    armed = threading.Event()
    monkeypatch.setattr(app_mod, "LOG_STREAM_TAIL_INTERVAL_SEC", 0.01)

    def stale_stat(task_dir, name):
        state = stat_task_log(task_dir, name)
        if not armed.is_set():
            return state
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        else:
            polled_again.set()
        return state

    monkeypatch.setattr(app_mod, "stat_task_log", stale_stat)
    with TestClient(create_app(runtime)) as client:
        with client.websocket_connect(
            f"/api/tasks/alpha/logs/stream?log_file_name=run1.log&offset={log.stat().st_size}"
        ) as websocket, ThreadPoolExecutor(max_workers=1) as workers:
            received = False
            try:
                assert log_stream_idle.wait(5)
                armed.set()
                assert entered.wait(5)
                with log.open("a", encoding="utf-8", newline="") as handle:
                    handle.write("live\n")
                log_emitter.emit("alpha", "live\r\n", offset=log.stat().st_size,
                                 log_file_name="run1.log", task_dir=str(task_dir))
                first = workers.submit(_receive_stream_data, websocket).result(timeout=2)
                assert first["type"] == "chunk" and first["content"] == "live\r\n"
                received = True
            finally:
                release.set()
                if not received:
                    websocket.close()
            assert polled_again.wait(5)
            with log.open("a", encoding="utf-8", newline="") as handle:
                handle.write("marker\n")
            log_emitter.emit("alpha", "marker\r\n", offset=log.stat().st_size,
                             log_file_name="run1.log", task_dir=str(task_dir))
            second = workers.submit(websocket.receive_json).result(timeout=2)
            # After polling resumes, either the file (LF) or the live emitter
            # (CRLF) can deliver the marker. Both must advance the same cursor.
            assert second["type"] == "chunk" and second["content"] in ("marker\n", "marker\r\n")
            assert second["offset"] == log.stat().st_size


@pytest.mark.parametrize("buffer_case", ["raw", "gap", "count_limit", "char_limit"])
def test_logs_websocket_buffers_run_switch_with_bounded_disk_fallback(
    tmp_path, monkeypatch, log_stream_idle, buffer_case,
):
    from concurrent.futures import ThreadPoolExecutor
    from pyruns.web import app as app_mod

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="queued")
    task_dir = workspace / TASKS_DIR / "alpha"
    queue_log = task_dir / "run_logs" / "queue.log"
    run_log = task_dir / "run_logs" / "run1.log"
    queue_log.write_bytes(b"waiting\n")
    prefix = "silent\n" if buffer_case == "gap" else ""
    run_log.write_text(prefix, encoding="utf-8", newline="")
    runtime = _build_runtime(workspace)
    entered, release = threading.Event(), threading.Event()
    original_stat = app_mod.stat_task_log

    def blocked_stat(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original_stat(*args, **kwargs)

    monkeypatch.setattr(app_mod, "stat_task_log", blocked_stat)
    monkeypatch.setattr(app_mod, "LOG_STREAM_TAIL_INTERVAL_SEC", 60)
    if buffer_case == "count_limit":
        monkeypatch.setattr(app_mod, "LOG_STREAM_QUEUE_LIMIT", 2)
    if buffer_case == "char_limit":
        monkeypatch.setattr(app_mod, "LOG_STREAM_PENDING_CHARS", 12)
    chunks = [f"line{index}\r\n" for index in range(4)]
    expected = prefix + "".join(chunks).replace("\r", "")

    with TestClient(create_app(runtime)) as client:
        with client.websocket_connect(
            "/api/tasks/alpha/logs/stream?log_file_name=queue.log"
        ) as websocket, ThreadPoolExecutor(max_workers=1) as workers:
            try:
                assert log_stream_idle.wait(5)
                with queue_log.open("ab") as handle:
                    handle.write(b"assigned\n")
                for chunk in chunks:
                    data = chunk.replace("\r", "").encode("utf-8")
                    with run_log.open("ab") as handle:
                        handle.write(data)
                    log_emitter.emit("alpha", chunk, offset=run_log.stat().st_size,
                                     byte_length=len(data), log_file_name="run1.log", task_dir=str(task_dir))
                    assert entered.wait(5)
                    # Let each callback finish so this exercises the switch
                    # buffer, independently of the emitter's dispatch bound.
                    assert client.get("/api/system/info").status_code == 200
            finally:
                release.set()

            def receive_all():
                messages = []
                while True:
                    message = _receive_stream_data(websocket)
                    messages.append(message)
                    if message.get("log_file_name") == "run1.log" and message.get("offset") == len(expected.encode()):
                        return messages

            receiving = workers.submit(receive_all)
            try:
                messages = receiving.result(timeout=5)
            finally:
                if not receiving.done():
                    websocket.close()
    assert messages[0]["log_file_name"] == "queue.log"
    assert messages[0]["content"].replace("\r", "") == "assigned\n"
    run_messages = messages[1:]
    assert all(item["log_file_name"] == "run1.log" and item["type"] == "chunk" for item in run_messages)
    assert "".join(item["content"] for item in run_messages).replace("\r", "") == expected
    assert len({item["offset"] for item in run_messages}) == len(run_messages)
    if buffer_case == "raw":
        assert [item["content"] for item in run_messages] == chunks
    elif buffer_case in {"count_limit", "char_limit"}:
        assert [item["content"] for item in run_messages] == [expected]


def test_logs_websocket_rejects_invalid_log_file_name(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    client = TestClient(create_app(_build_runtime(workspace)))

    with client.websocket_connect(
        "/api/tasks/alpha/logs/stream?log_file_name=..%2Fsecret.log&offset=0"
    ) as websocket:
        with pytest.raises(WebSocketDisconnect):
            _receive_stream_data(websocket)


def test_logs_websocket_resets_after_live_log_is_truncated(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    log_file = workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log"
    log_file.write_text("existing output that is longer than the replacement\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    initial = client.get(
        "/api/tasks/alpha/logs",
        params={"log_file_name": "run1.log", "tail_lines": 20},
    ).json()
    initialized = threading.Event()
    original_get_logs = runtime.get_task_logs

    def tracked_get_logs(*args, **kwargs):
        payload = original_get_logs(*args, **kwargs)
        if (
            kwargs.get("offset") == initial["offset"]
            and kwargs.get("log_identity") == initial["log_identity"]
        ):
            initialized.set()
        return payload

    runtime.get_task_logs = tracked_get_logs
    stream_url = (
        "/api/tasks/alpha/logs/stream?log_file_name=run1.log"
        f"&offset={initial['offset']}&log_identity={initial['log_identity']}"
    )
    with client.websocket_connect(stream_url) as websocket:
        assert initialized.wait(2)
        log_file.write_text("new\n", encoding="utf-8")
        payload = _receive_stream_data(websocket)

    assert payload["type"] == "reset"
    assert payload["task_name"] == "alpha"
    assert payload["log_file_name"] == "run1.log"
    assert payload["log_identity"] == initial["log_identity"]
    assert payload["content"].replace("\r", "") == "new\n"
    assert payload["offset"] == log_file.stat().st_size


@pytest.mark.parametrize("transport", ["http", "websocket", "websocket_resume"])
def test_live_log_reloads_bounded_tail_after_same_size_external_rewrite(tmp_path, transport, log_stream_idle):
    workspace = _make_workspace(tmp_path, "observe")
    _add_task(workspace, "writer", status="running")
    log = workspace / TASKS_DIR / "writer" / "run_logs" / "run1.log"
    stamp = 1_700_000_000_000_000_000
    log.write_bytes(b"history\n" * 4000 + b"before\n")
    os.utime(log, ns=(stamp, stamp))
    endpoint = "/api/tasks/writer/logs"
    params = {"log_file_name": "run1.log", "tail_lines": 1}

    def overwrite():
        with log.open("r+b") as writer:
            writer.seek(-7, os.SEEK_END)
            writer.write(b"AFTER!\n")
        # Same inode, length and millisecond, with an old writer clock.
        os.utime(log, ns=(stamp, stamp + 500_000))

    with TestClient(create_app(_build_runtime(workspace, owns_task_lifecycle=False))) as client:
        initial = client.get(endpoint, params=params).json()
        assert initial["content"] == "before\n"
        cursor = {**params, **{k: initial[k] for k in ("offset", "log_identity", "log_revision")}}
        if transport != "websocket":
            overwrite()
        if transport == "http":
            reset = client.get(endpoint, params=cursor).json()
            assert reset["reset"] is True
        else:
            with client.websocket_connect(endpoint + "/stream?" + urlencode(cursor)) as ws:
                if transport == "websocket":
                    assert log_stream_idle.wait(5)
                    overwrite()
                reset = _receive_stream_data(ws)
                assert reset["type"] == "reset"
                assert bool(reset.get("activity")) == (transport == "websocket")
        assert reset["content"] == "AFTER!\n" and reset["tail_truncated"]
        assert reset["offset"] == initial["offset"] and reset["log_identity"] == initial["log_identity"]
        assert reset["log_revision"] != initial["log_revision"]
        cursor["log_revision"] = reset["log_revision"]
        with patch("pyruns.web.runtime.safe_read_log", side_effect=AssertionError("read idle log body")):
            quiet = client.get(endpoint, params=cursor).json()
            assert not quiet["reset"] and quiet["content"] == ""
        with log.open("ab") as writer:
            writer.write(b"delta\n")
        appended = client.get(endpoint, params=cursor).json()
        assert not appended["reset"] and appended["content"] == "delta\n"
        # A local emitter can advance the byte cursor before its disk revision
        # is available. An equal-length overwrite while disconnected must be visible.
        with log.open("r+b") as writer:
            writer.seek(-6, os.SEEK_END)
            writer.write(b"newer\n")
        resumed = client.get(endpoint, params={**cursor, "offset": appended["offset"]}).json()
        assert resumed["reset"] and resumed["content"] == "newer\n"


def test_logs_websocket_stream_tails_run_log_file_without_emitter(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    log_file = workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log"
    log_file.write_text("existing\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    initialized = _watch_log_stream_initialization(runtime)
    client = TestClient(create_app(runtime))

    with client.websocket_connect("/api/tasks/alpha/logs/stream") as websocket:
        assert initialized.wait(2)
        with log_file.open("a", encoding="utf-8") as handle:
            handle.write("file fallback chunk\n")
        payload = _receive_stream_data(websocket)

    assert payload["type"] == "chunk"
    assert payload["task_name"] == "alpha"
    assert payload["content"].replace("\r\n", "\n") == "file fallback chunk\n"
    assert payload["offset"] == log_file.stat().st_size
    assert payload["activity"] is True


def test_logs_websocket_idle_tail_skips_log_listing_but_catches_up(tmp_path):
    from pyruns.utils.info_io import get_log_options, stat_task_log

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running", log_text="existing\n")
    log_file = workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log"
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    offset = log_file.stat().st_size
    polled = threading.Event()
    appended = threading.Event()
    identity_calls = 0

    def track_stat(task_dir, name):
        nonlocal identity_calls
        identity_calls += 1
        if identity_calls == 3:
            polled.set()
            # Sample the completed append. During write(), Linux stat may
            # already show a new mtime at the old size, warranting a reset.
            assert appended.wait(5)
        return stat_task_log(task_dir, name)

    with (
        patch.object(runtime, "get_task_logs", wraps=runtime.get_task_logs) as get_logs,
        patch("pyruns.web.runtime.get_log_options", wraps=get_log_options) as list_logs,
        patch("pyruns.web.app.stat_task_log", side_effect=track_stat),
        patch("pyruns.web.app.LOG_STREAM_TAIL_INTERVAL_SEC", 0.01),
        patch("pyruns.web.app.LOG_STREAM_EMITTER_QUIET_SEC", 0),
    ):
        with client.websocket_connect(
            f"/api/tasks/alpha/logs/stream?log_file_name=run1.log&offset={offset}"
        ) as websocket:
            try:
                assert polled.wait(2)
                assert get_logs.call_count == 1
                assert list_logs.call_count == 0
                with log_file.open("a", encoding="utf-8") as handle:
                    handle.write("after idle\n")
            finally:
                appended.set()
            payload = _receive_stream_data(websocket)

    assert payload["type"] == "chunk"
    assert payload["content"].replace("\r", "") == "after idle\n"
    assert payload["offset"] == log_file.stat().st_size


def test_logs_websocket_stream_tails_queued_gpu_log_from_client_offset(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="queued")
    task_dir = workspace / TASKS_DIR / "alpha"
    queue_log = task_dir / "run_logs" / "queue.log"
    queue_log.write_text("waiting\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))

    initial = client.get(
        "/api/tasks/alpha/logs",
        params={"log_file_name": "queue.log", "tail_lines": 20},
    )
    assert initial.status_code == 200
    offset = initial.json()["offset"]

    appended = False
    original_get_logs = runtime.get_task_logs

    def tracked_get_logs(*args, **kwargs):
        nonlocal appended
        payload = original_get_logs(*args, **kwargs)
        if not appended and kwargs.get("log_file_name") == "queue.log" and kwargs.get("offset") == offset:
            # Complete the write between the initial snapshot and the next poll.
            with queue_log.open("a", encoding="utf-8", newline="") as handle:
                handle.write("\rstill waiting")
            appended = True
        return payload

    runtime.get_task_logs = tracked_get_logs
    with client.websocket_connect(
        f"/api/tasks/alpha/logs/stream?log_file_name=queue.log&offset={offset}"
    ) as websocket:
        payload = _receive_stream_data(websocket)

    assert appended
    assert payload["type"] == "chunk"
    assert payload["task_name"] == "alpha"
    assert payload["log_file_name"] == "queue.log"
    assert payload["content"] == "\rstill waiting"
    assert payload["offset"] == queue_log.stat().st_size


def test_logs_websocket_idle_queue_skips_log_listing_until_run_starts(tmp_path):
    from pyruns.utils.info_io import stat_task_log

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="queued")
    task_dir = workspace / TASKS_DIR / "alpha"
    queue_log = task_dir / "run_logs" / "queue.log"
    queue_log.write_text("waiting\n", encoding="utf-8")
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    offset = queue_log.stat().st_size
    polled = threading.Event()
    identity_calls = 0

    def track_stat(task_dir, name):
        nonlocal identity_calls
        identity_calls += 1
        if identity_calls >= 3:
            polled.set()
        return stat_task_log(task_dir, name)

    with (
        patch.object(runtime, "get_task_logs", wraps=runtime.get_task_logs) as get_logs,
        patch("pyruns.web.app.stat_task_log", side_effect=track_stat),
        patch("pyruns.web.app.LOG_STREAM_TAIL_INTERVAL_SEC", 0.01),
        patch("pyruns.web.app.LOG_STREAM_EMITTER_QUIET_SEC", 0),
    ):
        with client.websocket_connect(
            f"/api/tasks/alpha/logs/stream?log_file_name=queue.log&offset={offset}"
        ) as websocket:
            assert polled.wait(2)
            assert get_logs.call_count == 1
            update_task_info(str(task_dir), lambda info: info.update(status="running", run_index=1))
            with runtime.task_manager._lock:
                current = runtime.task_manager._tasks_by_name["alpha"]
                current["status"] = "running"
                current["run_index"] = 1
            run_log = task_dir / "run_logs" / "run1.log"
            run_log.write_text("running after queue\n", encoding="utf-8")
            payload = _receive_stream_data(websocket)

    assert payload["type"] == "chunk"
    assert payload["log_file_name"] == "run1.log"
    assert payload["content"].replace("\r", "") == "running after queue\n"


def test_logs_websocket_drains_queue_log_before_run_emitter(tmp_path, log_stream_idle):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="queued")
    task_dir = workspace / TASKS_DIR / "alpha"
    queue_log = task_dir / "run_logs" / "queue.log"
    queue_log.write_text("waiting\n", encoding="utf-8")
    run_log = task_dir / "run_logs" / "run1.log"
    offset = queue_log.stat().st_size
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    idle = log_stream_idle

    with patch("pyruns.web.app.LOG_STREAM_TAIL_INTERVAL_SEC", 1.0):
        with client.websocket_connect(
            f"/api/tasks/alpha/logs/stream?log_file_name=queue.log&offset={offset}"
        ) as websocket:
            assert idle.wait(2)
            with queue_log.open("a", encoding="utf-8") as handle:
                handle.write("assigned\n")
            update_task_info(str(task_dir), lambda info: info.update(status="running", run_index=1))
            with runtime.task_manager._lock:
                current = runtime.task_manager._tasks_by_name["alpha"]
                current["status"] = "running"
                current["run_index"] = 1
            run_log.write_text("run start\n", encoding="utf-8")
            log_emitter.emit(
                "alpha", "run start\n", offset=run_log.stat().st_size,
                byte_length=run_log.stat().st_size,
                log_file_name="run1.log", task_dir=str(task_dir),
            )
            queue_chunk = _receive_stream_data(websocket)
            assert queue_chunk["log_file_name"] == "queue.log"
            assert queue_chunk["content"].replace("\r", "") == "assigned\n"
            run_chunk = _receive_stream_data(websocket)

    assert run_chunk["log_file_name"] == "run1.log"
    assert run_chunk["content"].replace("\r", "") == "run start\n"


def test_logs_websocket_stream_tails_active_run_log_created_after_connect(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    log_file = workspace / TASKS_DIR / "alpha" / "run_logs" / "run1.log"
    assert not log_file.exists()
    runtime = _build_runtime(workspace)
    initialized = _watch_log_stream_initialization(runtime)
    client = TestClient(create_app(runtime))

    with client.websocket_connect("/api/tasks/alpha/logs/stream") as websocket:
        assert initialized.wait(2)
        log_file.write_text("created after connect\n", encoding="utf-8")
        payload = _receive_stream_data(websocket)

    assert payload["type"] == "chunk"
    assert payload["task_name"] == "alpha"
    assert payload["content"].replace("\r\n", "\n") == "created after connect\n"
    assert payload["activity"]
    assert payload["offset"] == log_file.stat().st_size


def test_logs_websocket_stream_finds_queue_log_created_after_connect(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="queued")
    queue_log = workspace / TASKS_DIR / "alpha" / "run_logs" / "queue.log"
    runtime = _build_runtime(workspace)
    client = TestClient(create_app(runtime))
    initialized = threading.Event()
    discovered = threading.Event()
    original_get_logs = runtime.get_task_logs

    def track_selection(*args, **kwargs):
        payload = original_get_logs(*args, **kwargs)
        if kwargs.get("tail_lines") == 0:
            initialized.set()
            if payload.get("selected_log") == "queue.log":
                discovered.set()
        return payload

    with patch.object(runtime, "get_task_logs", side_effect=track_selection):
        with client.websocket_connect("/api/tasks/alpha/logs/stream") as websocket:
            assert initialized.wait(2)
            queue_log.write_text("queued after connect\n", encoding="utf-8")
            assert discovered.wait(2)
            payload = _receive_stream_data(websocket)

    assert payload["type"] == "chunk"
    assert payload["log_file_name"] == "queue.log"
    assert payload["content"].replace("\r", "") == "queued after connect\n"


def test_logs_websocket_stream_switches_from_queue_log_to_active_run_log(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="queued")
    task_dir = workspace / TASKS_DIR / "alpha"
    queue_log = task_dir / "run_logs" / "queue.log"
    queue_log.write_text("waiting\n", encoding="utf-8")
    run_log = task_dir / "run_logs" / "run1.log"
    runtime = _build_runtime(workspace)
    initialized = _watch_log_stream_initialization(runtime)
    client = TestClient(create_app(runtime))

    with client.websocket_connect("/api/tasks/alpha/logs/stream") as websocket:
        assert initialized.wait(2)
        update_task_info(str(task_dir), lambda info: info.update(status="running", run_index=1))
        with runtime.task_manager._lock:
            current = runtime.task_manager._tasks_by_name["alpha"]
            current["status"] = "running"
            current["run_index"] = 1
        run_log.write_text("running after queue\n", encoding="utf-8")
        payload = _receive_stream_data(websocket)

    assert payload["type"] == "chunk"
    assert payload["task_name"] == "alpha"
    assert payload["content"].replace("\r\n", "\n") == "running after queue\n"
    assert payload["offset"] == run_log.stat().st_size


def test_logs_websocket_stream_accepts_run_log_emitter_chunk_after_queue_offset(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="queued")
    task_dir = workspace / TASKS_DIR / "alpha"
    queue_log = task_dir / "run_logs" / "queue.log"
    queue_log.write_text("waiting in a much larger queue log\n", encoding="utf-8")
    run_log = task_dir / "run_logs" / "run1.log"
    runtime = _build_runtime(workspace)
    initialized = _watch_log_stream_initialization(runtime)
    client = TestClient(create_app(runtime))

    with client.websocket_connect("/api/tasks/alpha/logs/stream") as websocket:
        assert initialized.wait(2)
        update_task_info(str(task_dir), lambda info: info.update(status="running", run_index=1))
        with runtime.task_manager._lock:
            current = runtime.task_manager._tasks_by_name["alpha"]
            current["status"] = "running"
            current["run_index"] = 1
        run_log.write_text("run start\n", encoding="utf-8")
        log_emitter.emit(
            "alpha",
            "run start\r\n",
            offset=run_log.stat().st_size,
            log_file_name="run1.log",
            task_dir=str(task_dir),
        )
        payload = _receive_stream_data(websocket)

    assert payload["type"] == "chunk"
    assert payload["task_name"] == "alpha"
    assert payload["content"] == "run start\r\n"
    assert payload["offset"] == run_log.stat().st_size
    assert payload["log_file_name"] == "run1.log"


def test_logs_websocket_stream_uses_bounded_queue():
    source = WEB_APP.read_text(encoding="utf-8")

    assert "LOG_STREAM_TAIL_INTERVAL_SEC" in source
    assert "tail_log_file" in source
    assert "tail_lines=0" in source
    assert "emitter_quiet = time.monotonic() - last_emitter_chunk_at >= LOG_STREAM_EMITTER_QUIET_SEC" in source
    assert "stream_log_name == QUEUE_LOG_FILENAME" in source
    assert "asyncio.Queue(maxsize=LOG_STREAM_QUEUE_LIMIT)" in source
    assert "include_metadata=True" in source
    assert "stream_offsets: dict[str, int]" in source
    assert "except asyncio.QueueFull" in source
    assert "queue.get_nowait()" in source


def test_metrics_endpoint_returns_sampler_payload(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    runtime.metrics_sampler.sample = MagicMock(return_value={
        "cpu_percent": 10.0,
        "mem_percent": 20.0,
        "gpus": [],
    })
    client = TestClient(create_app(runtime))

    response = client.get("/api/system/metrics")

    assert response.status_code == 200
    assert response.json()["cpu_percent"] == 10.0
    assert response.json()["host"] == socket.gethostname()
    runtime.metrics_sampler.sample.assert_called_once_with(
        include_processes=False,
        detail=False,
        include_memory_details=True,
    )

    response = client.get(
        "/api/system/metrics?include_processes=true&detail=true"
    )

    assert response.status_code == 200
    runtime.metrics_sampler.sample.assert_called_with(
        include_processes=True,
        detail=True,
        include_memory_details=True,
    )


def test_cpu_core_metrics_endpoint_samples_on_demand_without_gpu_query(tmp_path):
    runtime = _build_runtime(_make_workspace(tmp_path, "main"))
    with patch("pyruns.core.system_metrics.psutil.cpu_percent", return_value=[20.0, 80.0]) as sample_cpu:
        with patch.object(runtime.metrics_sampler, "sample") as sample_system:
            response = TestClient(create_app(runtime)).get("/api/system/metrics/cpu")

    assert response.status_code == 200
    assert response.json()["per_core_percent"] == [20.0, 80.0]
    assert "time_percent" in response.json()
    sample_cpu.assert_called_once_with(interval=0.2, percpu=True)
    sample_system.assert_not_called()


def test_process_details_endpoint_reads_only_requested_pid(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    runtime.metrics_sampler.get_process_details = MagicMock(return_value={
        "pid": 4321,
        "available": True,
        "user": "researcher",
    })
    client = TestClient(create_app(runtime))

    response = client.get("/api/system/processes/4321")

    assert response.status_code == 200
    assert response.json()["pid"] == 4321
    runtime.metrics_sampler.get_process_details.assert_called_once_with(4321)


def test_process_details_endpoint_rejects_invalid_pid(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    client = TestClient(create_app(_build_runtime(workspace)))

    response = client.get("/api/system/processes/0")

    assert response.status_code == 400
    assert "positive integer" in response.json()["detail"]


def test_runtime_helper_edges_and_conda_error_paths(tmp_path, monkeypatch):
    from pyruns.web import runtime as runtime_mod

    assert runtime_mod._int_setting({"x": "bad"}, "x", 5) == 5
    assert runtime_mod._int_setting({"x": 0}, "x", 5, minimum=2) == 2
    assert runtime_mod._clip_text_middle("abcdef", 0) == ""
    assert runtime_mod._clip_text_middle("abcdef", 6) == "abcdef"
    assert runtime_mod._clip_text_middle("abcdef", 3) == "abc"
    assert "[truncated]" in runtime_mod._clip_text_middle("a" * 80, 40)

    monkeypatch.setattr(runtime_mod._cfg, "DEFAULT_TASK_SUMMARY_SEARCH_TEXT_CHARS", 10)
    capped = runtime_mod._cap_summary_task_payloads([
        {"name": "short", "search_text": "abc"},
        {"name": "long", "search_text": "x" * 30},
    ])
    assert capped[0]["search_text"] == "abc"
    assert len(capped[1]["search_text"]) == 10

    executable = tmp_path / "python.exe"
    executable.write_text("", encoding="utf-8")
    assert runtime_mod.PyrunsRuntime._resolve_executable("") == ""
    assert runtime_mod.PyrunsRuntime._resolve_executable(str(tmp_path / "missing.exe")) == ""
    assert runtime_mod.PyrunsRuntime._resolve_executable(str(executable)) == str(executable.resolve())
    monkeypatch.setattr(runtime_mod.shutil, "which", lambda value: str(executable) if value == "py" else None)
    assert runtime_mod.PyrunsRuntime._resolve_executable("py") == str(executable.resolve())
    assert runtime_mod.PyrunsRuntime._env_name_from_path("/opt/conda", "/opt/conda") == "base"

    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    runtime.settings["conda_executable"] = "missing-conda"
    assert runtime.list_conda_envs()["available"] is False

    runtime.settings["conda_executable"] = "conda"
    monkeypatch.setattr(runtime, "_resolve_executable", lambda value: "/bin/conda")

    def raise_on_env_list(command, **kwargs):
        if command[1:3] == ["info", "--json"]:
            raise RuntimeError("info failed")
        raise OSError("env list failed")

    monkeypatch.setattr(runtime_mod.subprocess, "run", raise_on_env_list)
    payload = runtime.list_conda_envs()
    assert payload["available"] is False
    assert "env list failed" in payload["error"]

    class Result:
        def __init__(self, returncode, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    monkeypatch.setattr(
        runtime_mod.subprocess,
        "run",
        lambda command, **kwargs: Result(1, stdout="stdout failure") if command[1:4] == ["env", "list", "--json"] else Result(0, stdout="{}"),
    )
    payload = runtime.list_conda_envs()
    assert payload["available"] is False
    assert payload["error"] == "stdout failure"


def test_runtime_list_conda_envs_parses_successful_payloads(tmp_path, monkeypatch):
    from pyruns.web import runtime as runtime_mod

    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    root_prefix = tmp_path / "conda"
    env_prefix = root_prefix / "envs" / "train"
    runtime.settings["conda_executable"] = "conda"
    monkeypatch.setenv("CONDA_DEFAULT_ENV", "train")
    monkeypatch.setattr(runtime, "_resolve_executable", lambda value: str(tmp_path / "conda.exe"))

    class Result:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(command, **kwargs):
        if command[1:3] == ["info", "--json"]:
            return Result(stdout=json.dumps({"root_prefix": str(root_prefix)}))
        return Result(stdout=json.dumps({"envs": [str(root_prefix), str(env_prefix), str(env_prefix)]}))

    monkeypatch.setattr(runtime_mod.subprocess, "run", fake_run)

    payload = runtime.list_conda_envs()

    assert payload["available"] is True
    assert [item["name"] for item in payload["envs"]] == ["base", "train"]
    assert payload["envs"][1]["active"] is True


def test_runtime_task_operation_error_branches(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    runtime = _build_runtime(workspace)
    runtime.ensure_tasks_loaded()

    monkeypatch.setattr(runtime, "require_task", lambda name, refresh=True, summary=False: {"name": name, "dir": str(workspace / TASKS_DIR / "alpha"), "_load_error": "load failed"})
    with pytest.raises(ValueError, match="load failed"):
        runtime.start_task("alpha")
    with pytest.raises(ValueError, match="load failed"):
        runtime.start_tasks_batch(["alpha"])

    monkeypatch.setattr(runtime, "require_task", lambda name, refresh=True, summary=False: {"name": name, "dir": str(workspace / TASKS_DIR / "alpha")})
    monkeypatch.setattr(
        runtime.task_manager,
        "request_task_cancel",
        lambda name, **_identity: False,
    )
    with pytest.raises(ValueError, match="cannot be cancelled"):
        runtime.cancel_task("alpha")

    with pytest.raises(ValueError, match="No valid tasks"):
        runtime.start_tasks_batch(["", " "])
    with pytest.raises(ValueError, match="No valid tasks"):
        runtime.delete_tasks_batch(["", " "])
    with pytest.raises(ValueError, match="No valid tasks"):
        runtime.export_tasks_csv(["", " "])

    monkeypatch.setattr(runtime.task_manager, "delete_tasks", lambda names: [])
    with pytest.raises(ValueError, match="Could not move any selected tasks to trash"):
        runtime.delete_tasks_batch(["alpha"])

    monkeypatch.setattr(runtime.task_manager, "set_task_pinned", lambda name, pinned: (False, "Task not found"))
    with pytest.raises(KeyError):
        runtime.set_task_pin("alpha", True)
    monkeypatch.setattr(runtime.task_manager, "set_task_pinned", lambda name, pinned: (False, "bad pin"))
    with pytest.raises(ValueError, match="bad pin"):
        runtime.set_task_pin("alpha", True)

    monkeypatch.setattr(runtime.task_manager, "update_task_notes", lambda name, notes, expected, **kw: (False, "Task not found"))
    with pytest.raises(KeyError):
        runtime.update_task_notes("alpha", "note", "")
    monkeypatch.setattr(runtime.task_manager, "update_task_notes", lambda name, notes, expected, **kw: (False, "bad notes"))
    with pytest.raises(ValueError, match="bad notes"):
        runtime.update_task_notes("alpha", "note", "")

    monkeypatch.setattr(runtime.task_manager, "update_task_env", lambda name, env, expected, **kw: (False, "Task not found"))
    with pytest.raises(KeyError):
        runtime.update_task_env("alpha", {}, {})
    monkeypatch.setattr(runtime.task_manager, "update_task_env", lambda name, env, expected, **kw: (False, "bad env"))
    with pytest.raises(ValueError, match="bad env"):
        runtime.update_task_env("alpha", {}, {})

    monkeypatch.setattr(runtime.task_manager, "rename_task", lambda name, new_name: (False, "Task not found"))
    with pytest.raises(KeyError):
        runtime.rename_task("alpha", "beta")
    monkeypatch.setattr(runtime.task_manager, "rename_task", lambda name, new_name: (False, "bad rename"))
    with pytest.raises(ValueError, match="bad rename"):
        runtime.rename_task("alpha", "beta")

    monkeypatch.setattr(runtime.task_manager, "reorder_tasks", lambda items, **kwargs: (False, "Task not found: ghost"))
    with pytest.raises(KeyError):
        runtime.reorder_tasks([{"name": "ghost"}])
    monkeypatch.setattr(runtime.task_manager, "reorder_tasks", lambda items, **kwargs: (False, "bad order"))
    with pytest.raises(ValueError, match="bad order"):
        runtime.reorder_tasks([])


def test_runtime_cancel_binds_the_refreshed_runner_run_and_attempt(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    runtime = _build_runtime(workspace)
    task_dir = workspace / TASKS_DIR / "alpha"
    captured = {}

    def request_cancel(name, **kwargs):
        captured["name"] = name
        captured.update(kwargs)
        return True

    monkeypatch.setattr(runtime.task_manager, "request_task_cancel", request_cancel)

    result = runtime.cancel_task("alpha")

    info = load_task_info(str(task_dir))
    assert result["name"] == "alpha"
    assert captured == {
        "name": "alpha",
        "expected_runner_id": info["runner_id"],
        "expected_run_index": 1,
        "expected_attempt_id": str(info.get("_attempt_id", "") or ""),
    }


@pytest.mark.parametrize("replacement_state", ["queued", "cancelled", "cancel_requested", "local_stop_terminal"])
def test_runtime_cancel_rejects_replacement_attempt_with_same_owner_and_index(tmp_path, monkeypatch, replacement_state):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    manager = runtime.task_manager
    monkeypatch.setattr(manager, "trigger_update", lambda: None)
    assert manager._sync_status_to_disk("alpha", "queued", expected_statuses={"pending"})
    task_dir = workspace / TASKS_DIR / "alpha"
    info_path = task_dir / TASK_INFO_FILENAME
    original_info = load_task_info(str(task_dir))
    original_request = manager.request_task_cancel
    replacement = {}

    def requeue_before_cancel(name, **identity):
        manager._mark_failed_on_disk(manager.get_task(name), final_status="cancelled")
        manager.scan_disk()
        assert manager.rerun_task(name)
        info = load_task_info(str(task_dir))
        assert info["_attempt_id"] != original_info["_attempt_id"]
        assert info["runner_id"] == original_info["runner_id"]
        assert active_task_run_index(info) == active_task_run_index(original_info)
        if replacement_state in {"cancelled", "local_stop_terminal"}:
            assert manager._sync_status_to_disk(name, "running", expected_statuses={"queued"})
            manager._mark_failed_on_disk(manager.get_task(name), final_status="cancelled")
        elif replacement_state == "cancel_requested":
            update_task_info(str(task_dir), lambda current: current.update({"cancel_requested_at": "2026-10-15"}))
        replacement["bytes"] = info_path.read_bytes()
        # A durable request can be returned after a local stop has to retry.
        if replacement_state in {"cancel_requested", "local_stop_terminal"}:
            return False
        return original_request(name, **identity)

    if replacement_state == "local_stop_terminal":
        monkeypatch.setattr(manager, "cancel_task", requeue_before_cancel)
    else:
        monkeypatch.setattr(manager, "request_task_cancel", requeue_before_cancel)

    with pytest.raises(ValueError, match="cannot be cancelled"):
        runtime.cancel_task("alpha")
    assert info_path.read_bytes() == replacement["bytes"]


def test_runtime_cancel_rejects_replacement_after_expired_local_stop(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    manager = runtime.task_manager
    monkeypatch.setattr(manager, "trigger_update", lambda: None)
    monkeypatch.setattr(manager, "_running_info_has_live_owner", lambda _info: True)
    assert manager._sync_status_to_disk("alpha", "running", expected_statuses={"pending"})
    task_dir = workspace / TASKS_DIR / "alpha"
    info_path = task_dir / TASK_INFO_FILENAME
    update_task_info(str(task_dir), lambda info: info.update({
        "runner_id": f"{manager.runner_host}:123:expired", "runner_host": manager.runner_host,
        "lease_until": time.time() - 60, "pids": [987654321], "pid_create_times": [1.0],
    }))
    original_info = load_task_info(str(task_dir))
    replacement = {}

    def replace_after_stop(pid, *, expected_create_time):
        assert (pid, expected_create_time) == (987654321, 1.0)
        manager._mark_failed_on_disk(manager.get_task("alpha"), final_status="cancelled")
        manager.scan_disk()
        assert manager.rename_task("alpha", "original-renamed")[0]
        _add_task(workspace, "alpha")
        manager.scan_disk()
        assert manager._sync_status_to_disk("alpha", "running", expected_statuses={"pending"})
        manager._mark_failed_on_disk(manager.get_task("alpha"), final_status="cancelled")
        info = load_task_info(str(task_dir))
        assert info["_attempt_id"] != original_info["_attempt_id"]
        assert active_task_run_index(info) == active_task_run_index(original_info)
        replacement["bytes"] = info_path.read_bytes()
        return True

    monkeypatch.setattr("pyruns.core.task_manager.kill_process", replace_after_stop)

    with pytest.raises(ValueError, match="cannot be cancelled"):
        runtime.cancel_task("alpha")
    assert info_path.read_bytes() == replacement["bytes"]


def test_runtime_cancel_returns_a_task_that_finished_during_the_request(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    runtime = _build_runtime(workspace)
    task_dir = workspace / TASKS_DIR / "alpha"

    def finish_before_cancel(_name, **_identity):
        update_task_info(
            str(task_dir),
            lambda info: info.update({"status": "completed"}),
        )
        return False

    monkeypatch.setattr(runtime.task_manager, "request_task_cancel", finish_before_cancel)

    result = runtime.cancel_task("alpha")

    assert result["status"] == "completed"


def test_runtime_cancel_accepts_a_persisted_local_request_while_runner_retries(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    runtime = _build_runtime(workspace)
    task_dir = workspace / TASKS_DIR / "alpha"
    runner_id = runtime.task_manager.runner_id

    def persist_request(_name, **_identity):
        update_task_info(
            str(task_dir),
            lambda info: info.update({"cancel_requested_at": "2026-03-20_00-00-02"}),
        )
        return False

    monkeypatch.setattr(runtime.task_manager, "request_task_cancel", persist_request)

    result = runtime.cancel_task("alpha")

    assert result["status"] == "running"
    assert result["runner_id"] == runner_id


def test_runtime_cancel_accepts_a_pending_local_stop_request(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    runtime = _build_runtime(workspace)
    task_dir = workspace / TASKS_DIR / "alpha"
    runner_id = runtime.task_manager.runner_id

    def persist_pending_request(_name, **_identity):
        update_task_info(
            str(task_dir),
            lambda info: info.update(
                {
                    "cancel_requested_at": "2026-03-20_00-00-02",
                    "_pending_stop_summary": {
                        "run_index": active_task_run_index(info),
                        "event": "stopped",
                        "reason": "cancelled_by_user",
                    },
                }
            ),
        )
        return False

    monkeypatch.setattr(runtime.task_manager, "request_task_cancel", persist_pending_request)

    result = runtime.cancel_task("alpha")

    assert result["status"] == "running"
    assert result["runner_id"] == runner_id


def test_runtime_cancel_is_idempotent_for_an_already_terminal_task(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="completed")
    runtime = _build_runtime(workspace)

    monkeypatch.setattr(
        runtime.task_manager,
        "request_task_cancel",
        lambda *_args, **_kwargs: pytest.fail("a terminal task must not receive a cancel request"),
    )

    result = runtime.cancel_task("alpha")

    assert result["status"] == "completed"


def test_runtime_cancel_rejects_a_newer_run_that_finished_during_the_request(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="running")
    runtime = _build_runtime(workspace)
    task_dir = workspace / TASKS_DIR / "alpha"

    def finish_newer_run_before_cancel(_name, **_identity):
        update_task_info(
            str(task_dir),
            lambda info: info.update(
                {
                    "status": "completed",
                    "run_index": 2,
                    "run_statuses": ["completed", "completed"],
                }
            ),
        )
        return False

    monkeypatch.setattr(
        runtime.task_manager,
        "request_task_cancel",
        finish_newer_run_before_cancel,
    )

    with pytest.raises(ValueError, match="cannot be cancelled"):
        runtime.cancel_task("alpha")


def test_runtime_workspace_reload_shutdown_and_path_edges(tmp_path, monkeypatch):
    from pyruns.web import runtime as runtime_mod

    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    old_manager = runtime.task_manager
    shutdowns = []
    monkeypatch.setattr(old_manager, "shutdown", lambda: shutdowns.append("old"))

    new_workspace = _make_workspace(tmp_path, "next")
    info = runtime.change_run_root(str(new_workspace))

    assert info["run_root"] == str(new_workspace).replace("\\", "/")
    assert shutdowns == ["old"]

    with pytest.raises(ValueError, match="Run Root must contain"):
        runtime.change_run_root(str(tmp_path / "plain"))

    manager = runtime.task_manager
    monkeypatch.setattr(manager, "shutdown", lambda: shutdowns.append("current"))
    runtime.shutdown()
    assert shutdowns.count("old") == 1
    assert "current" in shutdowns

    shell_workspace = _make_workspace(tmp_path, SHELL_WORKSPACE_NAME)
    (shell_workspace / SCRIPT_INFO_FILENAME).write_text(json.dumps({"workspace_kind": WORKSPACE_KIND_SHELL}), encoding="utf-8")
    shell_runtime = _build_runtime(shell_workspace)
    shell_info = shell_runtime.get_workspace_info()
    assert shell_info["workspace_kind"] == WORKSPACE_KIND_SHELL
    assert shell_info["working_root"].endswith(str(tmp_path).replace("\\", "/"))

    assert runtime_mod._coerce_bool_payload(True) is True
    assert runtime_mod._coerce_bool_payload("yes") is True
    assert runtime_mod._coerce_bool_payload("no") is False
    assert runtime_mod._coerce_int_payload("bad", 7, minimum=2) == 7
    assert runtime_mod._coerce_float_payload("bad", 1.5, minimum=2.0) == 2.0
    assert runtime_mod._coerce_gpu_device_ids_payload(["0", "0", "x", 2]) == [0, 2]
    assert runtime_mod._coerce_gpu_device_ids_payload(object()) == []


def test_runtime_generator_preview_and_create_error_edges(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)

    with pytest.raises(ValueError, match="Unsupported generator mode"):
        runtime.preview_tasks_from_template(mode="bad", yaml_text="lr: 1")
    with pytest.raises(ValueError, match="Invalid YAML"):
        runtime.preview_tasks_from_template(mode="form", yaml_text="lr: [")
    with pytest.raises(ValueError, match="mapping"):
        runtime.preview_tasks_from_template(mode="form", yaml_text="[1, 2]")
    with pytest.raises(ValueError, match="YAML mode does not support batch syntax"):
        runtime.preview_tasks_from_template(mode="yaml", yaml_text="lr: 1 | 2")

    template = workspace / CONFIG_DEFAULT_FILENAME
    template.write_text("lr: 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="类型错误"):
        runtime.preview_tasks_from_template(mode="form", yaml_text="lr: text", template_value=CONFIG_DEFAULT_FILENAME)
    with pytest.raises(ValueError, match="类型错误"):
        runtime.preview_tasks_from_template(
            mode="form", yaml_text="lr: 0 | 1 | 2 | 3 | 4 | 5 | 6 | late-invalid\n",
            template_value=CONFIG_DEFAULT_FILENAME,
        )
    with TestClient(create_app(runtime)) as client:
        oversized = client.post(
            "/api/generator/preview", json={"mode": "form", "yaml_text": f"lr: 0:{10**30}\n"},
        )
        malformed_create = client.post(
            "/api/generator/create",
            json={"name_prefix": "invalid-interpolation", "mode": "yaml", "yaml_text": "lr: '${unclosed'\n", "append_timestamp": False},
        )
    assert oversized.status_code == 400
    assert "limit is 10000" in oversized.json()["detail"]
    assert malformed_create.status_code == 400
    assert "lr" in malformed_create.json()["detail"]
    assert not (workspace / TASKS_DIR / "invalid-interpolation").exists()

    result = runtime.preview_tasks_from_template(mode="form", yaml_text="lr: 1 | 2")
    assert result["count"] == 2
    assert len(result["items"]) == 2

    created = runtime.create_tasks_from_template(name_prefix="unit", mode="yaml", yaml_text="lr: 3", append_timestamp=False)
    assert created["count"] == 1
    assert created["task_kind"] == TASK_KIND_CONFIG

    with pytest.raises(ValueError, match="Unsupported generator mode"):
        runtime.create_tasks_from_template(name_prefix="bad", mode="bad", yaml_text="lr: 1", append_timestamp=False)

    shell_workspace = _make_workspace(tmp_path, SHELL_WORKSPACE_NAME)
    (shell_workspace / SCRIPT_INFO_FILENAME).write_text(json.dumps({"workspace_kind": WORKSPACE_KIND_SHELL}), encoding="utf-8")
    shell_runtime = _build_runtime(shell_workspace)
    with pytest.raises(ValueError, match="Shell workspace only supports shell mode"):
        shell_runtime.preview_tasks_from_template(mode="form", shell_text="echo hi")
    with pytest.raises(ValueError, match="non-empty"):
        shell_runtime.preview_tasks_from_template(mode="shell", shell_text="")
    shell_preview = shell_runtime.preview_tasks_from_template(mode="shell", shell_text="echo hi")
    assert shell_preview["task_kind"] == TASK_KIND_SHELL
    assert shell_preview["items"][0]["config_text"] == "echo hi"

    shell_created = shell_runtime.create_tasks_from_template(
        name_prefix="shell-task",
        mode="shell",
        shell_text="echo hi",
        append_timestamp=False,
    )
    assert shell_created["count"] == 1
    assert shell_created["task_kind"] == TASK_KIND_SHELL


def test_runtime_export_tasks_csv_handles_duplicate_names_and_empty_monitor_data(tmp_path, monkeypatch):
    import csv
    import io
    from pyruns.utils import track_store

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "with-records", status="completed")
    update_task_info(
        str(workspace / TASKS_DIR / "with-records"),
        lambda info: info.update({"records": [{"loss": 0.12}], "tracks": [{"loss": list(range(1024))}]}),
    )
    _add_task(workspace, "no-records", status="completed")
    runtime = _build_runtime(workspace)

    with monkeypatch.context() as patch:
        patch.setattr(track_store, "read_tracks", lambda *a, **kw: pytest.fail("export loaded unused curves"))
        csv_text = runtime.export_tasks_csv(["with-records", "", "with-records", "no-records"])

    assert list(csv.DictReader(io.StringIO(csv_text))) == [{
        "name": "with-records", "status": "completed", "run": "1", "start_time": "",
        "finish_time": "", "duration_seconds": "", "exit_code": "", "pid": "", "loss": "0.12",
    }]
    with pytest.raises(ValueError, match="No valid tasks"):
        runtime.export_tasks_csv(["", " "])


def test_web_json_export_includes_only_selected_task_attachments(tmp_path, monkeypatch):
    from pyruns.web import runtime as runtime_mod

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha", status="completed", log_text="a" * 65_536 + "\nlast line\n")
    _add_task(workspace, "pending")
    task_dir = workspace / TASKS_DIR / "alpha"
    update_task_info(str(task_dir), lambda info: info.update(
        records=[{"loss": 0.25}], notes="review me", env={"PRIVATE": "exclude"},
        run_environments=[{"host": "worker"}],
    ))
    runtime = _build_runtime(workspace)
    with TestClient(create_app(runtime)) as client:
        path = "/api/tasks/export/json"
        names = {"task_names": ["alpha", "pending", "alpha"]}
        response = client.post(path, json=names)
        assert response.status_code == 200
        alpha, pending = response.json()["tasks"]
        assert set(alpha) == {"name", "kind", "status", "created_at", "runs"}
        assert alpha["runs"][0]["loss"] == 0.25
        assert pending["runs"] == []

        response = client.post(path, json={**names, "fields": ["environment", "config", "notes", "logs"]})
        assert response.status_code == 200, response.text
        alpha, pending = response.json()["tasks"]
        assert alpha["run_environments"] == [{"host": "worker"}]
        assert alpha["notes"] == "review me"
        assert alpha["config"]["file"] == CONFIG_FILENAME
        assert "lr:" in alpha["config"]["text"]
        assert alpha["latest_log"]["file"] == "run1.log"
        assert alpha["latest_log"]["truncated"] is True
        assert alpha["latest_log"]["text"].splitlines()[-1] == "last line"
        assert "latest_log" not in pending
        assert "PRIVATE" not in response.text
        assert client.post(path, json={**names, "fields": ["unknown"]}).status_code == 422

        monkeypatch.setattr(runtime_mod, "MAX_JSON_EXPORT_BYTES", 16)
        assert client.post(path, json=names).status_code == 400


def test_export_reports_unreadable_metadata_without_overwriting_output_and_recovers(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    for name in ("damaged", "healthy"):
        _add_task(workspace, name, status="completed")
        update_task_info(str(workspace / TASKS_DIR / name), lambda info: info.update(records=[{"loss": 0.12}]))
    runtime = _build_runtime(workspace)
    selected = {"task_names": ["damaged", "healthy"]}
    info_path = workspace / TASKS_DIR / "damaged" / TASK_INFO_FILENAME
    original = info_path.read_bytes()
    output = tmp_path / "report.json"
    output.write_text("previous complete report\n", encoding="utf-8")

    with TestClient(create_app(runtime)) as client:
        before = client.post("/api/tasks/export/csv", json=selected)
        assert before.status_code == 200
        assert all(name in before.text for name in selected["task_names"])
        info_path.write_text("{broken", encoding="utf-8")
        failed = client.post("/api/tasks/export/csv", json=selected)
        assert failed.status_code == 400
        assert "Cannot export task 'damaged'" in failed.json()["detail"]

        result = subprocess.run(
            [sys.executable, "-m", "pyruns.cli.app", "-w", str(workspace), "export", "damaged", "healthy",
             "--format", "json", "--output", str(output)],
            cwd=tmp_path, capture_output=True, text=True, timeout=15,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        )
        assert result.returncode == 1, result.stderr
        assert "Cannot export task 'damaged'" in result.stderr
        assert result.stdout == ""
        assert output.read_text(encoding="utf-8") == "previous complete report\n"

        info_path.write_bytes(original)
        recovered = client.post("/api/tasks/export/csv", json=selected)
        assert recovered.status_code == 200
        assert recovered.content == before.content


def test_runtime_log_selection_and_launcher_picker_edges(tmp_path, monkeypatch):
    from pyruns.web import runtime as runtime_mod

    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "missing-log", status="completed")
    _add_task(workspace, "running-log", status="running")
    running = workspace / TASKS_DIR / "running-log"
    log_dir = running / "run_logs"
    log_dir.mkdir(exist_ok=True)
    (log_dir / "run1.log").write_text("hello\nworld\n", encoding="utf-8")
    runtime = _build_runtime(workspace)

    empty_logs = runtime.get_task_logs("missing-log", log_file_name="run99.log")
    assert empty_logs["content"] == ""
    assert empty_logs["selected_log"] == "run99.log"
    with pytest.raises(KeyError):
        runtime.get_task_logs("ghost")

    monkeypatch.setattr(
        runtime,
        "get_task",
        lambda task_name, refresh=False, summary=False: {
            "name": task_name,
            "dir": str(running),
            "status": "running",
            "run_index": "bad",
        },
    )
    payload = runtime.get_task_logs("running-log", tail_lines=1)
    assert payload["selected_log"] == "run1.log"
    assert "world" in payload["content"]
    chunk_payload = runtime.get_task_logs("running-log", offset=0, chunk_size=5)
    assert chunk_payload["content"].startswith("hello")
    tail_payload = runtime.get_task_logs("running-log", tail_bytes=5)
    tail_content = tail_payload["content"].replace("\r\n", "\n")
    assert "hello\nworld\n".endswith(tail_content)
    assert tail_content.endswith("ld\n")

    script = tmp_path / "train.py"
    config = tmp_path / "config.yaml"
    script.write_text("print('x')\n", encoding="utf-8")
    config.write_text("lr: 1\n", encoding="utf-8")
    assert runtime.validate_launcher_path("python", str(script))["ok"] is True
    assert runtime.validate_launcher_path("python", str(config))["ok"] is False
    assert runtime.validate_launcher_path("shell", str(tmp_path))["ok"] is True
    assert runtime.validate_launcher_path("config", "config.yaml", script_path=str(script))["ok"] is True
    assert runtime.validate_launcher_path("config", str(tmp_path / "bad.txt"))["ok"] is False
    assert runtime.validate_launcher_path("weird", str(tmp_path))["ok"] is False
    assert runtime.validate_launcher_path("python", "")["message"] == "Path is empty."

    monkeypatch.setattr(runtime_mod, "native_picker_available", lambda: False)
    with pytest.raises(ValueError, match="Native file picker"):
        runtime.pick_launcher_script_path()
    with pytest.raises(ValueError, match="Native file picker"):
        runtime.pick_launcher_config_path(str(script))
    with pytest.raises(ValueError, match="Native file picker"):
        runtime.pick_and_open_launcher_workspace()
    with pytest.raises(ValueError, match="Native folder picker"):
        runtime.pick_and_open_shell_workspace()

    monkeypatch.setattr(runtime_mod, "native_picker_available", lambda: True)
    monkeypatch.setattr(runtime_mod, "choose_script_file", lambda initial: "")
    with pytest.raises(ValueError, match="No script selected"):
        runtime.pick_launcher_script_path()
    with pytest.raises(ValueError, match="No script selected"):
        runtime.pick_and_open_launcher_workspace()
    monkeypatch.setattr(runtime_mod, "choose_directory", lambda initial: "")
    with pytest.raises(ValueError, match="No directory selected"):
        runtime.pick_and_open_shell_workspace()
    with pytest.raises(FileNotFoundError):
        runtime.pick_launcher_config_path(str(tmp_path / "missing.py"))

    config_info = runtime.get_template_content(CONFIG_DEFAULT_FILENAME)
    assert config_info["mode_hint"] == "yaml"
    assert config_info["parsed_config"]["lr"] == 0.01
    shell_template = workspace / "run.sh"
    shell_template.write_text("echo hi\n", encoding="utf-8")
    shell_info = runtime.get_template_content(str(shell_template))
    assert shell_info["mode_hint"] == "shell"


def test_runtime_shell_templates_only_include_task_payloads(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    project_root = tmp_path / "shell-project"
    project_root.mkdir()
    (project_root / ".git").mkdir()
    (project_root / ".git" / "ignored.sh").write_text("ignored\n", encoding="utf-8")
    (project_root / "run.sh").write_text("echo run\n", encoding="utf-8")
    (project_root / "notes.txt").write_text("ignore\n", encoding="utf-8")
    nested = project_root / "scripts" / "deep"
    nested.mkdir(parents=True)
    (nested / "train.sh").write_text("echo train\n", encoding="utf-8")

    script_info = {
        "workspace_kind": WORKSPACE_KIND_SHELL,
        "project_root": str(project_root),
    }
    (workspace / "script_info.json").write_text(json.dumps(script_info), encoding="utf-8")
    shell_task_dir = workspace / TASKS_DIR / "from-task"
    shell_task_dir.mkdir(parents=True)
    (shell_task_dir / "run.sh").write_text("echo task\n", encoding="utf-8")
    save_task_info(
        str(shell_task_dir),
        {
            "name": "from-task",
            "task_kind": TASK_KIND_SHELL,
            "config_file": "run.sh",
            "status": "completed",
        },
    )
    hidden_task = workspace / TASKS_DIR / ".hidden"
    hidden_task.mkdir()
    (workspace / TASKS_DIR / "not-a-dir").write_text("skip", encoding="utf-8")

    runtime = _build_runtime(workspace)
    original_getmtime = __import__("os").path.getmtime

    def fake_getmtime(path):
        if str(path).endswith("task_info.json"):
            raise OSError("missing mtime")
        return original_getmtime(path)

    monkeypatch.setattr("pyruns.web.runtime.os.path.getmtime", fake_getmtime)

    items = runtime.list_shell_templates(script_info)
    labels = [item["label"] for item in items]

    assert labels[0] == "from-task"
    assert "run.sh" not in labels
    assert "scripts/deep/train.sh" not in labels
    assert ".git/ignored.sh" not in labels
    assert "notes.txt" not in labels


def test_runtime_shell_templates_follow_manager_order(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    runtime.open_shell_workspace()

    def add_shell_task(name, **info):
        task_dir = Path(runtime.tasks_dir) / name
        task_dir.mkdir(parents=True)
        (task_dir / SHELL_CONFIG_FILENAME).write_text(f"echo {name}\n", encoding="utf-8")
        save_task_info(
            str(task_dir),
            {
                "name": name,
                "task_kind": TASK_KIND_SHELL,
                "config_file": SHELL_CONFIG_FILENAME,
                "status": "pending",
                "created_at": "2026-05-28_02-25-46",
                "start_times": [],
                "finish_times": [],
                "pinned": False,
                **info,
            },
        )

    add_shell_task("manual-completed", status="completed", task_order=0)
    add_shell_task("fresh-new", created_at="2026-05-31_22-50-00")
    add_shell_task(
        "running-manual",
        status="running",
        start_times=["2026-05-28_02-25-48"],
        task_order=2,
    )
    add_shell_task("pinned-fresh", pinned=True, created_at="2026-05-31_22-55-00")

    assert [item["label"] for item in runtime.list_shell_templates()] == [
        "pinned-fresh",
        "running-manual",
        "fresh-new",
        "manual-completed",
    ]


def test_runtime_generator_shell_and_picker_error_branches(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)
    runtime.open_shell_workspace()

    with pytest.raises(ValueError, match="only supports shell mode"):
        runtime.preview_tasks_from_template(mode="form", yaml_text="a: 1")
    with pytest.raises(ValueError, match="requires non-empty"):
        runtime.preview_tasks_from_template(mode="shell", shell_text="")
    with pytest.raises(ValueError, match="only supports shell mode"):
        runtime.create_tasks_from_template(name_prefix="x", mode="yaml", yaml_text="a: 1", append_timestamp=False)
    with pytest.raises(ValueError, match="requires non-empty"):
        runtime.create_tasks_from_template(name_prefix="x", mode="shell", shell_text="", append_timestamp=False)

    monkeypatch.setattr("pyruns.web.runtime.native_picker_available", lambda: False)
    with pytest.raises(ValueError, match="Native file picker"):
        runtime.pick_generator_shell_file()

    monkeypatch.setattr("pyruns.web.runtime.native_picker_available", lambda: True)
    monkeypatch.setattr("pyruns.web.runtime.choose_shell_file", lambda initial_dir: "")
    with pytest.raises(ValueError, match="No shell script selected"):
        runtime.pick_generator_shell_file()

    monkeypatch.setattr("pyruns.web.runtime.choose_shell_file", lambda initial_dir: str(tmp_path / "missing.sh"))
    with pytest.raises(FileNotFoundError, match="Shell script not found"):
        runtime.pick_generator_shell_file()


def test_runtime_launcher_picker_error_branches(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace)

    monkeypatch.setattr("pyruns.web.runtime.native_picker_available", lambda: False)
    with pytest.raises(ValueError, match="Native file picker"):
        runtime.pick_launcher_script_path()
    with pytest.raises(ValueError, match="Native file picker"):
        runtime.pick_launcher_config_path(str(tmp_path / "train.py"))
    with pytest.raises(ValueError, match="Native file picker"):
        runtime.pick_and_open_launcher_workspace()
    with pytest.raises(ValueError, match="Native folder picker"):
        runtime.pick_and_open_shell_workspace()

    monkeypatch.setattr("pyruns.web.runtime.native_picker_available", lambda: True)
    monkeypatch.setattr("pyruns.web.runtime.choose_script_file", lambda initial_dir: "")
    with pytest.raises(ValueError, match="No script selected"):
        runtime.pick_launcher_script_path()
    with pytest.raises(ValueError, match="No script selected"):
        runtime.pick_and_open_launcher_workspace()

    not_script = tmp_path / "not-script.txt"
    not_script.write_text("", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        runtime.pick_launcher_config_path(str(not_script))

    script_path = tmp_path / "train.py"
    script_path.write_text("print('train')\n", encoding="utf-8")
    monkeypatch.setattr("pyruns.web.runtime.choose_config_file", lambda initial_dir: "")
    with pytest.raises(ValueError, match="No YAML config selected"):
        runtime.pick_launcher_config_path(str(script_path))

    bad_config = tmp_path / "bad.txt"
    bad_config.write_text("", encoding="utf-8")
    monkeypatch.setattr("pyruns.web.runtime.choose_config_file", lambda initial_dir: str(bad_config))
    with pytest.raises(FileNotFoundError):
        runtime.pick_launcher_config_path(str(script_path))

    with pytest.raises(ValueError, match="Shell folder does not exist"):
        runtime.open_shell_workspace_at(str(tmp_path / "missing-dir"))


@pytest.mark.parametrize("summary,compact", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("deadline,expired", [(900, True), (1000, True), (1100, False), (None, None),
                                            ("invalid", None), (float("nan"), None),
                                            (float("inf"), None), (0, None)])
def test_task_snapshots_expose_execution_source_without_changing_status(monkeypatch, summary, compact, deadline, expired):
    monkeypatch.setattr("pyruns.core.task_manager.time.time", lambda: 1000)
    task = {"name": "remote", "status": "running", "runner_host": "worker-a",
            "lease_until": deadline, "lease_heartbeat": 800, "cancel_requested_at": 850}
    snapshot = TaskManager._snapshot_task_for_api(task, summary=summary, compact=compact)
    payload = TaskManager.serialize_task(snapshot, summary=summary, compact=compact)
    assert payload["runner_host"] == "worker-a"
    assert payload["lease_heartbeat"] == 800
    assert payload["cancel_requested_at"] == 850
    assert payload["runner_lease_expired"] is expired
    assert payload["status"] == task["status"] == "running"
    assert "runner_lease_expired" not in task
    task["status"] = "completed"
    assert TaskManager.serialize_task(task, summary=summary)["runner_lease_expired"] is None


def test_web_confirms_legacy_local_process_without_trusting_synced_metadata(tmp_path, monkeypatch):
    from pyruns.utils import runner_device

    monkeypatch.setattr(runner_device, "local_runner_device", lambda: "this-device")
    workspace = _make_workspace(tmp_path, "main")
    host = runner_device.local_runner_host()
    attempt = "6f83e331be5e41fd835d46a53cfabc18"
    env = {**os.environ, ENV_KEY_RUN_ATTEMPT_ID: attempt, ENV_KEY_RUN_INDEX: "1"}
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE, env=env, **hidden_subprocess_kwargs(),
    ) as process:
        created_at = get_process_create_time(process.pid)
        assert created_at is not None
        cases = {
            "legacy-local": {},
            "local-with-expired-lease": {"runner_device": "this-device", "lease_until": time.time() - 60},
            "copied-another-attempt": {"_attempt_id": "another-attempt"},
            "copied-another-device": {"runner_device": "other-device"},
            "reused-pid": {"pid_create_times": [created_at - 10]},
        }
        for name, overrides in cases.items():
            _add_task(workspace, name)
            update_task_info(str(workspace / TASKS_DIR / name), lambda info: info.update({
                "status": "running", "run_index": 1, "runner_host": host, "lease_until": time.time() + 60,
                "pids": [process.pid], "pid_create_times": [created_at], "_attempt_id": attempt,
                **overrides,
            }))
        runtime = _build_runtime(workspace, owns_task_lifecycle=False)
        try:
            client = TestClient(create_app(runtime))
            expected = {"legacy-local", "local-with-expired-lease"}
            for query in ("?summary=true&compact=true", "?summary=true", ""):
                response = client.get(f"/api/tasks{query}")
                assert response.status_code == 200
                items = response.json()["items"]
                assert {item["name"] for item in items if item["local_process_verified"]} == expected
                assert {item["status"] for item in items} == {"running"}
            assert client.get("/api/tasks/legacy-local").json()["local_process_verified"] is True
            assert client.get("/api/tasks/local-with-expired-lease").json()["runner_lease_expired"] is True

            assert process.stdin is not None
            process.stdin.close()
            process.wait(timeout=5)
            assert client.get("/api/tasks/legacy-local").json()["local_process_verified"] is False
        finally:
            runtime.shutdown()


def test_created_batch_only_starts_its_first_attempt_and_reports_skips(tmp_path):
    workspace = _make_workspace(tmp_path, "main")
    for name in ("alpha", "beta", "previous", "active", "alpha_unrelated"):
        _add_task(workspace, name)
    update_task_info(str(workspace / TASKS_DIR / "previous"), lambda info: info.update(
        start_times=["2026-10-15_12-00-00"], finish_times=["2026-10-15_12-00-01"],
        run_statuses=["completed"], run_index=1,
    ))
    update_task_info(str(workspace / TASKS_DIR / "active"), lambda info: info.update(
        status="queued", runner_id="other-runner", runner_host="other-host", lease_until=time.time() + 600,
    ))
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    client = TestClient(create_app(runtime))
    names = ["alpha", "beta", "previous", "active"]
    payload = {"task_names": names, "created_task_identities": {
        name: runtime.get_task(name)["task_identity"] for name in names
    }}
    try:
        with patch.object(runtime.task_manager, "_submit_task"):
            response = client.post("/api/tasks/batch/run", json=payload)
            assert response.status_code == 200
            assert response.json()["count"] == 2
            assert {item["name"] for item in response.json()["items"]} == {"alpha", "beta"}
            assert set(response.json()["skipped"]) == {"previous", "active"}
            assert runtime.get_task("alpha_unrelated")["status"] == "pending"
            assert client.post("/api/tasks/batch/run", json=payload).status_code == 400
            for name in ("alpha", "beta"):
                update_task_info(str(workspace / TASKS_DIR / name), lambda info: info.update(
                    status="completed", start_times=["2026-10-15_12-00-00"],
                    finish_times=["2026-10-15_12-00-01"], run_statuses=["completed"],
                ))
                runtime.get_task(name, refresh=True)
            assert client.post("/api/tasks/batch/run", json=payload).status_code == 400
            assert runtime.get_task("alpha")["run_index"] == 1
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("identity", [None, "old-directory-identity"])
def test_created_batch_rejects_missing_or_changed_identity_before_any_start(tmp_path, identity):
    workspace = _make_workspace(tmp_path, "main")
    for name in ("alpha", "beta"):
        _add_task(workspace, name)
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    identities = {"alpha": runtime.get_task("alpha")["task_identity"]}
    if identity is not None:
        identities["beta"] = identity
    try:
        with patch.object(runtime.task_manager, "_submit_task") as submit:
            response = TestClient(create_app(runtime)).post("/api/tasks/batch/run", json={
                "task_names": ["alpha", "beta"], "created_task_identities": identities,
            })
        assert response.status_code == 400
        assert "changed since creation" in response.json()["detail"]
        submit.assert_not_called()
        assert runtime.get_task("alpha")["status"] == "pending"
    finally:
        runtime.shutdown()


def test_created_batch_rechecks_directory_identity_at_claim_time(tmp_path, monkeypatch):
    workspace = _make_workspace(tmp_path, "main")
    _add_task(workspace, "alpha")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    identity = runtime.get_task("alpha")["task_identity"]
    original_sync = runtime.task_manager._sync_status_to_disk

    def replace_before_claim(*args, **kwargs):
        (workspace / TASKS_DIR / "alpha").rename(workspace / TASKS_DIR / "original")
        _add_task(workspace, "alpha")
        return original_sync(*args, **kwargs)

    monkeypatch.setattr(runtime.task_manager, "_sync_status_to_disk", replace_before_claim)
    try:
        with patch.object(runtime.task_manager, "_submit_task") as submit:
            response = TestClient(create_app(runtime)).post("/api/tasks/batch/run", json={
                "task_names": ["alpha"], "created_task_identities": {"alpha": identity},
            })
        assert response.status_code == 400
        submit.assert_not_called()
        assert load_task_info(str(workspace / TASKS_DIR / "alpha"))["status"] == "pending"
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("shell", [False, True])
def test_generator_response_can_submit_its_exact_created_batch(tmp_path, shell):
    workspace = _make_workspace(tmp_path, "main")
    runtime = _build_runtime(workspace, owns_task_lifecycle=False)
    client = TestClient(create_app(runtime))
    try:
        if shell:
            assert client.post("/api/workspace/shell").status_code == 200
        created = client.post("/api/generator/create", json={
            "name_prefix": "generated", "append_timestamp": False,
            "mode": "shell" if shell else "form",
            "shell_text": "echo test", "yaml_text": "epochs: 1:4:1\n",
        })
        assert created.status_code == 200
        items = created.json()["items"]
        identities = {task["name"]: task["task_identity"] for task in items}
        assert all(identities.values())
        with patch.object(runtime.task_manager, "_submit_task"):
            response = client.post("/api/tasks/batch/run", json={
                "task_names": list(identities), "created_task_identities": identities,
            })
        assert response.status_code == 200
        assert response.json()["count"] == (1 if shell else 3)
        assert {task["name"] for task in response.json()["items"]} == set(identities)
    finally:
        runtime.shutdown()
