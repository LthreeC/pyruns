import http.client
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from pyruns import __version__, update_release
from pyruns.web import self_update


class _Runtime:
    def __init__(self, active_count: int) -> None:
        self.active_count = active_count

    def active_task_count(self) -> int:
        return self.active_count


def test_blocked_task_submission_keeps_update_status_responsive(monkeypatch):
    coordinator = self_update.UiUpdateCoordinator(lambda: None, current_version="0.3.27")
    runtime = _Runtime(0)
    entered, release = threading.Event(), threading.Event()

    def submit():
        with coordinator.task_start_guard():
            entered.set()
            assert release.wait(5)

    try:
        with ThreadPoolExecutor(2) as pool:
            submission = pool.submit(submit)
            try:
                assert entered.wait(2)
                assert pool.submit(coordinator.system_status).result(2)[0] == "0.3.27"
                restart = pool.submit(coordinator.prepare_restart, runtime)
                with pytest.raises(self_update.ActiveTasksError):
                    restart.result(2)
            finally:
                release.set()
            submission.result(2)
        assert coordinator.prepare_restart(runtime)
    finally:
        coordinator.close()


def test_slow_shared_update_probe_does_not_hold_local_update_state(tmp_path, monkeypatch):
    runtime = _Runtime(0)
    coordinator = self_update.UiUpdateCoordinator(
        lambda: None, current_version="0.3.27",
    )
    entered, release = threading.Event(), threading.Event()

    def slow_probe(fallback):
        entered.set()
        assert release.wait(5)
        return fallback, None

    monkeypatch.setattr(self_update, "selected_release", slow_probe)
    try:
        with ThreadPoolExecutor(2) as pool:
            update = pool.submit(coordinator.prepare, runtime, target_version="0.3.28")
            try:
                assert entered.wait(2)
                assert pool.submit(coordinator.operation_status).result(2) == ("idle", None)
                assert pool.submit(coordinator.prepare_restart, runtime).result(2)
            finally:
                release.set()
            assert update.result(2) is False
        assert coordinator.operation_response()["operation"] == "restart"
    finally:
        coordinator.close()


def test_stuck_upgrade_probe_returns_and_cannot_schedule_a_late_update(tmp_path, monkeypatch):
    coordinator = self_update.UiUpdateCoordinator(lambda: None)
    entered, release = threading.Event(), threading.Event()

    def stalled_probe(*_args, **_kwargs):
        entered.set()
        assert release.wait(5)
        return "0.3.27", None

    monkeypatch.setattr(self_update, "SHARED_UPGRADE_PROBE_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(self_update, "selected_release", stalled_probe)
    try:
        with pytest.raises(self_update.UpdateCheckError, match="timed out"):
            coordinator.prepare(_Runtime(0))
        assert entered.is_set() and not coordinator.requested
        with pytest.raises(self_update.UpdateCheckError, match="still in progress"):
            coordinator.prepare(_Runtime(0))
        assert coordinator.prepare_restart(_Runtime(0))
    finally:
        release.set()
        coordinator.close()


@pytest.mark.parametrize("installed", [True, False])
def test_isolated_upgrade_does_not_wait_for_active_runners(tmp_path, monkeypatch, installed):
    class DetachedRuntime(_Runtime):
        def strict_restart_active_task_count(self) -> int:
            return 0

    monkeypatch.setattr(update_release, "installation_root", lambda: tmp_path)

    def install(previous_version, *, target_version, install_root):
        assert (previous_version, target_version) == ("0.3.19.1", "0.3.19.2")
        assert not (tmp_path / ".pyruns-update").exists()
        package = install_root / "pyruns"
        package.mkdir()
        (package / "__init__.py").touch()
        metadata = install_root / "pyruns-0.3.19.2.dist-info"
        metadata.mkdir()
        (metadata / "METADATA").write_text("Name: pyruns\nVersion: 0.3.19.2\n", encoding="utf-8")
        return {
            "ok": installed,
            "previous_version": previous_version,
            "installed_version": target_version if installed else previous_version,
            "exit_code": 0 if installed else 1,
        }

    monkeypatch.setattr(self_update, "run_pip_upgrade", install)
    leader = self_update.UiUpdateCoordinator(lambda: None, current_version="0.3.19.1")
    peer = self_update.UiUpdateCoordinator(lambda: None, current_version="0.3.19.1")
    runtime = DetachedRuntime(2)
    try:
        assert leader.prepare(runtime, target_version="0.3.19.2", defer_if_busy=True)
        assert leader.handoff() == {"operation": "upgrade", "target_version": "0.3.19.2"}
        result = self_update.run_isolated_update("0.3.19.1", target_version="0.3.19.2")
        assert result["ok"] is installed
        version, release = update_release.selected_release("0.3.19.1")
        if installed:
            assert version == "0.3.19.2" and release is not None
            assert peer.prepare(runtime, target_version="0.3.19.2")
            assert peer.handoff() == {"operation": "restart", "target_version": version}
        else:
            assert (version, release) == ("0.3.19.1", None)
            assert not list((tmp_path / ".pyruns-releases").iterdir())
        assert not (tmp_path / ".pyruns-update").exists()
    finally:
        peer.close()
        leader.close()


def test_late_shared_update_does_not_replace_newer_or_equivalent_release(tmp_path, monkeypatch):
    monkeypatch.setattr(update_release, "installation_root", lambda: tmp_path)

    def install_into_staging(version):
        staging = update_release.create_release_directory()
        (staging / "pyruns").mkdir()
        (staging / "pyruns" / "__init__.py").touch()
        metadata = staging / f"pyruns-{version}.dist-info"
        metadata.mkdir()
        (metadata / "METADATA").write_text(f"Name: pyruns\nVersion: {version}\n", encoding="utf-8")
        return staging

    older = install_into_staging("0.4.0")
    newer = install_into_staging("0.4.1")
    duplicate = install_into_staging("0.4.1")
    assert update_release.selected_release("0.3.26") == ("0.3.26", None)
    newest = update_release.publish_isolated_release(newer, "0.4.1")
    assert update_release.publish_isolated_release(duplicate, "0.4.1") == newest
    update_release.discard_unpublished_release(duplicate)
    update_release.publish_isolated_release(older, "0.4.0")
    assert update_release.selected_release("0.3.26") == ("0.4.1", newest)


def test_installed_release_marker_requires_verified_files_and_matching_version(tmp_path, monkeypatch):
    monkeypatch.setattr(update_release, "installation_root", lambda: tmp_path)
    root = update_release.create_release_directory()
    marker = root.parent / f"active-{update_release._RUNTIME_TAG}.json"
    marker.write_text(json.dumps({"directory": root.name, "version": "0.4.0"}), encoding="ascii")
    assert update_release.selected_release("0.3.0") == ("0.3.0", None)
    (root / "pyruns").mkdir()
    (root / "pyruns" / "__init__.py").touch()
    metadata = root / "pyruns-0.4.0.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Name: pyruns\nVersion: 0.4.0\n", encoding="ascii")
    assert update_release.selected_release("0.3.0") == ("0.4.0", root)
    for data in ('{"version":', '[]', ' ' * 65537, json.dumps({"directory": root.name, "version": "1.0.0"})):
        marker.write_text(data, encoding="ascii")
        assert update_release.selected_release("0.3.0") == ("0.3.0", None)


def test_failed_version_probe_does_not_prevent_plain_restart(monkeypatch):
    def fail(_fallback):
        raise OSError("temporary storage error")

    monkeypatch.setattr(self_update, "selected_release", fail)
    coordinator = self_update.UiUpdateCoordinator(lambda: None, current_version="0.3.0")
    runtime = _Runtime(0)
    with pytest.raises(self_update.UpdateCheckError, match="temporary storage error"):
        coordinator.prepare(runtime)
    assert coordinator.prepare_restart(runtime)
    assert coordinator.handoff()["operation"] == "restart"


def test_published_release_triggers_one_restart_despite_retired_update_state(tmp_path, monkeypatch):
    state = tmp_path / ".pyruns-update"
    state.mkdir()
    request = state / "request.json"
    request.write_text('{"stage":"updating","request_id":"outdated"}', encoding="ascii")
    before = request.read_bytes()
    monkeypatch.setattr(update_release, "installation_root", lambda: tmp_path)
    monkeypatch.setenv("PYRUNS_UPDATE_STATE_DIR", str(state))
    monkeypatch.setattr(self_update, "INSTALLED_VERSION_CHECK_SECONDS", 0.02)
    shutdown = threading.Event()
    coordinator = self_update.UiUpdateCoordinator(shutdown.set, current_version="0.3.0")
    runtime = _Runtime(0)
    try:
        with coordinator.task_start_guard():
            coordinator.attach(runtime)
            staging = update_release.create_release_directory()
            package = staging / "pyruns"
            package.mkdir()
            (package / "__init__.py").touch()
            metadata = staging / "pyruns-0.4.0.dist-info"
            metadata.mkdir()
            (metadata / "METADATA").write_text("Name: pyruns\nVersion: 0.4.0\n", encoding="ascii")
            assert not shutdown.wait(0.1)
            update_release.publish_isolated_release(staging, "0.4.0")
            deadline = time.monotonic() + 4
            while not coordinator.restart_required and time.monotonic() < deadline:
                time.sleep(0.01)
            assert coordinator.restart_required
            assert not shutdown.is_set()
        assert shutdown.wait(4)
        assert coordinator.handoff() == {"operation": "restart", "target_version": "0.4.0"}
        assert list(state.iterdir()) == [request]
        assert request.read_bytes() == before
    finally:
        coordinator.close()


def test_local_restart_does_not_wait_for_busy_peers(tmp_path, monkeypatch):
    monkeypatch.setattr(self_update, "selected_release", lambda *_: pytest.fail("unexpected disk probe"))
    coordinator = self_update.UiUpdateCoordinator(lambda: None, current_version="0.3.20")
    assert coordinator.prepare_restart(_Runtime(0))
    assert coordinator.handoff() == {"operation": "restart", "target_version": ""}


def test_manual_restart_cannot_take_over_accepted_upgrade(monkeypatch):
    runtime = _Runtime(0)
    coordinator = self_update.UiUpdateCoordinator(lambda: None, current_version="0.3.20")
    monkeypatch.setattr(self_update, "selected_release", lambda fallback: (fallback, None))
    assert coordinator.prepare(runtime, target_version="0.3.21")
    upgrade = coordinator.operation_response()

    with pytest.raises(self_update.UpdateCheckError, match="update is already in progress"):
        coordinator.prepare_restart(runtime)

    assert coordinator.operation_response() == upgrade
    assert coordinator.handoff()["operation"] == "upgrade"


def test_local_restart_can_retry_without_a_confirmed_version(monkeypatch):
    runtime = _Runtime(1)
    shutdowns = []
    coordinator = self_update.UiUpdateCoordinator(
        lambda: shutdowns.append(True), current_version="0.3.20",
    )
    monkeypatch.setattr(coordinator, "_start_retry_monitor", lambda: None)
    monkeypatch.setattr(
        coordinator, "refresh_installed_version", lambda **_kwargs: pytest.fail("restart must not probe before handoff"),
    )
    monkeypatch.setattr(self_update, "SCHEDULED_OPERATION_RETRY_SECONDS", 0)

    assert not coordinator.prepare_restart(runtime, defer_if_busy=True)
    state, scheduled = coordinator.operation_status()
    assert state == "waiting"
    assert scheduled is not None and scheduled["target_version"] == ""
    runtime.active_count = 0
    coordinator._retry_scheduled_operation()

    assert shutdowns == [True]
    assert coordinator.handoff()["target_version"] == ""


@pytest.mark.parametrize("visible", ["0.3.20", "0.3.21"])
def test_plain_restart_resolves_and_launches_the_visible_version(tmp_path, monkeypatch, visible):
    probes, replacements = [], []
    release = tmp_path / "release" if visible == "0.3.21" else None

    def select_release(fallback):
        probes.append(fallback)
        return visible, release

    monkeypatch.setattr(self_update, "selected_release", select_release)
    monkeypatch.setattr(self_update, "_replace_current_process", lambda *args: replacements.append(args))
    monkeypatch.setattr(self_update, "run_pip_upgrade", lambda *_args: pytest.fail("restart must not install packages"))

    self_update.restart_ui_after_handoff(
        port=8123, token="private-token", previous_version="0.3.20", installed_version="",
    )

    assert probes == ["0.3.20"]
    [(command, environment)] = replacements
    assert command == self_update.module_command("pyruns.web.app", "--port", "8123", "--no-browser", release=release)
    assert environment[self_update.UI_TOKEN_ENV] == "private-token"
    assert json.loads(environment[self_update.UI_UPDATE_RESULT_ENV]) == {
        "ok": True, "previous_version": "0.3.20", "installed_version": visible, "exit_code": 0, "operation": "restart",
    }


def test_windows_release_launcher_leaves_interrupt_cleanup_to_cli(tmp_path, monkeypatch):
    from pyruns.utils import terminal_capture

    waits = []

    class Child:
        def wait(self, timeout=None):
            waits.append(timeout)
            if timeout is None:
                raise KeyboardInterrupt
            return 130

    monkeypatch.setattr(update_release, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(terminal_capture, "_windows_console_available", lambda: True)
    def launch(_command, **kwargs):
        assert kwargs == {"stdin": sys.stdin, "stdout": sys.stdout, "stderr": sys.stderr}
        return Child()

    monkeypatch.setattr(update_release.subprocess, "Popen", launch)
    assert update_release.launch_cli_release(tmp_path, "pyr", ["run", "training"]) == 130
    assert waits == [None, 30]


class _PyPIResponse:
    def __init__(self, payload: bytes, *, content_length: int | None = None) -> None:
        self.payload = payload
        self.headers = {}
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, limit: int) -> bytes:
        return self.payload[:limit]


@pytest.mark.parametrize("visible", ["0.4.0", "0.4.1", "0.3.0"])
def test_restart_checks_local_version_again_after_handoff(monkeypatch, visible):
    versions = iter(["0.3.0", visible])
    monkeypatch.setattr(self_update, "selected_release", lambda _: (next(versions), None))
    monkeypatch.setattr(self_update.time, "sleep", lambda _: None)
    ticks = iter([0.0, 1.0, 70.0])
    monkeypatch.setattr(self_update.time, "monotonic", lambda: next(ticks))
    results = []
    monkeypatch.setattr(self_update, "relaunch_ui", lambda **kwargs: results.append(kwargs["result"]))
    self_update.restart_ui_after_handoff(port=8123, token="token", previous_version="0.3.0", installed_version="0.4.0")
    [result] = results
    assert result["installed_version"] == visible
    assert result["ok"] is (visible != "0.3.0")
    assert result["exit_code"] == (124 if visible == "0.3.0" else 0)


@pytest.mark.parametrize("staged", [True, False])
def test_updater_reuses_release_that_becomes_visible_after_admission(tmp_path, monkeypatch, staged):
    release = tmp_path / "release" if staged else None
    monkeypatch.setattr(self_update, "selected_release", lambda _fallback: ("0.3.21", release))
    monkeypatch.setattr(self_update, "create_release_directory", lambda: pytest.fail("no staging directory needed"))
    monkeypatch.setattr(self_update, "run_pip_upgrade", lambda *_a, **_kw: pytest.fail("release is already on disk"))
    result = self_update.run_isolated_update("0.3.20", target_version="0.3.21")
    assert result["ok"] and result["installed_version"] == "0.3.21"


def test_update_coordinator_requires_idle_runtime_and_gates_new_starts():
    shutdowns = []
    active = self_update.UiUpdateCoordinator(lambda: shutdowns.append("active"))

    with pytest.raises(self_update.ActiveTasksError, match="2 queued or running tasks"):
        active.prepare(_Runtime(2))
    assert active.requested is False
    with active.task_start_guard():
        pass

    idle = self_update.UiUpdateCoordinator(lambda: shutdowns.append("idle"))
    idle.prepare(_Runtime(0))

    assert idle.requested is True
    assert idle.state == "restarting"
    with pytest.raises(self_update.UpdateInProgressError, match="new tasks are disabled"):
        with idle.task_start_guard():
            pass
    idle.trigger_shutdown()
    assert shutdowns == ["idle"]


def test_update_coordinator_fails_closed_when_idle_check_fails():
    class BrokenRuntime:
        def active_task_count(self):
            raise OSError("disk unavailable")

    coordinator = self_update.UiUpdateCoordinator(lambda: None)

    with pytest.raises(self_update.UpdateCheckError, match="disk unavailable"):
        coordinator.prepare(BrokenRuntime())
    assert coordinator.requested is False


def test_update_coordinator_uses_strict_runtime_count_before_upgrade():
    class Runtime:
        def active_task_count(self):
            return 0

        def strict_active_task_count(self):
            return 2

    coordinator = self_update.UiUpdateCoordinator(lambda: None)

    with pytest.raises(self_update.ActiveTasksError, match="2 queued or running tasks"):
        coordinator.prepare(Runtime())

    assert coordinator.requested is False


def test_update_coordinator_uses_strict_runtime_count_before_shutdown():
    shutdowns: list[str] = []

    class Runtime:
        def active_task_count(self):
            return 0

        def strict_active_task_count(self):
            return 1

    coordinator = self_update.UiUpdateCoordinator(lambda: shutdowns.append("shutdown"))
    with pytest.raises(self_update.ActiveTasksError):
        coordinator.prepare_restart(Runtime())
    assert shutdowns == []


@pytest.mark.parametrize("operation", ["upgrade", "restart"])
def test_scheduled_operation_uses_the_release_visible_at_handoff(monkeypatch, operation):
    installed = "0.4.0" if operation == "restart" else "0.3.0"
    runtime = _Runtime(1)
    shutdowns = []
    coordinator = self_update.UiUpdateCoordinator(lambda: shutdowns.append(True), current_version="0.3.0")
    monkeypatch.setattr(self_update, "selected_release", lambda _fallback: (installed, None))
    monkeypatch.setattr(coordinator, "_start_retry_monitor", lambda: None)
    monkeypatch.setattr(self_update, "SCHEDULED_OPERATION_RETRY_SECONDS", 0)

    if operation == "restart":
        assert not coordinator.prepare_restart(runtime, defer_if_busy=True)
    else:
        assert not coordinator.prepare(runtime, target_version="0.4.0", defer_if_busy=True)
    installed = "0.5.0"
    runtime.active_count = 0
    coordinator._retry_scheduled_operation()

    state, scheduled = coordinator.operation_status()
    assert state == "restarting" and scheduled is None
    assert shutdowns == [True]
    assert coordinator.handoff()["target_version"] == ("0.5.0" if operation == "upgrade" else "")


def test_update_coordinator_rejects_invalid_or_older_target_versions():
    coordinator = self_update.UiUpdateCoordinator(
        lambda: None,
        current_version="0.3.0",
    )

    with pytest.raises(self_update.UpdateCheckError, match="invalid"):
        coordinator.prepare(_Runtime(0), target_version="not-a-version")
    with pytest.raises(self_update.UpdateCheckError, match="not newer"):
        coordinator.prepare(_Runtime(0), target_version="0.2.0")

    assert coordinator.requested is False


def test_restart_retry_does_not_wait_for_stalled_version_scan(monkeypatch):
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()

    def read_version(fallback):
        entered.set()
        assert release.wait(5)
        return fallback, None

    monkeypatch.setattr(self_update, "selected_release", read_version)
    monkeypatch.setattr(self_update, "SCHEDULED_OPERATION_RETRY_SECONDS", 0.02)
    coordinator = self_update.UiUpdateCoordinator(stopped.set, current_version="0.3.0")
    runtime = _Runtime(1)
    coordinator.attach(runtime)
    try:
        assert entered.wait(2)
        assert not coordinator.prepare_restart(runtime, defer_if_busy=True)
        runtime.active_count = 0
        assert stopped.wait(2)
        assert not release.is_set()
    finally:
        release.set()
        coordinator.close()


def test_late_version_probe_after_close_cannot_request_shutdown(monkeypatch, tmp_path):
    coordinator = self_update.UiUpdateCoordinator(lambda: pytest.fail("late shutdown"), current_version="0.3.0")

    def close_during_probe(_fallback):
        coordinator.close()
        return "0.4.0", tmp_path

    monkeypatch.setattr(self_update, "selected_release", close_during_probe)
    coordinator._runtime = _Runtime(0)
    coordinator._check_published_release()
    assert not coordinator.requested


def test_external_install_version_change_waits_for_manual_restart(tmp_path, monkeypatch):
    shutdowns: list[str] = []
    coordinator = self_update.UiUpdateCoordinator(lambda: shutdowns.append("shutdown"), current_version="0.3.0")
    monkeypatch.setattr(self_update, "selected_release", lambda _: ("0.4.0", None))
    try:
        coordinator._check_published_release()

        assert coordinator.requested is False
        assert coordinator.restart_required is True
        assert coordinator.installed_version == "0.4.0"
        assert coordinator.state == "restart_required"
        assert shutdowns == []

        assert coordinator.prepare_restart(_Runtime(0)) is True
        coordinator.trigger_shutdown()

        assert coordinator.requested is True
        assert shutdowns == ["shutdown"]
        handoff = coordinator.handoff()
        assert handoff["operation"] == "restart"
        assert handoff["target_version"] == ""
    finally:
        coordinator.close()


def test_published_release_waits_for_tasks_bound_to_the_current_ui(tmp_path, monkeypatch):
    shutdowns = []
    coordinator = self_update.UiUpdateCoordinator(lambda: shutdowns.append(True), current_version="0.3.0")
    runtime = _Runtime(1)
    coordinator._runtime = runtime
    monkeypatch.setattr(self_update, "selected_release", lambda _: ("0.4.0", tmp_path))
    coordinator._check_published_release()
    assert coordinator.state == "restart_required"
    assert shutdowns == []
    runtime.active_count = 0
    coordinator._check_published_release()
    coordinator._check_published_release()
    assert shutdowns == [True]
    assert coordinator.handoff() == {"operation": "restart", "target_version": "0.4.0"}


@pytest.mark.parametrize(
    ("current_version", "latest_version", "update_available"),
    [
        ("0.3.0", "0.4.0", True),
        ("0.3.0", "0.3.0", False),
        ("0.4.0.dev1", "0.3.0", False),
    ],
)
def test_check_latest_version_uses_pypi_and_pep440(
    monkeypatch,
    current_version,
    latest_version,
    update_available,
):
    observed = {}

    def fake_urlopen(request, *, timeout):
        observed["request"] = request
        observed["timeout"] = timeout
        payload = json.dumps({"info": {"version": latest_version}}).encode("utf-8")
        return _PyPIResponse(payload, content_length=len(payload))

    monkeypatch.setattr(self_update.urllib.request, "urlopen", fake_urlopen)

    assert self_update.check_latest_version(current_version) == {
        "current_version": current_version,
        "latest_version": latest_version,
        "update_available": update_available,
    }
    assert observed["request"].full_url == self_update.PYPI_PROJECT_JSON_URL
    assert observed["request"].get_header("User-agent").startswith("pyruns/")
    assert observed["timeout"] == self_update.PYPI_CHECK_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "error",
    [
        self_update.urllib.error.URLError("offline"),
        http.client.IncompleteRead(b'{"info":'),
        http.client.BadStatusLine("truncated status"),
    ],
)
def test_check_latest_version_handles_network_failures(monkeypatch, error):
    def offline(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(self_update.urllib.request, "urlopen", offline)
    with pytest.raises(self_update.LatestVersionCheckError, match="check PyPI"):
        self_update.check_latest_version("0.3.0")


def test_check_latest_version_handles_invalid_responses(monkeypatch):
    monkeypatch.setattr(
        self_update.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: _PyPIResponse(b'{"info": {"version": "invalid version"}}'),
    )
    with pytest.raises(self_update.LatestVersionCheckError, match="invalid"):
        self_update.check_latest_version("0.3.0")

    monkeypatch.setattr(
        self_update.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: _PyPIResponse(
            b"{}",
            content_length=self_update.PYPI_MAX_RESPONSE_BYTES + 1,
        ),
    )
    with pytest.raises(self_update.LatestVersionCheckError, match="large"):
        self_update.check_latest_version("0.3.0")


@pytest.fixture
def staged_ui(tmp_path):
    static = tmp_path / "pyruns" / "web" / "static"
    static.mkdir(parents=True)
    (static / "index.html").touch()
    return tmp_path


@pytest.mark.parametrize("hidden_flags", [{}, {"creationflags": 0x08000000}])
def test_run_pip_upgrade_uses_current_interpreter(staged_ui, monkeypatch, hidden_flags):
    calls = []
    monkeypatch.setattr(self_update, "hidden_subprocess_kwargs", lambda: hidden_flags)
    # A coarse clock can return the same tick before pip starts.
    monkeypatch.setattr(self_update.time, "monotonic", lambda: 212.2)

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        if "pip" in command:
            return SimpleNamespace(returncode=0, stdout="")
        return SimpleNamespace(returncode=0, stdout="0.4.0\n")

    monkeypatch.setattr(self_update.subprocess, "run", fake_run)

    result = self_update.run_pip_upgrade("0.3.0", target_version="0.4.0", install_root=staged_ui)

    assert calls[0][0] == [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--target",
        str(staged_ui),
        "--ignore-installed",
        "--no-input",
        "--disable-pip-version-check",
        "pyruns>=0.4.0",
    ]
    assert calls[0][1]["stderr"].closed
    assert calls[0][1]["timeout"] == self_update.PIP_UPGRADE_TIMEOUT_SECONDS
    assert {key: value for key, value in calls[0][1].items() if key not in {"stderr", "timeout"}} == {
        "check": False,
        "env": {**os.environ, "PIP_USER": "0"},
        **hidden_flags,
    }
    assert result == {
        "ok": True,
        "previous_version": "0.3.0",
        "installed_version": "0.4.0",
        "exit_code": 0,
    }


@pytest.mark.parametrize("installed_version", ["0.3.0", "0.3.1"])
def test_run_pip_upgrade_requires_confirmed_target(staged_ui, monkeypatch, installed_version):
    def fake_run(command, **_kwargs):
        if "pip" in command:
            return SimpleNamespace(returncode=0, stdout="")
        return SimpleNamespace(returncode=0, stdout=f"{installed_version}\n")

    monkeypatch.setattr(self_update.subprocess, "run", fake_run)

    result = self_update.run_pip_upgrade("0.3.0", target_version="0.4.0", install_root=staged_ui)

    assert result == {
        "ok": False,
        "previous_version": "0.3.0",
        "installed_version": installed_version,
        "exit_code": 0,
    }


def test_run_pip_upgrade_failure_keeps_relaunch_result(tmp_path, monkeypatch):
    def fake_run(command, **_kwargs):
        if "pip" in command:
            raise OSError("offline")
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(self_update.subprocess, "run", fake_run)

    result = self_update.run_pip_upgrade("0.3.0", target_version="0.4.0", install_root=tmp_path)

    assert result == {
        "ok": False,
        "previous_version": "0.3.0",
        "installed_version": "0.3.0",
        "exit_code": 1,
        "error": "Could not start pip: offline",
    }


def test_run_pip_upgrade_timeout_keeps_relaunch_result(tmp_path, monkeypatch):
    def fake_run(command, **_kwargs):
        if "pip" in command:
            raise subprocess.TimeoutExpired(command, self_update.PIP_UPGRADE_TIMEOUT_SECONDS)
        return SimpleNamespace(returncode=0, stdout="0.3.0\n")

    monkeypatch.setattr(self_update.subprocess, "run", fake_run)

    result = self_update.run_pip_upgrade("0.3.0", target_version="0.4.0", install_root=tmp_path)

    assert result == {
        "ok": False,
        "previous_version": "0.3.0",
        "installed_version": "0.3.0",
        "exit_code": 124,
        "error": "pip did not finish within 300 seconds.",
    }


def test_pip_failure_details_survive_restart_result(tmp_path, monkeypatch):
    detail = "ERROR: No matching distribution found for pyruns==0.4.0"

    def fake_run(command, **kwargs):
        if "pip" in command:
            message = f"ERROR: No matching distribution found for {command[-1]}"
            kwargs["stderr"].write(("warning\n" * 300 + message).encode())
            return SimpleNamespace(returncode=1)
        return SimpleNamespace(returncode=0, stdout="0.3.0\n")

    monkeypatch.setattr(self_update.subprocess, "run", fake_run)
    result = self_update.run_pip_upgrade("0.3.0", target_version="0.4.0", install_root=tmp_path)
    assert result["ok"] is False and result["installed_version"] == "0.3.0"
    assert len(result["error"]) <= 1024
    assert "Could not fetch the Pyruns 0.4.0 wheel from PyPI" in result["error"]
    assert result["error"].endswith(detail)
    monkeypatch.setenv(self_update.UI_UPDATE_RESULT_ENV, json.dumps(result))
    assert self_update.read_update_result() == result


@pytest.mark.parametrize("dependency_available", [True, False])
def test_stale_mirror_fetches_only_the_confirmed_pyruns_wheel(tmp_path, monkeypatch, dependency_available):
    commands = []
    timeouts = []
    wheel = None
    staging = tmp_path / "release"
    monkeypatch.setenv("PIP_INDEX_URL", "https://mirror.example/simple")
    monkeypatch.setattr(self_update, "_query_staged_version", lambda root: "0.3.22.1" if root == staging else "")

    def pip(command, *, stderr, env, timeout, **_kwargs):
        nonlocal wheel
        commands.append(command)
        timeouts.append(timeout)
        assert env["PIP_INDEX_URL"] == "https://mirror.example/simple"
        assert env["PIP_USER"] == "0"
        if len(commands) == 1:
            stderr.write(b"ERROR: No matching distribution found for pyruns>=0.3.22.1\n")
            return SimpleNamespace(returncode=1)
        if "download" in command:
            assert command[command.index("--index-url") + 1] == "https://pypi.org/simple"
            assert "--no-deps" in command and "--only-binary=:all:" in command
            assert command[-1] == "pyruns==0.3.22.1"
            wheel = Path(command[command.index("--dest") + 1]) / "pyruns-0.3.22.1-py3-none-any.whl"
            wheel.touch()
        else:
            assert wheel is not None and wheel.is_file()
            assert command == [*commands[0][:-1], str(wheel)]
            assert "--index-url" not in command and "--extra-index-url" not in command
            if not dependency_available:
                stderr.write(b"ERROR: No matching distribution found for private-dependency>=2\n")
                return SimpleNamespace(returncode=1)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(self_update.subprocess, "run", pip)
    result = self_update.run_pip_upgrade("0.3.22", target_version="0.3.22.1", install_root=staging)
    if dependency_available:
        assert result["ok"] and result["installed_version"] == "0.3.22.1"
    else:
        assert not result["ok"] and result["installed_version"] == "0.3.22"
        assert result["error"].endswith("private-dependency>=2")
    assert len(commands) == 3 and wheel is not None and not wheel.parent.exists()
    assert 0 < timeouts[2] <= timeouts[1] <= timeouts[0] <= self_update.PIP_UPGRADE_TIMEOUT_SECONDS


@pytest.mark.parametrize("missing", ["private-dependency>=2", "pyruns-extra", "pyruns>=0.3.22.10"])
def test_dependency_or_different_requirement_failure_keeps_configured_sources(tmp_path, monkeypatch, missing):
    def pip(command, *, stderr, **_kwargs):
        assert command[3] == "install" and command[-1] == "pyruns>=0.3.22.1"
        stderr.write(f"ERROR: No matching distribution found for {missing}\n".encode())
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(self_update.subprocess, "run", pip)
    result = self_update.run_pip_upgrade("0.3.22", target_version="0.3.22.1", install_root=tmp_path)
    assert not result["ok"] and result["error"].endswith(missing)


def test_process_replacements_keep_token_out_of_command_line(monkeypatch):
    target_version = __version__
    executions = []
    monkeypatch.setattr(self_update, "_WINDOWS_PROCESS_REPLACEMENT", False)
    # Exercise the execve path even if an earlier SDK test started its writer thread.
    monkeypatch.setattr(self_update.threading, "active_count", lambda: 1)
    monkeypatch.setenv("PYRUNS_UI_SESSION_STATE", "session-state.json")
    monkeypatch.setenv("PYRUNS_UI_SESSION_SCOPE", "original-session-scope")

    def fake_execve(executable, command, environment):
        executions.append((executable, command, environment))

    monkeypatch.setattr(self_update.os, "execve", fake_execve)
    monkeypatch.setattr(self_update.sys, "executable", "python-test")

    self_update.replace_process_with_updater(
        port=8123,
        token="private-token",
        previous_version="0.3.0",
        target_version=target_version,
    )
    result = {
        "ok": True,
        "previous_version": "0.3.0",
        "installed_version": target_version,
        "exit_code": 0,
    }
    self_update.relaunch_ui(port=8123, token="private-token", result=result)

    updater_exec = executions[0]
    assert updater_exec[0] == "python-test"
    assert updater_exec[1] == [
        "python-test",
        "-m",
        "pyruns.web.self_update",
        "--port",
        "8123",
        "--previous-version",
        "0.3.0",
        "--target-version",
        target_version,
    ]
    assert "private-token" not in updater_exec[1]
    assert updater_exec[2][self_update.UI_TOKEN_ENV] == "private-token"
    assert updater_exec[2]["PYRUNS_UI_SESSION_STATE"] == "session-state.json"
    assert updater_exec[2]["PYRUNS_UI_SESSION_SCOPE"] == "original-session-scope"

    server_exec = executions[1]
    assert server_exec[1] == [
        "python-test",
        "-m",
        "pyruns.web.app",
        "--port",
        "8123",
        "--no-browser",
    ]
    assert server_exec[2][self_update.UI_PRODUCTION_RESTART_ENV] == "1"
    assert server_exec[2][self_update.UI_TOKEN_ENV] == "private-token"
    assert server_exec[2]["PYRUNS_UI_SESSION_STATE"] == "session-state.json"
    assert server_exec[2]["PYRUNS_UI_SESSION_SCOPE"] == "original-session-scope"
    assert json.loads(server_exec[2][self_update.UI_UPDATE_RESULT_ENV]) == result


def test_windows_process_replacement_waits_for_hidden_child(monkeypatch):
    calls = []
    hidden_flags = {"creationflags": 0x08000000}
    monkeypatch.setattr(self_update, "hidden_subprocess_kwargs", lambda: hidden_flags)
    monkeypatch.setattr(self_update, "_WINDOWS_PROCESS_REPLACEMENT", True)
    monkeypatch.setattr(
        self_update.subprocess,
        "call",
        lambda command, **kwargs: calls.append((command, kwargs)) or 7,
    )

    with pytest.raises(SystemExit) as raised:
        self_update._replace_current_process(
            ["python-test", "-m", "pyruns.web.self_update"],
            {"PYRUNS_TEST": "1"},
        )

    assert raised.value.code == 7
    assert calls == [
        (
            ["python-test", "-m", "pyruns.web.self_update"],
            {
                "env": {"PYRUNS_TEST": "1"},
                "stdin": sys.stdin,
                "stdout": sys.stdout,
                "stderr": sys.stderr,
                **hidden_flags,
            },
        )
    ]


@pytest.mark.skipif(os.name == "nt", reason="POSIX service restart")
@pytest.mark.parametrize("thread_name", [
    "pyruns-update-monitor", "pyruns-update-retirement", "pyruns-upgrade-probe", "pyruns-stop", "AnyIO worker thread",
])
def test_restart_launches_replacement_while_disk_io_is_stuck(tmp_path, thread_name):
    release = threading.Event()
    stuck = threading.Thread(target=release.wait, name=thread_name, daemon=True)
    stuck.start()
    marker = tmp_path / "restarted"
    try:
        with pytest.raises(SystemExit) as exit_status:
            self_update._replace_current_process(
                [sys.executable, "-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()", str(marker)],
                os.environ.copy(),
            )
        assert exit_status.value.code == 0 and marker.exists() and stuck.is_alive()
    finally:
        release.set()
        stuck.join(2)


def test_windows_update_processes_hide_console_windows(staged_ui, monkeypatch):
    hidden_flags = {"creationflags": 0x08000000}
    monkeypatch.setattr(self_update, "hidden_subprocess_kwargs", lambda: hidden_flags)
    monkeypatch.setattr(self_update, "_WINDOWS_PROCESS_REPLACEMENT", True)

    replacement_calls = []
    monkeypatch.setattr(
        self_update.subprocess,
        "call",
        lambda command, **kwargs: replacement_calls.append((command, kwargs)) or 0,
    )
    with pytest.raises(SystemExit) as raised:
        self_update._replace_current_process(
            ["python-test", "-m", "pyruns.web.self_update"],
            {"PYRUNS_TEST": "1"},
        )
    assert raised.value.code == 0
    assert replacement_calls[0][1]["creationflags"] == hidden_flags["creationflags"]

    run_calls = []

    def fake_run(command, **kwargs):
        run_calls.append((command, kwargs))
        if "pip" in command:
            return SimpleNamespace(returncode=0, stdout="")
        return SimpleNamespace(returncode=0, stdout="0.4.0\n")

    monkeypatch.setattr(self_update.subprocess, "run", fake_run)
    assert self_update.run_pip_upgrade("0.3.0", target_version="0.4.0", install_root=staged_ui)["ok"] is True
    assert len(run_calls) == 2
    assert all(
        call_kwargs["creationflags"] == hidden_flags["creationflags"]
        for _command, call_kwargs in run_calls
    )


def test_updater_main_removes_token_before_pip_and_relaunches(monkeypatch):
    observed = {}
    monkeypatch.setenv(self_update.UI_TOKEN_ENV, "private-token")

    def fake_upgrade(previous_version, *, target_version=""):
        observed["pip_token"] = os.environ.get(self_update.UI_TOKEN_ENV)
        observed["previous_version"] = previous_version
        observed["target_version"] = target_version
        return {
            "ok": True,
            "previous_version": previous_version,
            "installed_version": "0.4.0",
            "exit_code": 0,
        }

    def fake_relaunch(**kwargs):
        observed["relaunch"] = kwargs

    monkeypatch.setattr(self_update, "run_isolated_update", fake_upgrade)
    monkeypatch.setattr(self_update, "relaunch_ui", fake_relaunch)

    assert self_update.main(
        [
            "--port",
            "8123",
            "--previous-version",
            "0.3.0",
            "--target-version",
            "0.4.0",
        ]
    ) == 1
    assert observed["pip_token"] is None
    assert observed["previous_version"] == "0.3.0"
    assert observed["target_version"] == "0.4.0"
    assert observed["relaunch"]["port"] == 8123
    assert observed["relaunch"]["token"] == "private-token"


@pytest.mark.parametrize("removed", ["--wait", "--request-id", "--instance-id", "--state-dir", "--restart-only", "--installed-version"])
def test_retired_updater_flags_cannot_trigger_an_install(monkeypatch, removed):
    monkeypatch.setattr(self_update, "run_isolated_update", lambda *_a, **_kw: pytest.fail("unexpected install"))
    args = ["--port", "8123", "--previous-version", "0.3.0", removed]
    if removed not in {"--wait", "--restart-only"}:
        args.append("ignored")
    with pytest.raises(SystemExit) as error:
        self_update.main(args)
    assert error.value.code == 2


def test_updater_recovers_from_failed_staging(monkeypatch):
    results = []
    monkeypatch.setattr(self_update, "selected_release", lambda fallback: (fallback, None))

    def fail():
        raise OSError("read-only installation")

    monkeypatch.setattr(self_update, "create_release_directory", fail)
    monkeypatch.setattr(self_update, "relaunch_ui", lambda **kwargs: results.append(kwargs["result"]))
    self_update.main(["--port", "8123", "--previous-version", "0.3.0", "--target-version", "0.4.0"])
    [result] = results
    assert not result["ok"]
    assert result["installed_version"] == "0.3.0"
    assert "read-only installation" in result["error"]


def test_read_update_result_rejects_invalid_payload(monkeypatch):
    monkeypatch.setenv(self_update.UI_UPDATE_RESULT_ENV, "not-json")
    assert self_update.read_update_result() is None

    monkeypatch.setenv(
        self_update.UI_UPDATE_RESULT_ENV,
        json.dumps({"ok": False, "exit_code": "not-an-integer"}),
    )
    assert self_update.read_update_result() is None

    monkeypatch.setenv(
        self_update.UI_UPDATE_RESULT_ENV,
        json.dumps({"ok": False, "previous_version": "0.3.0", "installed_version": "0.3.0", "exit_code": 1}),
    )
    assert self_update.read_update_result() == {
        "ok": False,
        "previous_version": "0.3.0",
        "installed_version": "0.3.0",
        "exit_code": 1,
    }


def test_successful_update_result_requires_the_running_version_to_match(monkeypatch):
    result = {"ok": True, "previous_version": "0.3.0", "installed_version": "0.4.0", "exit_code": 0}
    monkeypatch.setenv(self_update.UI_UPDATE_RESULT_ENV, json.dumps(result))
    assert self_update.read_update_result(running_version="0.4.0") == result

    stale = self_update.read_update_result(running_version="0.3.0")
    assert stale["ok"] is False and stale["installed_version"] == "0.3.0"
    assert "started Pyruns 0.3.0" in stale["error"]
