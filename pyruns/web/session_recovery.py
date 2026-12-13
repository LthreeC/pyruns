"""Persistent local browser sessions across UI process restarts."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import socket
import tempfile
from pathlib import Path
from typing import Any


SESSION_STATE_ENV = "PYRUNS_UI_SESSION_STATE"
SESSION_SCOPE_ENV = "PYRUNS_UI_SESSION_SCOPE"
SESSION_STATE_DIR_ENV = "PYRUNS_UI_SESSION_STATE_DIR"
SESSION_COOKIE_MAX_AGE_SECONDS = 400 * 24 * 60 * 60
SESSION_STATE_MAX_BYTES = 8 * 1024
SESSION_STATE_SCHEMA = 2


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def session_scope(*, cookie_nonce: str, workspace: str = "") -> str:
    """Return the host/port/workspace scope bound into one recovery record."""

    host = socket.gethostname().strip().lower() or "unknown"
    workspace_path = os.path.normcase(os.path.abspath(str(workspace or "")))
    return f"{host}\n{str(cookie_nonce)}\n{workspace_path}"


def default_session_state_path(*, port: int, workspace: str = "") -> str:
    """Return the persistent user-local state path for this UI."""

    try:
        user_root = os.path.normcase(os.path.abspath(str(Path.home())))
    except (OSError, RuntimeError):
        user_root = os.path.normcase(os.path.abspath(tempfile.gettempdir()))
    scope = session_scope(cookie_nonce=f"{int(port):032x}", workspace=workspace)
    filename = _digest(f"{user_root}\n{scope}")[:32] + ".json"
    configured_root = str(os.getenv(SESSION_STATE_DIR_ENV, "") or "").strip()
    persistent_root = (
        Path(os.path.abspath(os.path.expanduser(os.path.expandvars(configured_root))))
        if configured_root
        else Path(user_root) / ".pyruns" / "sessions"
    )
    return str(persistent_root / filename)


def _read_state(path: str) -> dict[str, Any] | None:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(SESSION_STATE_MAX_BYTES + 1)
    except (OSError, ValueError):
        return None
    if len(raw) > SESSION_STATE_MAX_BYTES:
        return None
    try:
        payload = json.loads(raw.decode("ascii"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if (
        not isinstance(payload, dict)
        or type(payload.get("schema")) is not int
        or payload["schema"] != SESSION_STATE_SCHEMA
    ):
        return None
    return payload


def _valid_session_token(value: Any) -> str:
    if not isinstance(value, str) or not 32 <= len(value) <= 128:
        return ""
    valid = all(
        char.isascii() and (char.isalnum() or char in "-_")
        for char in value
    )
    return value if valid else ""


def _atomic_write(path: str, payload: dict[str, Any]) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")
    if len(encoded) > SESSION_STATE_MAX_BYTES:
        raise ValueError("UI session state is unexpectedly large")
    fd = -1
    temporary = ""
    for _ in range(4):
        candidate = os.path.join(directory, f".pyruns-session-{secrets.token_hex(8)}.tmp")
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        temporary = candidate
        break
    if fd < 0 or not temporary:
        raise OSError("could not allocate a temporary UI session file")
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = ""
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        # Failed writes reach finally before the path is cleared.
        if temporary:  # ty: ignore[redundant-condition]
            try:
                os.remove(temporary)
            except OSError:
                pass


class SessionRecovery:
    """Issue and validate one durable local browser session credential."""

    def __init__(self, path: str, *, scope: str, token: str) -> None:
        self.path = os.path.abspath(os.path.expanduser(os.path.expandvars(str(path))))
        self.cookie_token = ""
        self.available = False
        scope_digest = _digest(scope)
        previous = _read_state(self.path)
        if previous is not None and previous.get("scope") == scope_digest:
            self.cookie_token = _valid_session_token(previous.get("session_token"))
        if not self.cookie_token:
            cookie_token = secrets.token_urlsafe(32)
            try:
                _atomic_write(self.path, {
                    "schema": SESSION_STATE_SCHEMA,
                    "scope": scope_digest,
                    "session_token": cookie_token,
                })
            except (OSError, ValueError):
                return
            self.cookie_token = cookie_token
        self._active_digest = _digest(token)
        self._cookie_digest = _digest(self.cookie_token)
        self.available = True

    def accepts(self, token: str) -> bool:
        """Return whether ``token`` is the current or persistent local session."""

        if not self.available:
            return False
        candidate = _digest(token)
        return hmac.compare_digest(candidate, self._active_digest) or hmac.compare_digest(candidate, self._cookie_digest)
