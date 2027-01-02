"""FastAPI app and unified server entry point for the React-based UI."""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import os
import queue
import re
import secrets
import signal
import socket
import sys
import threading
import time
import webbrowser
from concurrent.futures import Future
from contextlib import asynccontextmanager, nullcontext
from contextvars import copy_context
from functools import partial
from inspect import signature
from pathlib import Path
from typing import Annotated, Any, AsyncIterator, Awaitable, Callable, Literal, ParamSpec, TYPE_CHECKING, TypeVar
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

import uvicorn
from anyio import CancelScope, to_thread
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from omegaconf.errors import OmegaConfBaseException
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.staticfiles import NotModifiedResponse
from starlette.types import Scope
from starlette.websockets import WebSocketState

from pyruns import __version__
from pyruns._config import (
    DEFAULT_UI_PORT,
    ENV_KEY_CLI_TERMINAL_RUNTIME,
    MAX_MONITOR_CHUNK_SIZE,
    MAX_MONITOR_SCROLLBACK,
    MAX_TASK_NOTES_CHARS,
    QUEUE_LOG_FILENAME,
)
from pyruns.core.task_manager import TaskStateConflict, stop_request_deadline
from pyruns.utils.events import log_emitter
from pyruns.utils.file_io import map_disk_reads
from pyruns.utils.info_io import MAX_RUN_HISTORY_SLOTS, is_standard_log_name, stat_task_log, stat_task_run_log
from pyruns.utils.log_io import LogFileState
from pyruns.utils.shell_runtime import get_follow_shell_runtime
from pyruns.utils.search_query import DEFAULT_MAX_SEARCH_RESULTS, SearchQueryError
from pyruns.web.runtime import (
    LogFileChangedError,
    OpenedTaskLog,
    PyrunsRuntime,
    TaskEnvConflictError,
    TaskGpuQueueConflictError,
    TaskNotesConflictError,
    WorkspaceBusyError,
    WorkspaceChangedError,
    expected_workspace,
    workspace_open_deadline,
)
from pyruns.web.self_update import (
    ActiveTasksError,
    UI_PRODUCTION_RESTART_ENV,
    UI_TOKEN_ENV,
    LatestVersionCheckError,
    UiUpdateCoordinator,
    UpdateCheckError,
    UpdateInProgressError,
    check_latest_version,
    read_update_result,
    replace_process_with_updater,
    restart_ui_after_handoff,
)
from pyruns.web.session_recovery import (
    SESSION_COOKIE_MAX_AGE_SECONDS,
    SESSION_SCOPE_ENV,
    SESSION_STATE_ENV,
    SessionRecovery,
    default_session_state_path,
    session_scope,
)
from pyruns.utils import get_logger

if TYPE_CHECKING:
    from pyruns.core.task_manager import TaskManager

logger = get_logger(__name__)

LOG_STREAM_QUEUE_LIMIT = 256
LOG_STREAM_PENDING_CHARS = 1024 * 1024
LOG_STREAM_TAIL_INTERVAL_SEC = 0.5
LOG_STREAM_TAIL_CHUNK_SIZE = 64 * 1024
LOG_STREAM_EMITTER_QUIET_SEC = 2.0
LOG_STREAM_HEARTBEAT_SEC = 15.0
LOG_STREAM_MAX_READ_FAILURES = 3
TASK_EVENT_HEARTBEAT_SEC = 15.0
MAX_API_REQUEST_BYTES = 8 * 1024 * 1024
MAX_TASK_BATCH_ITEMS = 10_000
MAX_TASK_PAGE_SIZE = 10_000
MAX_MONITOR_LOG_POSITIONS = 200
MONITOR_LOG_SAMPLE_SIZE = 32
MONITOR_LOG_PRIORITY_SIZE = 24
MONITOR_LOG_SAMPLE_TTL_SEC = 1.5
MONITOR_LOG_CACHE_SIZE = 800
MAX_ENVIRONMENT_ITEMS = 1_024
MAX_UI_WORKERS = 32
WORKSPACE_OPEN_TIMEOUT_SEC = 15.0
WORKSPACE_READ_TIMEOUT_SEC = 15.0
MAX_WORKSPACE_READS = 8
STOP_REQUEST_TIMEOUT_SEC = 15.0
MAX_PARALLEL_STOP_REQUESTS = 4
MAX_QUERY_CHARS = 2_048
MAX_PATH_CHARS = 32_768
MAX_LOG_TAIL_LINES = MAX_MONITOR_SCROLLBACK
MAX_LOG_RESPONSE_BYTES = MAX_MONITOR_CHUNK_SIZE
_UI_SESSION_COOKIE_PREFIX = "pyruns_session_"
_UI_SESSION_RECOVERY_PATH = "/session/recover"
_UI_SESSION_SCOPE_ENV = SESSION_SCOPE_ENV
_UI_SESSION_STATE_ENV = SESSION_STATE_ENV
_UI_TOKEN_ENV = UI_TOKEN_ENV
_UI_COOKIE_NONCE_ENV = "PYRUNS_UI_COOKIE_NONCE"
LOG_STREAM_DROPPED_NOTICE = (
    "[pyruns] Live log stream skipped older buffered output; "
    "open the log file for full history.\n"
)
_LOCAL_WEB_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ASGI_TEST_HOST = "testserver"
_WorkParams = ParamSpec("_WorkParams")
_WorkResult = TypeVar("_WorkResult")
_HAS_ABANDON_ON_CANCEL = "abandon_on_cancel" in signature(to_thread.run_sync).parameters


async def _run_workspace_io(
    operation: Callable[_WorkParams, _WorkResult], /, *args: _WorkParams.args, **kwargs: _WorkParams.kwargs,
) -> _WorkResult:
    # AnyIO 4.17 waits for a worker even on native asyncio cancellation by default.
    # Let the request time out. The worker still owns its slot and checks the open deadline.
    work = partial(operation, *args, **kwargs)
    if _HAS_ABANDON_ON_CANCEL:
        return await to_thread.run_sync(work, abandon_on_cancel=True)
    return await to_thread.run_sync(work, cancellable=True)  # AnyIO 3 and 4.0


async def _finish_stream_work(work: Awaitable[_WorkResult]) -> tuple[_WorkResult, bool]:
    """Finish owned work even if its caller is cancelled, then report cancellation.

    A cancelled thread cannot be stopped after it acquires a reactive watch.
    Shield both AnyIO scopes and repeated asyncio cancellation until ownership
    can be handed back to the caller for cleanup.
    """
    task = asyncio.ensure_future(work)
    cancelled = False
    with CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
    return task.result(), cancelled


async def _close_stream_socket(websocket: WebSocket, code: int = 1000, reason: str = "") -> None:
    if WebSocketState.DISCONNECTED in (websocket.client_state, websocket.application_state):
        return
    try:
        await websocket.close(code=code, reason=reason)
    except (OSError, RuntimeError, WebSocketDisconnect):
        pass
    except AttributeError as exc:
        # Legacy Uvicorn/websockets shutdown can reach close before the
        # handshake created its transfer task.
        if exc.name != "transfer_data_task":
            raise


async def _acquire_task_event_context(runtime: PyrunsRuntime, workspace_root: str | None = None) -> tuple[str, TaskManager]:
    context, cancelled = await _finish_stream_work(
        run_in_threadpool(runtime.get_task_event_stream_context, **({"workspace_root": workspace_root} if workspace_root is not None else {}))
    )
    if cancelled:
        root, manager = context
        await _finish_stream_work(run_in_threadpool(runtime.release_task_event_stream_context, root, manager))
        raise asyncio.CancelledError
    return context


class _TaskLogDownloadResponse(StreamingResponse):
    """Stream one pinned handle and close it even before iteration begins."""

    def __init__(self, download: OpenedTaskLog):
        self.download = download

        async def chunks():
            remaining = download.size
            while remaining > 0:
                chunk, cancelled = await _finish_stream_work(
                    run_in_threadpool(download.handle.read, min(64 * 1024, remaining))
                )
                if cancelled:
                    raise asyncio.CancelledError
                if not chunk:
                    raise EOFError("Log truncated while downloading")
                remaining -= len(chunk)
                yield chunk

        super().__init__(chunks(), media_type="application/octet-stream", headers={
            "Content-Disposition": f"attachment; filename*=utf-8''{quote(download.filename, safe='')}",
            "Content-Length": str(download.size),
            "Accept-Ranges": "none",
            "X-Pyruns-Log-Identity": download.identity,
        })

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await _finish_stream_work(run_in_threadpool(self.download.handle.close))


def _compact_monitor_task(task: dict[str, Any]) -> dict[str, Any]:
    """Strip detail/search fields after server-side filtering for Monitor polling."""

    item = dict(task)
    item.update(
        {
            "config": {},
            "config_text": "",
            "log": "",
            "env": {},
            "cmd": None,
            "launch_command": None,
            "launch_workdir": None,
            "launch_started_at": None,
            "launch_run_index": None,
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
            "preview_text": "",
            "search_text": "",
        }
    )
    return item


def _monitor_log_position(key: tuple[str, int]) -> dict[str, Any] | None:
    info = stat_task_run_log(*key)
    if info is None:
        return None
    return {
        **LogFileState.from_stat(info)._asdict(),
        "modified_at_ms": info.st_mtime_ns // 1_000_000,
    }


class _MonitorLogPositions:
    """Share a bounded, read-only metadata sampler between Monitor tabs."""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, int], tuple[float, dict[str, Any] | None]] = {}
        self._sample_lock = asyncio.Lock()

    def _sample_time(self, key: tuple[str, int]) -> float:
        sample = self._cache.get(key)
        return sample[0] if sample is not None else float("-inf")

    async def read(self, sources: dict[str, tuple[str, int]]) -> list[dict[str, Any]]:
        if not sources:
            return []
        # Concurrent tabs can reuse the cache while a disk request is in flight.
        if not self._sample_lock.locked():
            async with self._sample_lock:
                cutoff = time.monotonic() - MONITOR_LOG_SAMPLE_TTL_SEC
                source_keys = list(dict.fromkeys(sources.values()))
                priority = set(source_keys[:MONITOR_LOG_PRIORITY_SIZE])
                due = [key for key in source_keys if self._sample_time(key) <= cutoff]
                # The client lists on-screen rows first. Retain slots for off-screen rows.
                keys = sorted(due, key=lambda key: (key not in priority, self._sample_time(key)))[:MONITOR_LOG_SAMPLE_SIZE]
                if keys:
                    # The worker holds no workspace or task-manager lock.
                    positions = await run_in_threadpool(lambda: map_disk_reads(keys, _monitor_log_position, max_workers=4))
                    sampled_at = time.monotonic()
                    for key, position in zip(keys, positions, strict=True):
                        self._cache.pop(key, None)
                        self._cache[key] = (sampled_at, position)
                    while len(self._cache) > MONITOR_LOG_CACHE_SIZE:
                        self._cache.pop(next(iter(self._cache)))
        return [
            {"name": name, "run_index": key[1], **position}
            for name, key in sources.items()
            if (sample := self._cache.get(key)) is not None
            and (position := sample[1]) is not None
        ]


def _authority_parts(
    authority: str,
    *,
    scheme: str,
    allow_test_host: bool = False,
) -> tuple[str, int] | None:
    """Return a normalized local authority or ``None`` for malformed input."""

    try:
        parsed = urlsplit(f"{scheme}://{authority}")
        if parsed.username is not None or parsed.password is not None:
            return None
        if parsed.path or parsed.query or parsed.fragment:
            return None
        hostname = str(parsed.hostname or "").rstrip(".").lower()
        port = parsed.port
    except ValueError:
        return None
    if hostname not in _LOCAL_WEB_HOSTS and not (allow_test_host and hostname == _ASGI_TEST_HOST):
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return hostname, port


def _is_allowed_local_host(host_header: str, *, scheme: str, allow_test_host: bool = False) -> bool:
    return _authority_parts(
        str(host_header or ""),
        scheme=scheme,
        allow_test_host=allow_test_host,
    ) is not None


def _origin_matches_request(
    origin: str,
    host_header: str,
    *,
    scheme: str,
    allow_test_host: bool = False,
) -> bool:
    """Reject cross-site browser access while allowing same-origin local UI calls."""

    try:
        parsed_origin = urlsplit(str(origin or ""))
    except ValueError:
        return False
    if parsed_origin.scheme not in {"http", "https"} or parsed_origin.scheme != scheme:
        return False
    if parsed_origin.path not in {"", "/"} or parsed_origin.query or parsed_origin.fragment:
        return False
    origin_parts = _authority_parts(
        parsed_origin.netloc,
        scheme=parsed_origin.scheme,
        allow_test_host=allow_test_host,
    )
    request_parts = _authority_parts(host_header, scheme=scheme, allow_test_host=allow_test_host)
    return origin_parts is not None and origin_parts == request_parts


class RequestModel(BaseModel):
    """Reject misspelled fields instead of silently accepting a bad request."""

    if hasattr(BaseModel, "model_validate"):
        model_config = {"extra": "forbid"}
    else:
        class Config:
            extra = "forbid"


class RunRootRequest(RequestModel):
    """Workspace switch request payload."""

    path: str = Field(min_length=1, max_length=MAX_PATH_CHARS)


class TaskRunRequest(RequestModel):
    """Strictly validate that task runs do not accept options."""


class TaskBatchActionRequest(RequestModel):
    """Batch task action request payload."""

    task_names: list[str] = Field(default_factory=list)
    max_workers: int | None = Field(default=None, ge=1, le=MAX_UI_WORKERS)
    created_task_identities: dict[str, str] | None = None


class TaskBatchDeleteRequest(RequestModel):
    """Batch delete payload."""

    task_names: list[str] = Field(default_factory=list)


class MonitorLogPositionsRequest(RequestModel):
    task_names: list[str] = Field(default_factory=list)


class TaskJsonExportRequest(TaskBatchDeleteRequest):
    """Select optional fields for a task report."""

    fields: set[Literal["environment", "notes", "config", "logs"]] = Field(default_factory=set)


class TaskPinRequest(RequestModel):
    """Pin or unpin one task."""

    pinned: bool | None = None


class TaskReorderItem(RequestModel):
    """One task position in a manual card order request."""

    name: str = Field(min_length=1, max_length=200)
    pinned: bool | None = None


class TaskReorderRequest(RequestModel):
    """Manual task card order payload."""

    items: list[TaskReorderItem] = Field(default_factory=list)


class TaskNotesRequest(RequestModel):
    """Notes update payload."""

    notes: str = Field(default="", max_length=MAX_TASK_NOTES_CHARS)
    expected_notes: str = Field(max_length=MAX_TASK_NOTES_CHARS)
    save_id: str | None = Field(default=None, min_length=1, max_length=64)
    expected_notes_revision: str | None = Field(default=None, max_length=80)
    expected_task_identity: str | None = Field(default=None, max_length=128)


class TaskEnvRequest(RequestModel):
    """Env update payload."""

    env: dict[str, Any] = Field(default_factory=dict)
    expected_env: dict[str, Any]
    expected_task_identity: str | None = Field(default=None, max_length=128)


class TaskGpuQueueRequest(RequestModel):
    """Task GPU Queue default update payload."""

    rule: str | None = Field(default=None, max_length=128)
    expected_rule: str | None = Field(default=None, max_length=128)
    expected_task_identity: str | None = Field(default=None, max_length=128)


class RuntimeUpdateRequest(RequestModel):
    """Workspace runtime settings update payload."""

    python_executable: str | None = Field(default=None, max_length=MAX_PATH_CHARS)
    task_storage: Literal["local", "shared"] | None = None
    conda_env: str | None = Field(default=None, max_length=MAX_PATH_CHARS)
    conda_executable: str | None = Field(default=None, max_length=MAX_PATH_CHARS)
    global_env: dict[str, Any] | None = None
    global_env_text: str | None = Field(default=None, max_length=MAX_API_REQUEST_BYTES)
    gpu_scheduler: dict[str, Any] | None = None


class SystemOperationRequest(RequestModel):
    """Whether to schedule the operation if relevant tasks are active."""

    defer_if_busy: bool = False


class SystemUpdateRequest(SystemOperationRequest):
    """The release confirmed by the user before a full-process upgrade."""

    target_version: str = Field(default="", max_length=64)


class TaskRenameRequest(RequestModel):
    """Rename payload."""

    new_name: str = Field(min_length=1, max_length=200)


class LauncherOpenRequest(RequestModel):
    """Launcher selection payload."""

    script_path: str = Field(min_length=1, max_length=MAX_PATH_CHARS)
    config_path: str | None = Field(default=None, max_length=MAX_PATH_CHARS)


class LauncherConfigPickRequest(RequestModel):
    """Native config picker payload."""

    script_path: str = Field(min_length=1, max_length=MAX_PATH_CHARS)


class ShellRootOpenRequest(RequestModel):
    """Manual shell workspace folder selection payload."""

    path: str = Field(min_length=1, max_length=MAX_PATH_CHARS)


class GeneratorCreateRequest(RequestModel):
    """Task generation payload for the React generator workspace."""

    name_prefix: str = Field(min_length=1, max_length=200)
    mode: str = Field(default="form", min_length=1, max_length=16)
    yaml_text: str = Field(default="", max_length=MAX_API_REQUEST_BYTES)
    shell_text: str = Field(default="", max_length=MAX_API_REQUEST_BYTES)
    template_value: str = Field(default="", max_length=MAX_PATH_CHARS)
    append_timestamp: bool = True
    task_storage: Literal["shared", "local"] | None = None


class GeneratorPreviewRequest(RequestModel):
    """Task preview payload for the React generator workspace."""

    mode: str = Field(default="form", min_length=1, max_length=16)
    yaml_text: str = Field(default="", max_length=MAX_API_REQUEST_BYTES)
    shell_text: str = Field(default="", max_length=MAX_API_REQUEST_BYTES)
    template_value: str = Field(default="", max_length=MAX_PATH_CHARS)


def _frontend_candidates() -> list[Path]:
    return [
        Path(__file__).resolve().parent / "static",
    ]


def _frontend_dist_dir() -> Path | None:
    for candidate in _frontend_candidates():
        if candidate.exists() and candidate.is_dir() and (candidate / "index.html").exists():
            return candidate
    return None


def _frontend_media_type(path: str | os.PathLike[str]) -> str:
    # The UI is a known Vite bundle. Windows MIME registry reads can be denied
    # in a sandbox and locally registered JS types can break module loading.
    return {
        ".html": "text/html", ".css": "text/css", ".js": "text/javascript",
        ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
        ".json": "application/json", ".woff2": "font/woff2",
    }.get(Path(path).suffix.lower(), "application/octet-stream")


class _FrontendAssets(StaticFiles):
    """Vite changes the filename when a bundled script or stylesheet changes."""

    def file_response(
        self, full_path: str | os.PathLike[str], stat_result: os.stat_result, scope: Scope, status_code: int = 200,
    ) -> Response:
        response = FileResponse(full_path, stat_result=stat_result, status_code=status_code,
                                media_type=_frontend_media_type(full_path))
        if self.is_not_modified(response.headers, Headers(scope=scope)):
            return NotModifiedResponse(response.headers)
        return response

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code in {200, 304} and re.fullmatch(r"[\w.-]+-[A-Za-z0-9_-]{8}\.(?:js|css)", path, re.ASCII):
            response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        return response


def _fallback_frontend_html() -> str:
    return """
<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Pyruns React UI</title>
    <style>
      body {
        margin: 0;
        font-family: "Segoe UI", sans-serif;
        background: linear-gradient(135deg, #0f172a, #1e293b 55%, #134e4a);
        color: #e2e8f0;
      }
      main {
        max-width: 760px;
        margin: 10vh auto;
        padding: 32px;
        background: rgba(15, 23, 42, 0.76);
        border: 1px solid rgba(148, 163, 184, 0.2);
        box-shadow: 0 24px 80px rgba(15, 23, 42, 0.35);
      }
      h1 { margin-top: 0; font-size: 28px; }
      p, li { line-height: 1.6; color: #cbd5e1; }
      code {
        background: rgba(15, 23, 42, 0.95);
        padding: 2px 6px;
      }
      a { color: #5eead4; }
    </style>
  </head>
  <body>
    <main>
      <h1>Pyruns API server is running</h1>
      <p>The React source tree is present, but no built frontend bundle was found yet.</p>
      <p>Once the frontend is built into <code>pyruns/web/static</code>, this page will serve it automatically.</p>
      <ul>
        <li>Workspace API: <a href="/api/workspace">/api/workspace</a></li>
        <li>Task list API: <a href="/api/tasks">/api/tasks</a></li>
        <li>Metrics API: <a href="/api/system/metrics">/api/system/metrics</a></li>
      </ul>
    </main>
  </body>
</html>
""".strip()


def _schedule_browser_open(url: str, *, delay_seconds: float = 0.8) -> None:
    """Open the local UI shortly after the server starts listening."""

    def _open() -> None:
        time.sleep(delay_seconds)
        try:
            webbrowser.open(url)
        except Exception:
            return

    threading.Thread(target=_open, daemon=True).start()


def _env_truthy(name: str) -> bool:
    value = os.getenv(name)
    return value is not None and value.strip().lower() not in {"", "0", "false", "no", "off"}


def _env_falsey(name: str) -> bool:
    value = os.getenv(name)
    return value is not None and value.strip().lower() in {"0", "false", "no", "off"}


def _can_open_browser_from_environment() -> bool:
    """Return whether auto-opening a browser is suitable for this process."""

    if _env_truthy("PYRUNS_NO_BROWSER"):
        return False
    if _env_truthy("PYRUNS_OPEN_BROWSER"):
        return True
    if _env_falsey("PYRUNS_OPEN_BROWSER"):
        return False
    if os.getenv("TMUX"):
        return False
    if sys.platform.startswith(("linux", "freebsd", "openbsd")):
        if not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
            return False
    return True


def find_available_port(start_port: int, *, host: str = "127.0.0.1", max_attempts: int = 100) -> int:
    """Return the first local TCP port available at or after ``start_port``."""

    try:
        start = int(start_port)
    except (TypeError, ValueError):
        start = DEFAULT_UI_PORT
    if start < 1 or start > 65535:
        start = DEFAULT_UI_PORT

    stop = min(65535, start + max(0, int(max_attempts)))
    for port in range(start, stop + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if os.name != "nt":
                # Match Uvicorn's POSIX listener so a just-released port is not
                # rejected only because earlier HTTP connections are in TIME_WAIT.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, port))
            except OSError:
                continue
            return port

    raise RuntimeError(f"No available UI port found from {start} to {stop}")


def _url_with_access_token(url: str, token: str) -> str:
    """Add the private UI bootstrap token without corrupting an existing query."""

    parsed = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if key != "token"]
    query.append(("token", token))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def _token_matches(candidate: Any, expected: Any) -> bool:
    """Compare untrusted token text without rejecting non-ASCII input."""

    candidate_bytes = str(candidate or "").encode("utf-8")
    expected_bytes = str(expected or "").encode("utf-8")
    return bool(candidate_bytes and expected_bytes) and secrets.compare_digest(
        candidate_bytes,
        expected_bytes,
    )


def _session_cookie_name(nonce: str | None = None) -> str:
    """Return one opaque cookie name for this server instance."""

    value = str(nonce or "")
    if len(value) != 32 or any(char not in "0123456789abcdef" for char in value):
        value = secrets.token_hex(16)
    return f"{_UI_SESSION_COOKIE_PREFIX}{value}"


def _session_cookie_nonce_for_port(port: int) -> str:
    """Reuse one cookie slot when a later UI instance reuses the same port."""

    return f"{int(port):032x}"


def _clean_bootstrap_target(request: Request) -> str:
    query = [
        (key, value)
        for key, value in request.query_params.multi_items()
        if key != "token"
    ]
    suffix = f"?{urlencode(query)}" if query else ""
    return f"{request.url.path}{suffix}"


def _set_session_cookie(
    response: Response,
    request: Request,
    *,
    cookie_name: str,
    token: str,
) -> None:
    """Write the current UI session cookie with the same local-only policy."""

    scheme = str(request.url.scheme or "http").lower()
    response.set_cookie(
        cookie_name,
        token,
        max_age=SESSION_COOKIE_MAX_AGE_SECONDS,
        httponly=True,
        samesite="strict",
        secure=scheme == "https",
        path="/",
    )


def create_app(
    runtime: PyrunsRuntime | None = None,
    *,
    access_token: str | None = None,
    session_cookie_nonce: str | None = None,
    session_state_path: str | None = None,
    session_scope_value: str | None = None,
    allow_test_client_bypass: bool = False,
    update_coordinator: UiUpdateCoordinator | None = None,
) -> FastAPI:
    """Create the Pyruns FastAPI app."""
    # A UI started inside a tracked CLI task still uses the workspace Runtime settings.
    os.environ.pop(ENV_KEY_CLI_TERMINAL_RUNTIME, None)
    get_follow_shell_runtime()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        if update_coordinator is not None:
            update_coordinator.attach(application.state.runtime)
        try:
            yield
        finally:
            if update_coordinator is not None:
                # The join is bounded and must run even if disk reads fill the worker pool.
                update_coordinator.close()

    app = FastAPI(title="Pyruns API", version=__version__, lifespan=lifespan)
    monitor_log_positions = _MonitorLogPositions()
    workspace_read_slots = threading.BoundedSemaphore(MAX_WORKSPACE_READS)
    active_stops: set[tuple[str, str]] = set()
    stop_requests_lock = threading.Lock()
    app.state.runtime = runtime or PyrunsRuntime()
    reload_token = os.getenv(_UI_TOKEN_ENV) if access_token is None else None
    app.state.access_token = str(access_token or reload_token or secrets.token_urlsafe(32))
    cookie_nonce = session_cookie_nonce
    if cookie_nonce is None and reload_token:
        cookie_nonce = os.getenv(_UI_COOKIE_NONCE_ENV)
    app.state.session_cookie_name = _session_cookie_name(cookie_nonce)
    if session_state_path is None and reload_token:
        session_state_path = os.getenv(_UI_SESSION_STATE_ENV)
    if session_scope_value is None and reload_token:
        session_scope_value = os.getenv(_UI_SESSION_SCOPE_ENV)
    runtime_root = getattr(app.state.runtime, "root_dir", "")
    if not isinstance(runtime_root, (str, os.PathLike)):
        runtime_root = ""
    resolved_session_scope = str(
        session_scope_value
        or session_scope(
            cookie_nonce=str(cookie_nonce or ""),
            workspace=str(runtime_root or ""),
        )
    )
    app.state.session_scope = resolved_session_scope
    app.state.session_recovery = (
        SessionRecovery(
            session_state_path,
            scope=resolved_session_scope,
            token=app.state.access_token,
        )
        if session_state_path
        else None
    )
    app.state.allow_test_client_bypass = bool(allow_test_client_bypass)
    app.state.instance_id = secrets.token_urlsafe(16)
    app.state.update_coordinator = update_coordinator
    app.state.update_result = read_update_result(running_version=__version__)

    @app.exception_handler(WorkspaceChangedError)
    async def workspace_changed_error(_request: Request, exc: WorkspaceChangedError) -> JSONResponse:
        return JSONResponse({"detail": str(exc), "code": "workspace_changed"}, status_code=409)

    @app.exception_handler(WorkspaceBusyError)
    async def workspace_busy(_request: Request, exc: WorkspaceBusyError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=503)

    @app.middleware("http")
    async def protect_local_server(request: Request, call_next):
        def protect_response(response: Response) -> Response:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; "
                "script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                "font-src 'self' data:; connect-src 'self' ws: wss:"
            )
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
            if request.url.path == "/api" or request.url.path.startswith("/api/"):
                response.headers["Cache-Control"] = "no-store"
            return response

        def json_error(status_code: int, detail: str) -> Response:
            return protect_response(JSONResponse({"detail": detail}, status_code=status_code))

        scheme = str(request.url.scheme or "http").lower()
        host = request.headers.get("host", "")
        allow_test_host = request.client is not None and request.client.host == "testclient"
        if not _is_allowed_local_host(host, scheme=scheme, allow_test_host=allow_test_host):
            return json_error(403, "Forbidden host")
        origin = request.headers.get("origin")
        if origin and not _origin_matches_request(
            origin,
            host,
            scheme=scheme,
            allow_test_host=allow_test_host,
        ):
            return json_error(403, "Forbidden origin")

        bootstrap_token = request.query_params.get("token")
        if bootstrap_token is not None and not request.url.path.startswith("/api"):
            if request.method != "GET" or not _token_matches(
                bootstrap_token,
                app.state.access_token,
            ):
                return json_error(401, "Invalid UI access token")
            response = RedirectResponse(_clean_bootstrap_target(request), status_code=303)
            _set_session_cookie(
                response,
                request,
                cookie_name=app.state.session_cookie_name,
                token=(
                    app.state.session_recovery.cookie_token
                    if app.state.session_recovery is not None
                    and app.state.session_recovery.available
                    else app.state.access_token
                ),
            )
            return protect_response(response)

        is_api = request.url.path == "/api" or request.url.path.startswith("/api/")
        test_client_bypass = (
            app.state.allow_test_client_bypass
            and request.client is not None
            and request.client.host == "testclient"
        )
        session_token = request.cookies.get(app.state.session_cookie_name, "")
        recovery = app.state.session_recovery
        authenticated_session = _token_matches(session_token, app.state.access_token) or bool(
            recovery is not None and recovery.accepts(session_token)
        )
        if is_api and not test_client_bypass and not authenticated_session:
            response = json_error(401, "UI authentication required")
            response.headers["WWW-Authenticate"] = "PyrunsToken"
            return response

        if request.method in {"POST", "PUT", "PATCH"}:
            raw_length = request.headers.get("content-length")
            if raw_length:
                try:
                    content_length = int(raw_length)
                except ValueError:
                    return json_error(400, "Invalid Content-Length")
                if content_length < 0:
                    return json_error(400, "Invalid Content-Length")
                if content_length > MAX_API_REQUEST_BYTES:
                    return json_error(413, f"Request body exceeds {MAX_API_REQUEST_BYTES} bytes")

            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > MAX_API_REQUEST_BYTES:
                    return json_error(413, f"Request body exceeds {MAX_API_REQUEST_BYTES} bytes")
            request._body = bytes(body)
        workspace_root = request.headers.get("X-Pyruns-Workspace")
        if workspace_root is not None:
            if len(workspace_root) > MAX_PATH_CHARS * 12:
                return json_error(400, "Workspace header is too long")
            try:
                workspace_root = unquote(workspace_root, errors="strict")
            except UnicodeError:
                return json_error(400, "Invalid workspace header")
            if not workspace_root or "\0" in workspace_root or len(workspace_root) > MAX_PATH_CHARS:
                return json_error(400, "Invalid workspace header")
        # A copied context follows FastAPI/AnyIO and asyncio worker calls. The
        # comparison itself happens under the runtime lock, next to the action.
        binding = expected_workspace.set(
            None if request.method == "GET" and request.url.path == "/api/workspace" else workspace_root
        )
        try:
            response = await call_next(request)
        finally:
            expected_workspace.reset(binding)
        if (
            is_api
            and not test_client_bypass
            and authenticated_session
            and recovery is not None
            and recovery.available
        ):
            _set_session_cookie(
                response,
                request,
                cookie_name=app.state.session_cookie_name,
                token=recovery.cookie_token,
            )
        return protect_response(response)

    dist_dir = _frontend_dist_dir()

    logger.info(f"Frontend dist directory: {dist_dir}")

    if dist_dir is not None:
        assets_dir = dist_dir / "assets"
        if assets_dir.exists():
            app.mount("/assets", _FrontendAssets(directory=str(assets_dir)), name="assets")

    def get_runtime() -> PyrunsRuntime:
        return app.state.runtime

    def task_start_guard():
        coordinator = app.state.update_coordinator
        return coordinator.task_start_guard() if coordinator is not None else nullcontext()

    def require_item_limit(items: list[Any], *, label: str) -> None:
        if len(items) > MAX_TASK_BATCH_ITEMS:
            raise HTTPException(
                status_code=400,
                detail=f"{label} accepts at most {MAX_TASK_BATCH_ITEMS} items",
            )

    def require_environment_limit(values: dict[str, Any] | None) -> None:
        if values is not None and len(values) > MAX_ENVIRONMENT_ITEMS:
            raise HTTPException(
                status_code=400,
                detail=f"Environment accepts at most {MAX_ENVIRONMENT_ITEMS} variables",
            )

    def websocket_rejection(websocket: WebSocket) -> tuple[int, str] | None:
        host = websocket.headers.get("host", "")
        origin = websocket.headers.get("origin")
        allow_test_host = websocket.client is not None and websocket.client.host == "testclient"
        if not _is_allowed_local_host(host, scheme="http", allow_test_host=allow_test_host) or (
            origin
            and not _origin_matches_request(
                origin,
                host,
                scheme="http",
                allow_test_host=allow_test_host,
            )
        ):
            return 4403, "Forbidden origin"
        test_client_bypass = app.state.allow_test_client_bypass and allow_test_host
        session_token = websocket.cookies.get(app.state.session_cookie_name, "")
        if not test_client_bypass and not _token_matches(
            session_token,
            app.state.access_token,
        ) and not (
            app.state.session_recovery is not None
            and app.state.session_recovery.accepts(session_token)
        ):
            return 4401, "UI authentication required"
        return None

    def include_workspace_templates(request: Request) -> bool:
        return request.headers.get("X-Pyruns-Include-Templates") != "false"

    async def run_workspace_read(
        operation: Callable[..., _WorkResult], *args: Any, **kwargs: Any,
    ) -> _WorkResult:
        def read() -> _WorkResult:
            # Cancellation can leave the worker waiting in the kernel. Release the slot in the worker.
            if not workspace_read_slots.acquire(blocking=False):
                raise WorkspaceBusyError("Several workspace reads are still in progress. Try again shortly.")
            try:
                return operation(*args, **kwargs)
            finally:
                workspace_read_slots.release()

        return await _run_workspace_io(read)

    async def read_workspace(operation: Callable[..., _WorkResult], **kwargs: Any) -> _WorkResult:
        try:
            return await asyncio.wait_for(
                run_workspace_read(operation, **kwargs), timeout=WORKSPACE_READ_TIMEOUT_SEC,
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise HTTPException(504, "Reading the workspace timed out. Try again when storage responds.") from exc

    async def open_workspace(request: Request, operation: Callable, *args: str | None) -> dict[str, Any]:
        binding = workspace_open_deadline.set(time.monotonic() + WORKSPACE_OPEN_TIMEOUT_SEC)
        try:
            return await asyncio.wait_for(
                _run_workspace_io(operation, *args, include_templates=include_workspace_templates(request)),
                timeout=WORKSPACE_OPEN_TIMEOUT_SEC,
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise HTTPException(504, "Opening the workspace timed out. Retry or choose another directory.") from exc
        except BlockingIOError as exc:
            raise HTTPException(503, str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        finally:
            workspace_open_deadline.reset(binding)

    @app.get("/api/workspace")
    async def get_workspace(request: Request) -> dict[str, Any]:
        return await read_workspace(get_runtime().get_workspace_info, include_templates=include_workspace_templates(request))

    @app.post("/api/workspace/run-root")
    async def set_run_root(payload: RunRootRequest, request: Request) -> dict[str, Any]:
        return await open_workspace(request, get_runtime().change_run_root, payload.path)

    @app.post("/api/workspace/shell")
    async def open_shell_workspace(request: Request) -> dict[str, Any]:
        return await open_workspace(request, get_runtime().open_shell_workspace)

    @app.get("/api/runtime")
    def get_runtime_info(refresh_providers: bool = Query(True)) -> dict[str, Any]:
        runtime = get_runtime()
        return runtime.get_runtime_info() if refresh_providers else runtime.get_runtime_info(refresh_providers=False)

    @app.patch("/api/runtime")
    def update_runtime_info(
        payload: RuntimeUpdateRequest,
        refresh_providers: bool = Query(False),
    ) -> dict[str, Any]:
        try:
            data = payload.model_dump(exclude_unset=True) if hasattr(payload, "model_dump") else payload.dict(exclude_unset=True)
            require_environment_limit(data.get("global_env"))
            return get_runtime().update_runtime_settings(data, refresh_providers=refresh_providers)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/templates")
    async def get_templates() -> dict[str, Any]:
        return {"items": await read_workspace(get_runtime().list_templates)}

    @app.get("/api/templates/content")
    def get_template_content(value: str = Query(min_length=1, max_length=MAX_PATH_CHARS)) -> dict[str, Any]:
        try:
            return get_runtime().get_template_content(value)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/generator/create")
    def create_tasks_from_generator(payload: GeneratorCreateRequest) -> dict[str, Any]:
        try:
            with task_start_guard():
                return get_runtime().create_tasks_from_template(
                    name_prefix=payload.name_prefix,
                    mode=payload.mode,
                    yaml_text=payload.yaml_text,
                    shell_text=payload.shell_text,
                    template_value=payload.template_value,
                    append_timestamp=payload.append_timestamp,
                    task_storage=payload.task_storage,
                )
        except UpdateInProgressError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (BlockingIOError, TimeoutError) as exc:
            raise HTTPException(status_code=503, detail=f"The workspace filesystem is busy: {exc}") from exc
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"Could not save tasks: {exc}") from exc
        except (ValueError, OmegaConfBaseException) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/generator/preview")
    def preview_tasks_from_generator(payload: GeneratorPreviewRequest) -> dict[str, Any]:
        try:
            return get_runtime().preview_tasks_from_template(
                mode=payload.mode,
                yaml_text=payload.yaml_text,
                shell_text=payload.shell_text,
                template_value=payload.template_value,
            )
        except (ValueError, OmegaConfBaseException) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/generator/pick-shell-file")
    def pick_generator_shell_file() -> dict[str, Any]:
        try:
            return get_runtime().pick_generator_shell_file()
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/dashboard")
    def get_dashboard(
        refresh: bool = True,
        recent_limit: int = Query(default=6, ge=1, le=50),
        include_workspace: bool = True,
    ) -> dict[str, Any]:
        return get_runtime().get_dashboard(
            refresh=refresh, recent_limit=recent_limit, include_workspace=include_workspace,
        )

    @app.get("/api/launcher/scripts")
    def get_launcher_scripts() -> dict[str, Any]:
        return {"items": get_runtime().list_launcher_scripts()}

    @app.get("/api/launcher/configs")
    def get_launcher_configs(script: str = Query(min_length=1, max_length=MAX_PATH_CHARS)) -> dict[str, Any]:
        try:
            return get_runtime().get_launcher_config_info(script)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/launcher/workspaces")
    def get_launcher_workspaces(
        script: str = Query(min_length=1, max_length=MAX_PATH_CHARS),
        config: str | None = Query(default=None, max_length=MAX_PATH_CHARS),
    ) -> dict[str, Any]:
        try:
            return {"items": get_runtime().list_launcher_workspaces(script, config)}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/launcher/validate-path")
    def validate_launcher_path(
        kind: str = Query(min_length=1, max_length=32),
        path: str = Query(min_length=1, max_length=MAX_PATH_CHARS),
        script: str | None = Query(default=None, max_length=MAX_PATH_CHARS),
    ) -> dict[str, Any]:
        return get_runtime().validate_launcher_path(kind, path, script)

    @app.post("/api/launcher/open")
    async def open_launcher_workspace(payload: LauncherOpenRequest, request: Request) -> dict[str, Any]:
        return await open_workspace(request, get_runtime().open_launcher_workspace, payload.script_path, payload.config_path)

    @app.post("/api/launcher/pick-script")
    async def pick_launcher_script(request: Request) -> dict[str, Any]:
        runtime = get_runtime()
        try:
            selection = await run_in_threadpool(runtime.pick_launcher_script_path)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await open_workspace(request, runtime.open_launcher_workspace, selection["script_path"])

    @app.post("/api/launcher/pick-script-path")
    def pick_launcher_script_path() -> dict[str, Any]:
        try:
            return get_runtime().pick_launcher_script_path()
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/launcher/pick-config-path")
    def pick_launcher_config_path(payload: LauncherConfigPickRequest) -> dict[str, Any]:
        try:
            return get_runtime().pick_launcher_config_path(payload.script_path)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/launcher/pick-shell-root")
    async def pick_launcher_shell_root(request: Request) -> dict[str, Any]:
        runtime = get_runtime()
        try:
            path = await run_in_threadpool(runtime.pick_launcher_shell_path)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await open_workspace(request, runtime.open_shell_workspace_at, path)

    @app.post("/api/launcher/open-shell-root")
    async def open_launcher_shell_root(payload: ShellRootOpenRequest, request: Request) -> dict[str, Any]:
        return await open_workspace(request, get_runtime().open_shell_workspace_at, payload.path)

    @app.get("/api/tasks", response_model=dict[str, Any])
    async def get_tasks(
        request: Request,
        query: str = Query(default="", max_length=MAX_QUERY_CHARS),
        status: str = Query(default="All", max_length=32),
        sources: str | None = None,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=MAX_TASK_PAGE_SIZE),
        refresh: bool = True,
        force_refresh: bool = False,
        summary: bool = False,
        compact: bool = False,
        include_logs: bool = False,
        search_field: Literal["all", "name", "notes", "config", "script", "env", "log"] = "all",
        match_case: bool = False,
        whole_word: bool = False,
        use_regex: bool = False,
        max_results: int = Query(default=DEFAULT_MAX_SEARCH_RESULTS, ge=0),
        stream: bool = False,
        sort: Literal[
            "priority",
            "manual",
            "activity_desc",
            "activity_asc",
            "name_asc",
            "name_desc",
        ] = "priority",
    ) -> dict[str, Any] | Response:
        runtime = get_runtime()

        selected_sources = None if sources is None else set(filter(None, sources.split(",")))

        def serialize_page(page):
            return {
                "items": [_compact_monitor_task(item) for item in page.items] if compact else page.items,
                "total": page.total, "offset": page.offset, "limit": page.limit,
                "has_more": page.has_more, "status_counts": page.status_counts,
                "task_sources": page.task_sources,
                "search_errors": page.search_errors, "search_limit_hit": page.search_limit_hit,
                "search_complete": page.search_complete,
            }

        if query:
            cancelled = threading.Event()
            updates: queue.Queue = queue.Queue(maxsize=1)

            def progress(page):
                # Keep only the latest snapshot when the client reads slowly.
                try:
                    updates.get_nowait()
                except queue.Empty:
                    pass
                updates.put_nowait(page)

            pending = asyncio.create_task(run_workspace_read(
                runtime.search_tasks, query=query, status=status, offset=offset,
                sources=selected_sources,
                limit=limit, sort_mode=sort, search_field=search_field, cancelled=cancelled,
                match_case=match_case, whole_word=whole_word, use_regex=use_regex, include_logs=include_logs,
                summary=summary, compact=compact, refresh=refresh, force_refresh=force_refresh,
                max_results=max_results, on_progress=progress if stream else None,
            ))
            if stream:
                async def search_events():
                    try:
                        while not pending.done():
                            await asyncio.wait({pending}, timeout=0.05)
                            try:
                                update = updates.get_nowait()
                            except queue.Empty:
                                continue
                            yield json.dumps({"type": "progress", "page": serialize_page(update)}) + "\n"
                        yield json.dumps({"type": "complete", "page": serialize_page(await pending)}) + "\n"
                    except (WorkspaceChangedError, SearchQueryError) as exc:
                        yield json.dumps({"type": "error", "status": 409 if isinstance(exc, WorkspaceChangedError) else 422,
                                          **({"code": "workspace_changed"} if isinstance(exc, WorkspaceChangedError) else {}),
                                          "detail": str(exc)}) + "\n"
                    except WorkspaceBusyError as exc:
                        yield json.dumps({"type": "error", "status": 503, "detail": str(exc)}) + "\n"
                    finally:
                        cancelled.set()
                        if not pending.done():
                            pending.cancel()

                return StreamingResponse(search_events(), media_type="application/x-ndjson",
                                         headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
            try:
                while not pending.done():
                    await asyncio.wait({pending}, timeout=0.1)
                    if await request.is_disconnected():
                        cancelled.set()
                        pending.cancel()
                        return Response(status_code=499)
                page = await pending
            except SearchQueryError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            finally:
                cancelled.set()
                if not pending.done():
                    pending.cancel()
        else:
            page = await read_workspace(
                runtime.list_tasks, query=query, status=status, offset=offset, sources=selected_sources,
                limit=limit, refresh=refresh, force_refresh=force_refresh,
                summary=summary, compact=compact, sort_mode=sort, search_field=search_field,
            )
        return serialize_page(page)

    @app.post("/api/monitor/log-positions")
    async def get_monitor_log_positions(payload: MonitorLogPositionsRequest) -> dict[str, Any]:
        if len(payload.task_names) > MAX_MONITOR_LOG_POSITIONS:
            raise HTTPException(status_code=400, detail=f"At most {MAX_MONITOR_LOG_POSITIONS} tasks can be sampled")
        sources = await run_in_threadpool(get_runtime().get_running_log_sources, payload.task_names)
        items = await monitor_log_positions.read(sources)
        return {"items": items, "sampled_at_ms": time.time_ns() // 1_000_000}

    @app.post("/api/tasks/reorder")
    def reorder_tasks(
        payload: TaskReorderRequest, include_tracks: bool = True, include_items: bool = True,
    ) -> dict[str, Any]:
        try:
            require_item_limit(payload.items, label="Task reorder")
            items = [
                item.model_dump() if hasattr(item, "model_dump") else item.dict()
                for item in payload.items
            ]
            return get_runtime().reorder_tasks(items, include_tracks=include_tracks, include_items=include_items)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{exc.args[0]}' not found") from exc
        except TaskStateConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/tasks/{task_name}")
    def get_task(
        task_name: str, refresh: bool = True, summary: bool = False, include_tracks: bool = True,
    ) -> dict[str, Any]:
        task = get_runtime().get_task(task_name, refresh=refresh, summary=summary, include_tracks=include_tracks)
        if task is None:
            raise HTTPException(status_code=404, detail=f"Task '{task_name}' not found")
        return task

    @app.get("/api/results")
    async def get_results(
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=MAX_TASK_PAGE_SIZE),
        sources: str | None = None, brief: bool = False,
    ) -> JSONResponse:
        runtime = get_runtime()
        selected = None if sources is None else set(filter(None, sources.split(",")))
        return await read_workspace(lambda: JSONResponse(runtime.result_page(
            offset=offset, limit=limit, sources=selected, brief=brief,
        )))

    @app.get("/api/tasks/{task_name}/runs/{run_index}/tracks.csv")
    async def download_tracks(
        task_name: str, run_index: Annotated[int, PathParam(ge=1, le=MAX_RUN_HISTORY_SLOTS)],
    ) -> StreamingResponse:
        import sqlite3

        runtime = get_runtime()
        try:
            chunks = await read_workspace(lambda: runtime.export_tracks(task_name, run_index))
            first = await read_workspace(lambda: next(chunks))
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(404, "Task or run not found") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "Track storage is temporarily unavailable") from exc

        async def stream():
            yield first
            while (chunk := await read_workspace(lambda: next(chunks, None))) is not None:
                if chunk:
                    yield chunk

        return StreamingResponse(stream(), media_type="text/csv", headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="run{run_index}-tracks.csv"',
        })

    @app.get("/api/tasks/{task_name}/runs/{run_index}/tracks")
    async def get_run_tracks(
        task_name: str,
        run_index: Annotated[int, PathParam(ge=1, le=MAX_RUN_HISTORY_SLOTS)],
        cursor: Annotated[str, Query(max_length=96)] = "",
        timed: bool = False,
    ) -> JSONResponse:
        import sqlite3

        runtime = get_runtime()

        def read_page() -> JSONResponse:
            # Encoding a page of scalars should not stall the log websocket.
            return JSONResponse(runtime.get_run_tracks(task_name, run_index, cursor, timed=timed))

        try:
            return await read_workspace(read_page)
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(404, "Task or run not found") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "Track storage is temporarily unavailable") from exc

    @app.get("/api/tasks/{task_name}/runs/{run_index}/input")
    def get_run_input(task_name: str, run_index: Annotated[int, PathParam(ge=1, le=MAX_RUN_HISTORY_SLOTS)]) -> dict[str, Any]:
        try:
            return get_runtime().get_run_input(task_name, run_index)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Run '{exc.args[0]}' not found") from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/tasks/{task_name}/runs/{run_index}/diff")
    def get_run_input_diff(
        task_name: str,
        run_index: Annotated[int, PathParam(ge=1, le=MAX_RUN_HISTORY_SLOTS)],
        other_run: Annotated[int, Query(ge=1, le=MAX_RUN_HISTORY_SLOTS)],
    ) -> dict[str, Any]:
        try:
            return get_runtime().compare_run_inputs(task_name, run_index, other_run)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Run '{exc.args[0]}' not found") from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/tasks/{task_name}/runs/{run_index}/compare")
    def compare_runs(
        task_name: str,
        run_index: Annotated[int, PathParam(ge=1, le=MAX_RUN_HISTORY_SLOTS)],
        other_run: Annotated[int, Query(ge=1, le=MAX_RUN_HISTORY_SLOTS)],
        other_task: Annotated[str | None, Query(max_length=255)] = None,
    ) -> dict[str, Any]:
        try:
            return get_runtime().compare_runs(task_name, run_index, other_run, other_task=other_task)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Run '{exc.args[0]}' not found") from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/tasks/batch/run")
    def run_tasks_batch(payload: TaskBatchActionRequest, include_tracks: bool = True) -> dict[str, Any]:
        try:
            require_item_limit(payload.task_names, label="Batch run")
            with task_start_guard():
                return get_runtime().start_tasks_batch(
                    payload.task_names,
                    max_workers=payload.max_workers,
                    include_tracks=include_tracks,
                    **({"created_task_identities": payload.created_task_identities}
                       if payload.created_task_identities is not None else {}),
                )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{exc.args[0]}' not found") from exc
        except UpdateInProgressError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/tasks/batch/delete")
    def delete_tasks_batch(payload: TaskBatchDeleteRequest) -> dict[str, Any]:
        try:
            require_item_limit(payload.task_names, label="Batch delete")
            return get_runtime().delete_tasks_batch(payload.task_names)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{exc.args[0]}' not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/tasks/export/csv")
    def export_tasks_csv(payload: TaskBatchDeleteRequest) -> Response:
        try:
            require_item_limit(payload.task_names, label="Task export")
            csv_text = get_runtime().export_tasks_csv(payload.task_names)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{exc.args[0]}' not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(content=csv_text, media_type="text/csv; charset=utf-8")

    @app.post("/api/tasks/export/json")
    def export_tasks_json(payload: TaskJsonExportRequest) -> Response:
        try:
            require_item_limit(payload.task_names, label="Task export")
            report = get_runtime().export_tasks_json(payload.task_names, payload.fields)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{exc.args[0]}' not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(content=report, media_type="application/json")

    @app.post("/api/tasks/{task_name}/run")
    def run_task(
        task_name: str, _payload: TaskRunRequest | None = None, include_tracks: bool = True,
    ) -> dict[str, Any]:
        try:
            with task_start_guard():
                task = get_runtime().start_task(task_name, include_tracks=include_tracks)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{task_name}' not found") from exc
        except UpdateInProgressError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "task": task}

    @app.post("/api/tasks/{task_name}/cancel")
    async def cancel_task(task_name: str, include_tracks: bool = True, local_only: bool = False) -> dict[str, Any]:
        runtime = get_runtime()
        runtime_root = getattr(runtime, "root_dir", "")
        root = os.fspath(runtime_root) if isinstance(runtime_root, (str, os.PathLike)) else ""
        key = (root, task_name)
        context = copy_context()
        if root and expected_workspace.get() is None:
            context.run(expected_workspace.set, root)
        context.run(stop_request_deadline.set, time.monotonic() + STOP_REQUEST_TIMEOUT_SEC)
        with stop_requests_lock:
            if key in active_stops:
                raise HTTPException(409, "A Stop request for this task is still in progress.")
            if len(active_stops) >= MAX_PARALLEL_STOP_REQUESTS:
                raise HTTPException(503, "Several Stop requests are still in progress. Try again shortly.")
            active_stops.add(key)

        pending: Future[dict[str, Any]] = Future()

        def stop() -> None:
            try:
                if not pending.set_running_or_notify_cancel():
                    return
                task = context.run(runtime.cancel_task, task_name, include_tracks=include_tracks, local_only=local_only)
                pending.set_result(task)
            except Exception as exc:
                pending.set_exception(exc)
            finally:
                with stop_requests_lock:
                    active_stops.discard(key)

        try:
            # A kernel I/O wait can outlive the request. Keep it out of the
            # shared API thread pool and allow at most one worker for this task.
            threading.Thread(target=stop, name="pyruns-stop", daemon=True).start()
        except RuntimeError as exc:
            with stop_requests_lock:
                active_stops.discard(key)
            raise HTTPException(503, "Could not start the Stop request. Try again shortly.") from exc
        result = asyncio.wrap_future(pending)
        try:
            task = await asyncio.wait_for(result, timeout=STOP_REQUEST_TIMEOUT_SEC)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise HTTPException(
                504, "Stop timed out. A recorded request may still take effect. Refresh the task before retrying.",
            ) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{task_name}' not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "task": task}

    @app.post("/api/tasks/{task_name}/pin")
    def pin_task(task_name: str, payload: TaskPinRequest, include_tracks: bool = True) -> dict[str, Any]:
        try:
            task = get_runtime().set_task_pin(task_name, payload.pinned, include_tracks=include_tracks)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{task_name}' not found") from exc
        except TaskStateConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "task": task}

    @app.patch("/api/tasks/{task_name}/notes")
    def update_task_notes(task_name: str, payload: TaskNotesRequest, include_tracks: bool = True) -> dict[str, Any]:
        try:
            task = get_runtime().update_task_notes(
                task_name,
                payload.notes,
                payload.expected_notes,
                save_id=payload.save_id,
                expected_notes_revision=payload.expected_notes_revision,
                include_tracks=include_tracks,
                expected_task_identity=payload.expected_task_identity,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{task_name}' not found") from exc
        except TaskNotesConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "task": task}

    @app.patch("/api/tasks/{task_name}/env")
    def update_task_env(task_name: str, payload: TaskEnvRequest, include_tracks: bool = True) -> dict[str, Any]:
        try:
            require_environment_limit(payload.env)
            require_environment_limit(payload.expected_env)
            task = get_runtime().update_task_env(
                task_name,
                payload.env,
                payload.expected_env,
                include_tracks=include_tracks,
                expected_task_identity=payload.expected_task_identity,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{task_name}' not found") from exc
        except TaskEnvConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "task": task}

    @app.patch("/api/tasks/{task_name}/gpu-queue")
    def update_task_gpu_queue(
        task_name: str, payload: TaskGpuQueueRequest, include_tracks: bool = True,
    ) -> dict[str, Any]:
        try:
            task = get_runtime().update_task_gpu_queue(
                task_name,
                payload.rule,
                payload.expected_rule,
                include_tracks=include_tracks,
                expected_task_identity=payload.expected_task_identity,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{exc.args[0]}' not found") from exc
        except TaskGpuQueueConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "task": task}

    @app.post("/api/tasks/{task_name}/rename")
    def rename_task(task_name: str, payload: TaskRenameRequest, include_tracks: bool = True) -> dict[str, Any]:
        try:
            task = get_runtime().rename_task(task_name, payload.new_name, include_tracks=include_tracks)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{task_name}' not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "task": task}

    @app.get("/api/tasks/{task_name}/logs", response_model=dict[str, Any])
    def get_task_logs(
        task_name: str,
        request: Request,
        log_file_name: str | None = Query(default=None, max_length=255),
        offset: int | None = Query(default=None, ge=0),
        log_identity: str | None = Query(default=None, max_length=512),
        tail_bytes: int | None = Query(default=None, ge=1, le=MAX_LOG_RESPONSE_BYTES),
        tail_lines: int | None = Query(default=None, ge=0, le=MAX_LOG_TAIL_LINES),
        log_revision: Annotated[str | None, Query(max_length=128)] = None,
        known_log_options: Annotated[str | None, Query(max_length=256)] = None,
        known_preview: str | None = Query(default=None, max_length=256),
        chunk_size: int | None = Query(default=None, ge=1, le=MAX_LOG_RESPONSE_BYTES),
    ) -> dict[str, Any] | Response:
        try:
            logs = get_runtime().get_task_logs(
                task_name,
                log_file_name=log_file_name,
                offset=offset,
                log_identity=log_identity,
                **({"log_revision": log_revision} if log_revision else {}),
                **({"known_log_options": known_log_options} if known_log_options is not None else {}),
                tail_bytes=tail_bytes,
                tail_lines=tail_lines,
                **({"known_preview": known_preview} if known_preview is not None else {}),
                chunk_size=chunk_size,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{task_name}' not found") from exc
        # Large terminal redraws compress well. Encode only interactive history
        # misses in this sync endpoint's worker thread, never in the live writer.
        if (known_preview is not None and offset is None and tail_lines is not None
                and len(logs["content"]) >= 8 * 1024
                and "gzip" in request.headers.get("accept-encoding", "").lower().replace(" ", "").split(",")):
            return Response(
                gzip.compress(JSONResponse(logs).body, compresslevel=1, mtime=0),
                media_type="application/json",
                headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
            )
        return logs

    @app.get("/api/tasks/{task_name}/logs/download")
    async def download_task_log(
        task_name: str,
        log_file_name: str = Query(min_length=1, max_length=255),
        log_identity: str | None = Query(default=None, max_length=512),
        expected_workspace: Annotated[str | None, Query(max_length=MAX_PATH_CHARS)] = None,
    ) -> Response:
        try:
            download, cancelled = await _finish_stream_work(run_in_threadpool(
                get_runtime().open_task_log_download, task_name, log_file_name,
                log_identity=log_identity, expected_workspace_root=expected_workspace,
            ))
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail="Task log not found") from exc
        except LogFileChangedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if cancelled:
            await _finish_stream_work(run_in_threadpool(download.handle.close))
            raise asyncio.CancelledError
        return _TaskLogDownloadResponse(download)

    @app.websocket("/api/tasks/events")
    async def stream_task_events(
        websocket: WebSocket,
        expected_workspace: Annotated[str | None, Query(max_length=MAX_PATH_CHARS)] = None,
    ) -> None:
        """Push task-list invalidations and keep low-frequency polling as a fallback."""
        rejection = websocket_rejection(websocket)
        if rejection is not None:
            await _close_stream_socket(websocket, *rejection)
            return

        runtime = get_runtime()
        await websocket.accept()
        try:
            stream_root, stream_manager = await _acquire_task_event_context(runtime, expected_workspace)
        except WorkspaceChangedError:
            await _close_stream_socket(websocket, 4409, "Workspace changed")
            return
        except WorkspaceBusyError:
            await _close_stream_socket(websocket, 1013, "Workspace is still loading")
            return

        loop = asyncio.get_running_loop()
        changes: asyncio.Queue[None] = asyncio.Queue(maxsize=1)
        disconnected = asyncio.Event()
        dispatch_lock = threading.Lock()
        change_scheduled = False

        def enqueue_change() -> None:
            nonlocal change_scheduled
            try:
                if not disconnected.is_set() and changes.empty():
                    changes.put_nowait(None)
            finally:
                with dispatch_lock:
                    change_scheduled = False

        def on_change() -> None:
            nonlocal change_scheduled
            # Coalesce before call_soon_threadsafe: a bounded asyncio queue
            # alone cannot bound callbacks waiting for a busy event loop.
            with dispatch_lock:
                if change_scheduled:
                    return
                change_scheduled = True
            try:
                loop.call_soon_threadsafe(enqueue_change)
            except RuntimeError:
                with dispatch_lock:
                    change_scheduled = False

        async def send_events() -> None:
            revision = 0
            # The workspace may switch after context acquisition but before
            # on_change is registered. Validate after subscribing as well.
            if not await run_in_threadpool(runtime.workspace_stream_is_current, stream_root, stream_manager):
                await _close_stream_socket(websocket, 4409, "Workspace changed")
                disconnected.set()
                return
            await websocket.send_json({"type": "ready", "revision": revision})
            while not disconnected.is_set():
                try:
                    await asyncio.wait_for(changes.get(), timeout=TASK_EVENT_HEARTBEAT_SEC)
                    revision += 1
                    payload = {"type": "changed", "revision": revision}
                except asyncio.TimeoutError:
                    payload = {"type": "heartbeat", "revision": revision}

                if not await run_in_threadpool(runtime.workspace_stream_is_current, stream_root, stream_manager):
                    await _close_stream_socket(websocket, 4409, "Workspace changed")
                    disconnected.set()
                    return
                await websocket.send_json(payload)

        async def receive_client_messages() -> None:
            try:
                while True:
                    await websocket.receive_text()
            except WebSocketDisconnect:
                pass
            finally:
                disconnected.set()

        stream_manager.on_change(on_change)
        sender = asyncio.create_task(send_events())
        receiver = asyncio.create_task(receive_client_messages())
        try:
            done, _ = await asyncio.wait(
                {sender, receiver},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                try:
                    task.result()
                except (asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
                    pass
        finally:
            disconnected.set()
            sender.cancel()
            receiver.cancel()
            _, cancelled = await _finish_stream_work(asyncio.gather(sender, receiver, return_exceptions=True))
            stream_manager.off_change(on_change)
            _, release_cancelled = await _finish_stream_work(
                run_in_threadpool(runtime.release_task_event_stream_context, stream_root, stream_manager)
            )
            if cancelled or release_cancelled:
                raise asyncio.CancelledError
            await _close_stream_socket(websocket)

    @app.websocket("/api/tasks/{task_name}/logs/stream")
    async def stream_task_logs(
        websocket: WebSocket,
        task_name: str,
        log_file_name: str | None = Query(default=None, max_length=255),
        offset: int | None = Query(default=None, ge=0),
        log_identity: str | None = Query(default=None, max_length=512),
        log_revision: Annotated[str | None, Query(max_length=128)] = None,
        tail_lines: Annotated[int | None, Query(ge=1, le=MAX_LOG_TAIL_LINES)] = None,
        expected_workspace: Annotated[str | None, Query(max_length=MAX_PATH_CHARS)] = None,
    ) -> None:
        rejection = websocket_rejection(websocket)
        if rejection is not None:
            await _close_stream_socket(websocket, *rejection)
            return

        runtime = get_runtime()

        def load_stream_context() -> tuple[str, str]:
            root, task = runtime.get_task_log_stream_context(
                task_name, **({"workspace_root": expected_workspace} if expected_workspace is not None else {})
            )
            if log_file_name and (
                "/" in log_file_name or "\\" in log_file_name or log_file_name in {".", ".."}
            ):
                raise ValueError("Invalid log filename")
            return root, os.path.normcase(os.path.abspath(str(task["dir"])))

        try:
            # A cold lookup can read task metadata from a remote filesystem.
            stream_root, stream_task_dir = await run_workspace_read(load_stream_context)
        except KeyError:
            await _close_stream_socket(websocket, 4404, "Task not found")
            return
        except WorkspaceChangedError:
            await websocket.accept()
            await _close_stream_socket(websocket, 4409, "Workspace changed")
            return
        except WorkspaceBusyError:
            await websocket.accept()
            await _close_stream_socket(websocket, 1013, "Workspace is still loading")
            return
        except ValueError:
            await websocket.accept()
            await _close_stream_socket(websocket, 4400, "Invalid log file")
            return

        requested_log_name = str(log_file_name or "").strip()
        requested_offset = None if offset is None else max(0, int(offset))
        requested_identity = str(log_identity or "").strip()
        await websocket.accept()
        loop = asyncio.get_running_loop()
        log_emitter.bind_loop(loop)
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=LOG_STREAM_QUEUE_LIMIT)
        disconnected = asyncio.Event()
        close_code = 1000
        tail_wakeup = asyncio.Event()
        dropped_notice_sent = False
        stream_log_name = ""
        stream_offset = 0
        stream_identity = ""
        stream_offsets: dict[str, int] = {}
        stream_initialized = False
        replaying_backlog = requested_offset is not None
        history_end = 0
        pending_initial_chunks: list[tuple[str, dict[str, Any] | None]] = []
        pending_initial_overflow = False
        pending_run_log = ""
        pending_run_chunks: list[tuple[str, dict[str, Any] | None]] = []
        pending_run_chars = 0
        pending_run_overflow = False
        last_emitter_chunk_at = 0.0
        health_sent = False
        last_health_at = 0.0
        read_failures = 0

        def written_byte_length(chunk_text: str, metadata: dict[str, Any] | None) -> int:
            try:
                return max(0, int((metadata or {})["byte_length"]))
            except (KeyError, TypeError, ValueError):
                return len(chunk_text.replace("\r\n", "\n").encode("utf-8", errors="replace"))

        def enqueue_message(message: dict[str, Any]) -> None:
            nonlocal dropped_notice_sent
            try:
                queue.put_nowait(message)
                return
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass

            if not dropped_notice_sent:
                message = {**message, "content": LOG_STREAM_DROPPED_NOTICE + str(message.get("content") or "")}
                dropped_notice_sent = True
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                logger.debug("Dropping live log chunk for %s because websocket queue is full", task_name)

        def on_dispatch_overflow(metadata: dict[str, Any]) -> None:
            nonlocal replaying_backlog, pending_initial_overflow
            if not disconnected.is_set():
                if not stream_initialized and requested_offset is None:
                    if len(pending_initial_chunks) < LOG_STREAM_QUEUE_LIMIT:
                        # Keep the byte boundary even when the very first
                        # live chunk exceeds the dispatch size limit.
                        pending_initial_chunks.append(("", metadata))
                    pending_initial_overflow = True
                replaying_backlog = True
                tail_wakeup.set()

        def on_chunk(chunk_text: str, metadata: dict[str, Any] | None = None) -> None:
            nonlocal last_emitter_chunk_at, stream_offset
            nonlocal replaying_backlog, pending_initial_overflow
            nonlocal pending_run_log, pending_run_chars, pending_run_overflow
            if disconnected.is_set():
                return
            if not stream_initialized:
                if requested_offset is not None:
                    return
                if len(pending_initial_chunks) < LOG_STREAM_QUEUE_LIMIT:
                    pending_initial_chunks.append((chunk_text, metadata))
                else:
                    pending_initial_overflow = True
                return
            if replaying_backlog:
                return
            chunk_log_name = str((metadata or {}).get("log_file_name") or stream_log_name or "")
            if stream_log_name and stream_log_name != QUEUE_LOG_FILENAME and chunk_log_name != stream_log_name:
                return
            last_emitter_chunk_at = time.monotonic()
            if chunk_log_name and stream_log_name == QUEUE_LOG_FILENAME and chunk_log_name != stream_log_name:
                if pending_run_log and chunk_log_name != pending_run_log:
                    return
                # The tailer drains queue.log before switching. Keep ordinary
                # emitter text intact without doing disk I/O in this callback.
                pending_run_log = chunk_log_name
                if not pending_run_overflow:
                    if (len(pending_run_chunks) < LOG_STREAM_QUEUE_LIMIT
                            and pending_run_chars + len(chunk_text) <= LOG_STREAM_PENDING_CHARS):
                        pending_run_chunks.append((chunk_text, metadata))
                        pending_run_chars += len(chunk_text)
                    else:
                        pending_run_chunks.clear()
                        pending_run_chars = 0
                        pending_run_overflow = True
                tail_wakeup.set()
                return
            message = {
                "type": "chunk",
                "task_name": task_name,
                "content": chunk_text,
                "activity": True,
            }
            if chunk_log_name:
                message["log_file_name"] = chunk_log_name
            if stream_identity:
                message["log_identity"] = stream_identity
            offset = (metadata or {}).get("offset")
            if offset is not None:
                try:
                    chunk_offset = max(0, int(offset))
                except (TypeError, ValueError):
                    chunk_offset = None
                if chunk_offset is not None:
                    previous_offset = stream_offsets.get(chunk_log_name, stream_offset)
                    if chunk_offset <= previous_offset:
                        return
                    if chunk_offset - previous_offset != written_byte_length(chunk_text, metadata):
                        replaying_backlog = True
                        tail_wakeup.set()
                        return
                    if chunk_log_name == stream_log_name and queue.full():
                        # Replay from the last enqueued offset after the sender drains.
                        replaying_backlog = True
                        tail_wakeup.set()
                        return
                    stream_offsets[chunk_log_name] = chunk_offset
                    if not chunk_log_name or chunk_log_name == stream_log_name:
                        stream_offset = chunk_offset
                    message["offset"] = chunk_offset
            enqueue_message(message)

        async def mark_healthy() -> None:
            nonlocal health_sent, last_health_at, read_failures
            read_failures = 0
            now = time.monotonic()
            if not health_sent or now - last_health_at >= LOG_STREAM_HEARTBEAT_SEC:
                await queue.put({"type": "heartbeat" if health_sent else "ready", "task_name": task_name})
                health_sent = True
                last_health_at = now

        async def read_logs(**kwargs):
            # A cancelled log read can still be blocked in the kernel. Keep it
            # out of the default executor that asyncio.run joins on shutdown.
            payload = await run_workspace_read(runtime.get_task_logs, task_name, strict=True, **kwargs)
            await mark_healthy()
            return payload

        def read_log_state(log_name: str) -> LogFileState:
            try:
                return LogFileState.from_stat(stat_task_log(stream_task_dir, log_name))
            except FileNotFoundError:
                return LogFileState()

        async def wait_for_tail() -> None:
            try:
                await asyncio.wait_for(tail_wakeup.wait(), timeout=LOG_STREAM_TAIL_INTERVAL_SEC)
            except asyncio.TimeoutError:
                pass

        async def tail_log_file() -> None:
            nonlocal stream_initialized, stream_log_name, stream_offset, stream_identity, replaying_backlog
            nonlocal pending_run_log, pending_run_chars, pending_run_overflow
            nonlocal close_code, read_failures, history_end
            stream_revision = ""
            while not disconnected.is_set():
                tail_wakeup.clear()
                try:
                    if not await run_in_threadpool(runtime.workspace_stream_is_current, stream_root):
                        disconnected.set()
                        break
                    if not stream_initialized:
                        if requested_offset is None:
                            payload = await read_logs(
                                log_file_name=requested_log_name or None,
                                tail_lines=0,
                                include_log_options=not is_standard_log_name(requested_log_name),
                                expected_workspace_root=stream_root,
                                expected_task_dir=stream_task_dir,
                            )
                        else:
                            payload = await read_logs(
                                log_file_name=requested_log_name or None,
                                offset=requested_offset,
                                log_identity=requested_identity or None,
                                log_revision=log_revision,
                                tail_lines=tail_lines,
                                chunk_size=LOG_STREAM_TAIL_CHUNK_SIZE,
                                include_log_options=not is_standard_log_name(requested_log_name),
                                expected_workspace_root=stream_root,
                                expected_task_dir=stream_task_dir,
                            )
                        stream_log_name = str(payload.get("selected_log") or "")
                        stream_offset = max(0, int(payload.get("offset") or 0))
                        stream_identity = str(payload.get("log_identity") or "")
                        stream_revision = str(payload.get("log_revision") or "")
                        history_end = max(stream_offset, int(payload.get("file_size") or 0))
                        if stream_log_name:
                            stream_offset = max(stream_offset, stream_offsets.get(stream_log_name, 0))
                            stream_offsets[stream_log_name] = stream_offset
                            starts = [
                                max(0, int(meta["offset"]) - written_byte_length(text, meta))
                                for text, meta in pending_initial_chunks
                                if meta and meta.get("log_file_name") == stream_log_name
                                and isinstance(meta.get("offset"), int)
                            ]
                            if starts and min(starts) < stream_offset:
                                stream_offset = min(starts)
                                stream_offsets[stream_log_name] = stream_offset
                                replaying_backlog = True
                        content = str(payload.get("content") or "")
                        if requested_offset is not None and (content or payload.get("reset")):
                            await queue.put({
                                "type": "reset" if payload.get("reset") else "chunk",
                                "task_name": task_name,
                                "content": content,
                                "offset": stream_offset,
                                "log_file_name": stream_log_name,
                                "log_identity": stream_identity,
                                "log_revision": stream_revision,
                                "tail_truncated": payload.get("tail_truncated", False),
                                "tail_byte_limited": payload.get("tail_byte_limited", False),
                            })
                        stream_initialized = True
                        if pending_initial_overflow:
                            replaying_backlog = True
                        if not replaying_backlog:
                            for chunk_text, metadata in pending_initial_chunks:
                                on_chunk(chunk_text, metadata)
                        pending_initial_chunks.clear()
                        if stream_log_name and replaying_backlog:
                            continue
                    elif not stream_log_name:
                        payload = await read_logs(
                            tail_lines=0,
                            expected_workspace_root=stream_root,
                            expected_task_dir=stream_task_dir,
                        )
                        selected_log = str(payload.get("selected_log") or "")
                        if selected_log:
                            stream_log_name = selected_log
                            stream_offset = stream_offsets.get(selected_log, 0)
                            stream_identity = ""
                            history_end = 0
                            replaying_backlog = True
                            continue
                    elif stream_log_name:
                        observed = (stream_log_name, stream_offset, stream_identity)
                        try:
                            current = await run_workspace_read(read_log_state, stream_log_name)
                            current_identity, current_size = current.identity, current.size
                        except ValueError:
                            disconnected.set()
                            break
                        if observed != (stream_log_name, stream_offset, stream_identity):
                            # A live callback advanced while the stat was pending.
                            # Its older size must not look like a truncated log.
                            await wait_for_tail()
                            continue
                        identity_changed = bool(
                            stream_identity
                            and current_identity
                            and current_identity != stream_identity
                        )
                        if identity_changed or current_size < stream_offset or current.invalidates(stream_revision):
                            replaying_backlog = True
                            # A new generation needs a fresh view even if it grows again
                            # between the stat and the read. Respect the browser's history window.
                            payload = await read_logs(
                                log_file_name=stream_log_name,
                                offset=0 if tail_lines is None else None,
                                tail_lines=tail_lines,
                                chunk_size=LOG_STREAM_TAIL_CHUNK_SIZE,
                                include_log_options=False,
                                expected_workspace_root=stream_root,
                                expected_task_dir=stream_task_dir,
                            )
                            stream_offset = max(0, int(payload.get("offset") or 0))
                            stream_identity = str(payload.get("log_identity") or current_identity or "")
                            stream_revision = str(payload.get("log_revision") or "")
                            history_end = max(stream_offset, int(payload.get("file_size", current_size)))
                            stream_offsets[stream_log_name] = stream_offset
                            await queue.put({
                                "type": "reset",
                                "task_name": task_name,
                                "content": str(payload.get("content") or ""),
                                "offset": stream_offset,
                                "log_file_name": stream_log_name,
                                "log_identity": stream_identity,
                                "log_revision": stream_revision,
                                "tail_truncated": payload.get("tail_truncated", False),
                                "tail_byte_limited": payload.get("tail_byte_limited", False),
                                "activity": True,
                            })
                            continue
                        stream_revision = current.revision
                        if not stream_identity and current_identity:
                            stream_identity = current_identity
                        if current_size > stream_offset:
                            replaying_backlog = True
                        if pending_run_log and stream_log_name == QUEUE_LOG_FILENAME and current_size <= stream_offset:
                            stream_log_name = pending_run_log
                            stream_offset = stream_offsets.get(stream_log_name, 0)
                            stream_identity = ""
                            stream_revision = ""
                            history_end = 0
                            pending_run_log = ""
                            replaying_backlog = pending_run_overflow
                            for chunk_text, metadata in pending_run_chunks:
                                on_chunk(chunk_text, metadata)
                            pending_run_chunks.clear()
                            pending_run_chars = 0
                            pending_run_overflow = False
                            if replaying_backlog:
                                continue
                            await wait_for_tail()
                            continue
                        emitter_quiet = time.monotonic() - last_emitter_chunk_at >= LOG_STREAM_EMITTER_QUIET_SEC
                        if emitter_quiet or replaying_backlog:
                            switched_log = False
                            if stream_log_name == QUEUE_LOG_FILENAME and current_size <= stream_offset:
                                latest_task = await run_workspace_read(runtime.get_task, task_name, summary=True)
                                if latest_task is None:
                                    disconnected.set()
                                    break
                                if str(latest_task.get("status", "")).lower() != "queued" or not current_identity:
                                    queue_payload = await read_logs(
                                        tail_lines=0,
                                        expected_workspace_root=stream_root,
                                        expected_task_dir=stream_task_dir,
                                    )
                                    selected_log = str(queue_payload.get("selected_log") or stream_log_name)
                                    if selected_log != stream_log_name:
                                        observed = (stream_log_name, stream_offset, stream_identity)
                                        queued = await run_workspace_read(read_log_state, stream_log_name)
                                        if observed != (stream_log_name, stream_offset, stream_identity):
                                            await wait_for_tail()
                                            continue
                                        if pending_run_log:
                                            continue
                                        if queued != current:
                                            replaying_backlog = True
                                            continue
                                        stream_log_name = selected_log
                                        stream_offset = stream_offsets.get(selected_log, 0)
                                        stream_identity = ""
                                        stream_revision = ""
                                        history_end = 0
                                        replaying_backlog = True
                                        switched_log = True
                            if switched_log:
                                continue
                            if not switched_log and current_size > stream_offset:
                                read_offset = stream_offset
                                payload = await read_logs(
                                    log_file_name=stream_log_name,
                                    offset=read_offset,
                                    log_identity=stream_identity or None,
                                    log_revision=stream_revision,
                                    tail_lines=tail_lines,
                                    chunk_size=LOG_STREAM_TAIL_CHUNK_SIZE,
                                    include_log_options=False,
                                    expected_workspace_root=stream_root,
                                    expected_task_dir=stream_task_dir,
                                )
                                selected_log = str(payload.get("selected_log") or stream_log_name)
                                new_offset = max(0, int(payload.get("offset", read_offset)))
                                new_identity = str(payload.get("log_identity") or stream_identity or "")
                                stream_revision = str(payload.get("log_revision") or "")
                                if selected_log != stream_log_name:
                                    stream_log_name = selected_log
                                    stream_offset = new_offset
                                    stream_identity = new_identity
                                    history_end = max(new_offset, int(payload.get("file_size") or 0))
                                    stream_offsets[selected_log] = new_offset
                                elif payload.get("reset"):
                                    stream_offset = new_offset
                                    stream_identity = new_identity
                                    history_end = max(new_offset, int(payload.get("file_size") or 0))
                                    stream_offsets[stream_log_name] = new_offset
                                    await queue.put({
                                        "type": "reset",
                                        "task_name": task_name,
                                        "content": str(payload.get("content") or ""),
                                        "offset": new_offset,
                                        "log_file_name": stream_log_name,
                                        "log_identity": stream_identity,
                                        "log_revision": stream_revision,
                                        "tail_truncated": payload.get("tail_truncated", False),
                                        "tail_byte_limited": payload.get("tail_byte_limited", False),
                                        "activity": True,
                                    })
                                elif new_offset > stream_offset:
                                    content = str(payload.get("content") or "")
                                    stream_offset = new_offset
                                    stream_identity = new_identity
                                    stream_offsets[stream_log_name] = new_offset
                                    if content:
                                        await queue.put({
                                            "type": "chunk",
                                            "task_name": task_name,
                                            "content": content,
                                            "offset": new_offset,
                                            "log_file_name": stream_log_name,
                                            "log_identity": stream_identity,
                                            "log_revision": stream_revision,
                                            "activity": new_offset > history_end,
                                        })
                                if new_offset > read_offset and new_offset < current_size:
                                    continue
                                if new_offset > read_offset and pending_run_log and stream_log_name == QUEUE_LOG_FILENAME:
                                    continue
                            replaying_backlog = False
                    await mark_healthy()
                except WorkspaceChangedError:
                    close_code = 4409
                    disconnected.set()
                    break
                except ValueError:
                    close_code = 4400
                    disconnected.set()
                    break
                except Exception as exc:
                    logger.debug("Log file tail fallback failed for %s: %s", task_name, exc)
                    read_failures += 1
                    if read_failures >= LOG_STREAM_MAX_READ_FAILURES:
                        await queue.put({
                            "type": "error", "task_name": task_name,
                            "detail": "Live log reads failed. Retrying with incremental polling.",
                        })
                        close_code = 1013
                        return

                await wait_for_tail()

        async def watch_client_messages() -> None:
            try:
                while True:
                    await websocket.receive_text()
            except WebSocketDisconnect:
                pass
            finally:
                disconnected.set()

        watcher = asyncio.create_task(watch_client_messages())
        tailer = asyncio.create_task(tail_log_file())
        log_emitter.subscribe(
            task_name,
            on_chunk,
            loop=loop,
            include_metadata=True,
            task_dir=stream_task_dir,
            max_pending_chunks=LOG_STREAM_QUEUE_LIMIT,
            max_pending_chars=LOG_STREAM_PENDING_CHARS,
            on_overflow=on_dispatch_overflow,
        )
        try:
            while not disconnected.is_set():
                try:
                    message = await asyncio.wait_for(queue.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                try:
                    await websocket.send_json(message)
                    if message.get("type") == "error":
                        disconnected.set()
                        break
                except (WebSocketDisconnect, RuntimeError):
                    disconnected.set()
                    break
        except WebSocketDisconnect:
            pass
        finally:
            disconnected.set()
            watcher.cancel()
            tailer.cancel()
            log_emitter.unsubscribe(task_name, on_chunk)
            for task in (watcher, tailer):
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            await _close_stream_socket(websocket, close_code, "Workspace changed" if close_code == 4409 else "")

    @app.post(_UI_SESSION_RECOVERY_PATH)
    def recover_ui_session(request: Request) -> Response:
        """Restore a validated persistent local session without exposing its token."""

        fetch_site = str(request.headers.get("sec-fetch-site", "") or "").lower()
        if fetch_site and fetch_site not in {"same-origin", "same-site", "none"}:
            return JSONResponse(
                {"detail": "Session recovery requires a same-origin request"},
                status_code=403,
            )
        recovery = app.state.session_recovery
        session_token = str(request.cookies.get(app.state.session_cookie_name, "") or "")
        if recovery is None or not recovery.accepts(session_token):
            response = JSONResponse(
                {"detail": "UI session recovery requires a valid local session"},
                status_code=401,
            )
            response.headers["WWW-Authenticate"] = "PyrunsToken"
            return response

        response = JSONResponse({"ok": True})
        _set_session_cookie(
            response,
            request,
            cookie_name=app.state.session_cookie_name,
            token=recovery.cookie_token,
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/system/info")
    def get_system_info() -> dict[str, Any]:
        coordinator = app.state.update_coordinator
        installed_version = __version__
        restart_required = False
        state, scheduled_operation = "unavailable", None
        if coordinator is not None:
            installed_version, restart_required, state, scheduled_operation = coordinator.system_status()
        return {
            "version": __version__,
            "installed_version": installed_version,
            "restart_required": restart_required,
            "instance_id": app.state.instance_id,
            "update_supported": coordinator is not None,
            "restart_supported": coordinator is not None,
            "update_state": state,
            "scheduled_operation": scheduled_operation,
            "last_update": app.state.update_result,
        }

    @app.get("/api/system/update/check")
    def check_pyruns_update() -> dict[str, Any]:
        coordinator = app.state.update_coordinator
        if coordinator is None:
            raise HTTPException(
                status_code=503,
                detail="Update checks are available only in the normal 'pyr ui' server.",
            )
        try:
            installed = coordinator.installed_upgrade_version()
            if installed:
                return {
                    "current_version": __version__,
                    "latest_version": installed,
                    "update_available": True,
                    "operation": "restart",
                }
            return check_latest_version(__version__)
        except (LatestVersionCheckError, UpdateCheckError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/api/system/update", status_code=202)
    def update_pyruns(
        background_tasks: BackgroundTasks,
        payload: SystemUpdateRequest | None = None,
    ) -> dict[str, Any]:
        coordinator = app.state.update_coordinator
        if coordinator is None:
            raise HTTPException(
                status_code=503,
                detail="Full-process updates are available only in the normal 'pyr ui' server.",
            )
        try:
            ready = coordinator.prepare(
                get_runtime(),
                target_version=payload.target_version if payload is not None else "",
                defer_if_busy=bool(payload and payload.defer_if_busy),
            )
        except ActiveTasksError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except UpdateCheckError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if ready:
            background_tasks.add_task(coordinator.trigger_shutdown)
        return {
            "ok": True,
            "instance_id": app.state.instance_id,
            "version": __version__,
            **coordinator.operation_response(),
        }

    @app.post("/api/system/restart", status_code=202)
    def restart_pyruns(
        background_tasks: BackgroundTasks,
        payload: SystemOperationRequest | None = None,
    ) -> dict[str, Any]:
        coordinator = app.state.update_coordinator
        if coordinator is None:
            raise HTTPException(
                status_code=503,
                detail="Full-process restarts are available only in the normal 'pyr ui' server.",
            )
        try:
            ready = coordinator.prepare_restart(
                get_runtime(), defer_if_busy=bool(payload and payload.defer_if_busy),
            )
        except ActiveTasksError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except UpdateCheckError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if ready:
            background_tasks.add_task(coordinator.trigger_shutdown)
        return {
            "ok": True,
            "instance_id": app.state.instance_id,
            "version": __version__,
            **coordinator.operation_response(),
        }

    @app.delete("/api/system/update/pending/{operation_id}")
    def cancel_scheduled_operation(operation_id: Annotated[str, PathParam(min_length=32, max_length=32)]) -> dict[str, bool]:
        coordinator = app.state.update_coordinator
        if coordinator is None:
            raise HTTPException(status_code=503, detail="This Pyruns interface does not support scheduled updates.")
        if not coordinator.cancel_scheduled_operation(operation_id):
            raise HTTPException(status_code=409, detail="The scheduled Pyruns operation already changed or started.")
        return {"ok": True}

    @app.get("/api/system/metrics")
    def get_metrics(
        include_processes: bool = False,
        detail: bool = False,
    ) -> dict[str, Any]:
        metrics = get_runtime().get_metrics(
            include_processes=include_processes,
            detail=detail,
        )
        return {**metrics, "host": socket.gethostname()}

    @app.get("/api/system/metrics/cpu")
    def get_cpu_core_metrics() -> dict[str, Any]:
        return get_runtime().metrics_sampler.sample_cpu_details()

    @app.get("/api/system/metrics/memory")
    def get_memory_details() -> dict[str, int | None]:
        return get_runtime().metrics_sampler.sample_memory_details()

    @app.get("/api/system/metrics/memory/processes")
    def get_memory_processes() -> list[dict[str, Any]]:
        return get_runtime().metrics_sampler.top_memory_processes()

    @app.get("/api/system/metrics/cpu/processes")
    def get_busy_processes() -> list[dict[str, Any]]:
        return get_runtime().metrics_sampler.top_cpu_processes()

    @app.get("/api/system/metrics/devices/{kind}")
    def get_device_activity(kind: Literal["network", "disk"], initial: bool = False) -> dict[str, Any]:
        return get_runtime().metrics_sampler.device_activity(kind, initial=initial)

    @app.get("/api/system/metrics/host")
    def get_host_details() -> dict[str, Any]:
        return get_runtime().metrics_sampler.host_details()

    @app.get("/api/system/metrics/host/temperatures")
    def get_host_temperatures() -> list[dict[str, Any]]:
        return get_runtime().metrics_sampler.temperatures()

    @app.get("/api/system/metrics/disk-io")
    def get_disk_io(counters_only: bool = False) -> dict[str, Any] | None:
        return get_runtime().metrics_sampler.sample_disk_io(counters_only=counters_only)

    @app.get("/api/system/metrics/filesystems")
    def get_local_filesystems() -> list[dict[str, Any]]:
        return get_runtime().metrics_sampler.local_filesystems()

    @app.get("/api/system/processes")
    def get_process_snapshot() -> list[dict[str, Any]]:
        return get_runtime().metrics_sampler.process_snapshot()

    @app.get("/api/system/processes/{pid}")
    def get_process_details(pid: int) -> dict[str, Any]:
        try:
            return get_runtime().get_process_details(pid)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if dist_dir is not None:

        @app.get("/{full_path:path}")
        def serve_frontend(full_path: str) -> FileResponse:
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="Not Found")

            requested: Path | None = None
            inside_static = False
            try:
                requested = (dist_dir / full_path).resolve()
                inside_static = os.path.commonpath([str(requested), str(dist_dir)]) == str(dist_dir)
            except (OSError, ValueError):
                inside_static = False

            if (
                full_path
                and inside_static
                and requested is not None
                and requested != dist_dir / "index.html"
                and requested.is_file()
            ):
                return FileResponse(requested, media_type=_frontend_media_type(requested))
            return FileResponse(
                dist_dir / "index.html",
                media_type="text/html",
                headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
            )

    else:

        @app.get("/{full_path:path}")
        def serve_frontend_fallback(full_path: str) -> HTMLResponse:
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="Not Found")
            return HTMLResponse(_fallback_frontend_html(), headers={"Cache-Control": "no-store"})

    return app


def _request_server_shutdown() -> None:
    """Deliver the same graceful stop signal used by Ctrl+C."""

    signal.raise_signal(signal.SIGINT)


def main(
    *,
    reload: bool = False,
    open_browser: bool | None = None,
    start_path: str = "/",
    port: int | None = None,
    access_token: str | None = None,
    session_state_path: str | None = None,
    session_scope_value: str | None = None,
) -> None:
    """Launch the unified Pyruns API and frontend server."""
    runtime = PyrunsRuntime()
    runtime.detached_task_runs = not reload
    token = str(access_token or secrets.token_urlsafe(32))
    update_coordinator = None if reload else UiUpdateCoordinator(
        _request_server_shutdown,
        current_version=__version__,
    )
    previous_token = os.environ.get(_UI_TOKEN_ENV) if reload else None
    previous_cookie_nonce = os.environ.get(_UI_COOKIE_NONCE_ENV) if reload else None
    previous_session_state = os.environ.get(_UI_SESSION_STATE_ENV) if reload else None
    previous_session_scope = os.environ.get(_UI_SESSION_SCOPE_ENV) if reload else None
    if reload:
        # Uvicorn's reload child creates the app from an import string and must
        # receive the token out of process. Normal single-process startup passes
        # it directly and must not expose it through the server environment.
        os.environ[_UI_TOKEN_ENV] = token
    resolved_session_state_path = str(session_state_path or "")
    resolved_session_scope = str(session_scope_value or "")
    try:
        host = "127.0.0.1"
        explicit_port = port is not None
        configured_port = int(port if explicit_port else runtime.settings.get("ui_port", DEFAULT_UI_PORT))
        try:
            port = (
                find_available_port(configured_port, host=host, max_attempts=0)
                if explicit_port
                else find_available_port(configured_port, host=host)
            )
        except RuntimeError as exc:
            if explicit_port:
                raise RuntimeError(
                    f"UI port {configured_port} is already in use; choose another with --port"
                ) from exc
            raise
        if port != configured_port:
            print(
                f"[pyruns] Port {configured_port} is busy; using {port} instead.",
                flush=True,
            )
        cookie_nonce = _session_cookie_nonce_for_port(port)
        try:
            runtime_root = getattr(runtime, "root_dir", "")
            if not isinstance(runtime_root, (str, os.PathLike)):
                runtime_root = ""
            if not resolved_session_scope:
                resolved_session_scope = session_scope(
                    cookie_nonce=cookie_nonce,
                    workspace=str(runtime_root or ""),
                )
            if not resolved_session_state_path:
                resolved_session_state_path = default_session_state_path(
                    port=port,
                    workspace=str(runtime_root or ""),
                )
        except (OSError, RuntimeError, ValueError):
            resolved_session_state_path = ""
        if reload:
            os.environ[_UI_COOKIE_NONCE_ENV] = cookie_nonce
            if resolved_session_state_path:
                os.environ[_UI_SESSION_STATE_ENV] = resolved_session_state_path
            else:
                os.environ.pop(_UI_SESSION_STATE_ENV, None)
            if resolved_session_scope:
                os.environ[_UI_SESSION_SCOPE_ENV] = resolved_session_scope
            else:
                os.environ.pop(_UI_SESSION_SCOPE_ENV, None)
        url = f"http://{host}:{port}{start_path}"
        authenticated_url = _url_with_access_token(url, token)
        print(f"[pyruns] UI: {authenticated_url}", flush=True)
        should_open_browser = (
            not reload and _can_open_browser_from_environment()
            if open_browser is None
            else open_browser
        )
        if should_open_browser:
            _schedule_browser_open(authenticated_url)
        else:
            print(
                "[pyruns] Browser auto-open disabled; open the URL manually.",
                flush=True,
            )
        uvicorn.run(
            "pyruns.web.app:create_app"
            if reload
            else create_app(
                runtime,
                access_token=token,
                session_cookie_nonce=cookie_nonce,
                session_state_path=resolved_session_state_path or None,
                session_scope_value=resolved_session_scope or None,
                update_coordinator=update_coordinator,
            ),
            host=host,
            port=port,
            reload=reload,
            factory=reload,
            proxy_headers=False,
            access_log=False,
            log_level="warning",
            timeout_graceful_shutdown=10,
        )
    finally:
        if update_coordinator is not None:
            update_coordinator.close()
        if reload:
            if previous_token is None:
                os.environ.pop(_UI_TOKEN_ENV, None)
            else:
                os.environ[_UI_TOKEN_ENV] = previous_token
            if previous_cookie_nonce is None:
                os.environ.pop(_UI_COOKIE_NONCE_ENV, None)
            else:
                os.environ[_UI_COOKIE_NONCE_ENV] = previous_cookie_nonce
            if previous_session_state is None:
                os.environ.pop(_UI_SESSION_STATE_ENV, None)
            else:
                os.environ[_UI_SESSION_STATE_ENV] = previous_session_state
            if previous_session_scope is None:
                os.environ.pop(_UI_SESSION_SCOPE_ENV, None)
            else:
                os.environ[_UI_SESSION_SCOPE_ENV] = previous_session_scope
        shutdown = getattr(runtime, "shutdown", None)
        if callable(shutdown):
            shutdown()
    if update_coordinator is not None and update_coordinator.requested:
        inherited_session_state = os.environ.get(_UI_SESSION_STATE_ENV)
        inherited_session_scope = os.environ.get(_UI_SESSION_SCOPE_ENV)
        if resolved_session_state_path and resolved_session_scope:
            os.environ[_UI_SESSION_STATE_ENV] = resolved_session_state_path
            os.environ[_UI_SESSION_SCOPE_ENV] = resolved_session_scope
        else:
            os.environ.pop(_UI_SESSION_STATE_ENV, None)
            os.environ.pop(_UI_SESSION_SCOPE_ENV, None)
        try:
            handoff = update_coordinator.handoff()
            if handoff["operation"] == "restart":
                restart_ui_after_handoff(
                    port=int(port),
                    token=token,
                    previous_version=__version__,
                    installed_version=str(handoff["target_version"]),
                )
            else:
                replace_process_with_updater(
                    port=int(port),
                    token=token,
                    previous_version=__version__,
                    target_version=str(handoff["target_version"]),
                )
        finally:
            if inherited_session_state is None:
                os.environ.pop(_UI_SESSION_STATE_ENV, None)
            else:
                os.environ[_UI_SESSION_STATE_ENV] = inherited_session_state
            if inherited_session_scope is None:
                os.environ.pop(_UI_SESSION_SCOPE_ENV, None)
            else:
                os.environ[_UI_SESSION_SCOPE_ENV] = inherited_session_scope


def _parse_main_options(args: list[str]) -> tuple[int | None, bool | None]:
    """Parse UI launch options for ``python -m pyruns.web.app``."""

    parser = argparse.ArgumentParser(prog="python -m pyruns.web.app")
    parser.add_argument("-p", "--port", type=_parse_port_value)
    browser = parser.add_mutually_exclusive_group()
    browser.add_argument("--browser", dest="open_browser", action="store_true")
    browser.add_argument("--no-browser", dest="open_browser", action="store_false")
    parser.set_defaults(open_browser=None)
    options = parser.parse_args(args)
    return options.port, options.open_browser


def _parse_port_value(raw: str) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"invalid port: {raw}") from exc
    if value < 1 or value > 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return value


if __name__ == "__main__":
    main_port, main_open_browser = _parse_main_options(sys.argv[1:])
    production_restart = _env_truthy(UI_PRODUCTION_RESTART_ENV)
    restart_token = os.environ.pop(_UI_TOKEN_ENV, None) if production_restart else None
    restart_session_state = (
        os.environ.pop(_UI_SESSION_STATE_ENV, None) if production_restart else None
    )
    restart_session_scope = (
        os.environ.pop(_UI_SESSION_SCOPE_ENV, None) if production_restart else None
    )
    if not restart_session_state or not restart_session_scope:
        restart_session_state = None
        restart_session_scope = None
    if production_restart:
        os.environ.pop(UI_PRODUCTION_RESTART_ENV, None)
    try:
        main(
            reload=not production_restart,
            port=main_port,
            open_browser=main_open_browser,
            access_token=restart_token,
            session_state_path=restart_session_state,
            session_scope_value=restart_session_scope,
        )
    except RuntimeError as exc:
        print(f"pyruns: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
