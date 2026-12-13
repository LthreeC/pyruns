from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from pyruns.web import session_recovery
from pyruns.web.session_recovery import SessionRecovery


def test_session_recovery_reuses_one_persistent_cookie_across_restarts(tmp_path):
    path = tmp_path / "session.json"
    first = SessionRecovery(str(path), scope="workspace-a", token="first")
    session_token = first.cookie_token
    second = SessionRecovery(str(path), scope="workspace-a", token="second")
    third = SessionRecovery(str(path), scope="workspace-a", token="third")

    assert first.accepts("first")
    assert not first.accepts("second")
    assert second.accepts("second")
    assert second.accepts(session_token)
    assert third.accepts(session_token)
    assert second.cookie_token == session_token
    assert third.cookie_token == session_token
    assert not second.accepts("first")
    assert not second.accepts("forged")


def test_session_recovery_does_not_cross_workspace_scopes(tmp_path):
    path = tmp_path / "session.json"
    SessionRecovery(str(path), scope="workspace-a", token="first")
    second = SessionRecovery(str(path), scope="workspace-b", token="second")

    assert second.accepts("second")
    assert not second.accepts("first")


def test_session_recovery_only_reuses_the_current_cookie_without_rewriting_state(tmp_path, monkeypatch):
    path = tmp_path / "session.json"
    previous = SessionRecovery(str(path), scope="workspace", token="first")
    payload = json.loads(path.read_text(encoding="ascii"))
    assert set(payload) == {"schema", "scope", "session_token"}
    payload["legacy_digests"] = [session_recovery._digest("retired")]
    path.write_text(json.dumps(payload), encoding="ascii")
    monkeypatch.setattr(session_recovery, "_atomic_write", lambda *_: pytest.fail("unnecessary rewrite"))

    restarted = SessionRecovery(str(path), scope="workspace", token="next")
    assert restarted.accepts(previous.cookie_token)
    assert restarted.accepts("next")
    assert not restarted.accepts("first")
    assert not restarted.accepts("retired")


def test_default_session_state_path_ignores_the_old_temp_record(monkeypatch, tmp_path):
    home = tmp_path / "home"
    temp_root = tmp_path / "temp"
    monkeypatch.setattr(session_recovery.Path, "home", classmethod(lambda _cls: home))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp_root))
    monkeypatch.delenv(session_recovery.SESSION_STATE_DIR_ENV, raising=False)

    target = Path(
        session_recovery.default_session_state_path(
            port=8123,
            workspace=str(tmp_path / "workspace"),
        )
    )
    legacy = temp_root / "pyruns-session" / target.name
    legacy_session = SessionRecovery(str(legacy), scope="scope", token="bootstrap")

    monkeypatch.setattr(tempfile, "gettempdir", lambda: pytest.fail("unnecessary temp lookup"))
    assert session_recovery.default_session_state_path(port=8123, workspace=str(tmp_path / "workspace")) == str(target)
    assert target.parent == home / ".pyruns" / "sessions"
    assert not target.exists()
    restored = SessionRecovery(str(target), scope="scope", token="next")
    assert not restored.accepts(legacy_session.cookie_token)
    assert legacy.is_file()


def test_default_session_state_path_honors_an_isolated_state_directory(monkeypatch, tmp_path):
    state_root = tmp_path / "isolated-sessions"
    monkeypatch.setenv(session_recovery.SESSION_STATE_DIR_ENV, str(state_root))

    path = Path(
        session_recovery.default_session_state_path(
            port=8123,
            workspace=str(tmp_path / "workspace"),
        )
    )

    assert path.parent == state_root
    assert path.suffix == ".json"


def test_session_recovery_disables_itself_when_state_storage_is_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "pyruns.web.session_recovery._atomic_write",
        Mock(side_effect=PermissionError("read-only")),
    )

    recovery = SessionRecovery(str(tmp_path / "session.json"), scope="workspace", token="token")

    assert recovery.available is False
    assert recovery.cookie_token == ""
    assert recovery.accepts("token") is False


def test_session_recovery_ignores_an_invalid_state_path(tmp_path):
    invalid_path = str(tmp_path / "state") + "\x00invalid"

    recovery = SessionRecovery(invalid_path, scope="workspace", token="token")

    assert recovery.available is False
    assert recovery.accepts("token") is False


@pytest.mark.parametrize("schema", [[], {}, True, 1, 1.0, 2.0, "2", None, 99])
def test_session_recovery_replaces_an_invalid_schema_without_accepting_old_tokens(tmp_path, schema):
    path = tmp_path / "session.json"
    old_cookie = "old-browser-cookie-that-must-not-be-reused"
    old_token = "old-bootstrap-token"
    path.write_text(
        json.dumps(
            {
                "schema": schema,
                "scope": session_recovery._digest("workspace"),
                "active": session_recovery._digest(old_token),
                "session_token": old_cookie,
                "legacy_digests": [session_recovery._digest(old_token)],
            }
        ),
        encoding="ascii",
    )

    recovery = SessionRecovery(str(path), scope="workspace", token="current")

    assert recovery.available is True
    assert recovery.accepts("current") is True
    assert recovery.cookie_token != old_cookie
    assert recovery.accepts(old_cookie) is False
    assert recovery.accepts(old_token) is False
    assert json.loads(path.read_text(encoding="ascii"))["schema"] == session_recovery.SESSION_STATE_SCHEMA
