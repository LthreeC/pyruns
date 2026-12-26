"""Low-level log file I/O helpers used by the Monitor and log endpoints."""

from __future__ import annotations

import codecs
import locale
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable
from typing import BinaryIO, NamedTuple, Tuple


logger = logging.getLogger(__name__)
_COPY_BYTES = 64 * 1024
_COPY_INTERVAL = 0.025
_FINAL_SYNC_TIMEOUT = 2.0
_MIN_SPOOL_FREE_BYTES = 64 * 1024 * 1024


def _decode_mount_path(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def _path_under(path: str, directory: str) -> bool:
    return path == directory or path.startswith(directory.rstrip("/") + "/")


def _is_active_nfs_export(path: str) -> bool:
    """An NFS server can recall delegations on its own local filesystem."""
    try:
        with open("/proc/fs/nfsd/exports", encoding="utf-8", errors="surrogateescape") as exports:
            for line in exports:
                fields = line.split()
                if fields and fields[0].startswith("/") and _path_under(path, _decode_mount_path(fields[0])):
                    return True
    except OSError:
        # The process may be in a namespace without the NFS server interface.
        pass
    return False


def nfs_log_spool_directories(log_path: str, workspace_dir: str) -> tuple[str, ...] | None:
    """Return local candidates in preference order, or None for an ordinary workspace."""
    if not sys.platform.startswith("linux"):
        return None
    mounts: list[tuple[str, str]] = []
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as handle:
            for line in handle:
                left, separator, right = line.partition(" - ")
                if not separator:
                    continue
                mount = _decode_mount_path(left.split()[4])
                mounts.append((mount, right.split()[0]))
    except OSError:
        return None

    def filesystem(path: str) -> str:
        matches = [(len(mount), kind) for mount, kind in mounts if _path_under(path, mount)]
        return max(matches, default=(0, ""))[1]

    log_path = os.path.realpath(log_path)
    if filesystem(log_path) not in {"nfs", "nfs4"} and not _is_active_nfs_export(log_path):
        return None
    from pyruns.utils.settings import read_settings

    setting = read_settings(workspace_dir)["nfs_log_spool"]
    if setting == "workspace":
        return ()
    if setting == "auto":
        candidates = (os.environ.get("TMPDIR", ""), "/var/tmp", "/tmp")
    elif isinstance(setting, str) and os.path.isabs(setting):
        candidates = (setting,)
    else:
        raise ValueError("nfs_log_spool expects auto, workspace, or an absolute scratch directory")

    usable = []
    for directory in dict.fromkeys(candidates):
        if not os.path.isabs(directory):
            continue
        directory = os.path.realpath(directory)
        if filesystem(directory) in {"", "nfs", "nfs4", "cifs", "smb3"} or _is_active_nfs_export(directory):
            continue
        try:
            if shutil.disk_usage(directory).free >= _MIN_SPOOL_FREE_BYTES:
                usable.append(directory)
        except OSError:
            continue
    if not usable:
        logger.warning("No usable local log scratch with 64 MiB free; writing directly to %s", log_path)
    return tuple(usable)


class RunLogMirror:
    """Copy an append-only local log without making output producers wait for NFS."""

    def __init__(
        self, directory: str, task_name: str, run_index: int,
        destination: Callable[[], str], emit: Callable[[str, int, int], None],
    ) -> None:
        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", task_name)[:48]
        fd, self.path = tempfile.mkstemp(prefix=f"pyruns-{safe_name}-run{run_index}-", suffix=".log", dir=directory)
        # Creating an empty inode can succeed even when the first data block is
        # denied by the filesystem or the user's quota. Check before spawning.
        try:
            with os.fdopen(fd, "wb") as probe:
                probe.write(b"\0")
                probe.flush()
                os.fsync(probe.fileno())
                probe.truncate(0)
        except OSError:
            os.unlink(self.path)
            raise
        self._changed = threading.Event()
        self._sealed = threading.Event()
        self._stop = threading.Event()
        self._copied = False
        self._thread = threading.Thread(target=self._copy, args=(destination, emit), name="pyruns-run-log", daemon=True)
        self._thread.start()

    def notify(self) -> None:
        self._changed.set()

    def _copy(self, destination: Callable[[], str], emit: Callable[[str, int, int], None]) -> None:
        try:
            self._changed.wait()
            if self._sealed.is_set() and os.stat(self.path).st_size == 0:
                self._copied = True
                return
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            offset = emitted = 0
            with open(self.path, "rb") as source, open(destination(), "xb", buffering=0) as target:
                while not self._stop.is_set():
                    self._changed.wait()
                    # Coalesce bursts of terminal output into larger writes.
                    self._sealed.wait(_COPY_INTERVAL)
                    self._changed.clear()
                    sealed = self._sealed.is_set()
                    while not self._stop.is_set() and (data := source.read(_COPY_BYTES)):
                        sent = 0
                        while sent < len(data):
                            try:
                                target.seek(offset + sent)
                                size = target.write(data[sent:])
                                if not size:
                                    raise OSError("No bytes written to the shared run log")
                                sent += size
                            except OSError:
                                if self._stop.wait(0.2):
                                    return
                        offset += sent
                        text = decoder.decode(data)
                        if text:
                            end = offset - len(decoder.getstate()[0])
                            emit(text, end, end - emitted)
                            emitted = end
                    if sealed and not self._stop.is_set():
                        text = decoder.decode(b"", final=True)
                        if text:
                            emit(text, offset, offset - emitted)
                        os.fsync(target.fileno())
                        break
                else:
                    return
            self._copied = True
        except (OSError, ValueError) as exc:
            logger.warning("Could not synchronize run log to the shared workspace: %s", exc)

    def finish(self) -> None:
        """Remove the local copy only after the complete shared log is durable."""
        self._sealed.set()
        self.notify()
        self._thread.join(_FINAL_SYNC_TIMEOUT)
        if self._copied:
            try:
                os.unlink(self.path)
            except OSError as exc:
                logger.debug("Could not remove synchronized log copy %s: %s", self.path, exc)
        else:
            self._stop.set()
            self.notify()
            logger.warning("The complete local run log is retained at %s", self.path)


def _log_decode_candidates() -> list[str]:
    """Return preferred encodings for persisted log files."""

    candidates = ["utf-8-sig", "utf-8"]
    preferred = str(locale.getpreferredencoding(False) or "").strip()
    if preferred and preferred.lower() not in {item.lower() for item in candidates}:
        candidates.append(preferred)

    if os.name == "nt":
        for encoding in ("gbk", "cp936", "cp65001"):
            if encoding.lower() not in {item.lower() for item in candidates}:
                candidates.append(encoding)

    return candidates


def _decode_with_encoding(data: bytes, encoding: str, *, errors: str = "strict") -> str | None:
    """Decode ``data`` with one encoding, returning ``None`` when it fails."""

    try:
        return data.decode(encoding, errors=errors)
    except (LookupError, UnicodeDecodeError):
        return None


def decode_log_bytes(data: bytes) -> str:
    """Decode raw log bytes with UTF-8 first and sensible Windows fallbacks."""

    if not data:
        return ""

    for encoding in _log_decode_candidates():
        text = _decode_with_encoding(data, encoding)
        if text is not None:
            return text

    utf8_replace = _decode_with_encoding(data, "utf-8", errors="replace") or ""
    # Tail reads can start mid-codepoint; prefer UTF-8 when only a few bytes break.
    if utf8_replace.count("\ufffd") <= max(2, len(data) // 2048):
        return utf8_replace

    fallback_candidates: list[tuple[int, int, str]] = []
    for rank, encoding in enumerate(_log_decode_candidates()):
        text = _decode_with_encoding(data, encoding, errors="replace")
        if text is not None:
            fallback_candidates.append((text.count("\ufffd"), rank, text))

    if fallback_candidates:
        fallback_candidates.sort(key=lambda item: (item[0], item[1]))
        return fallback_candidates[0][2]

    return data.decode("utf-8", errors="replace")


class LogFileState(NamedTuple):
    identity: str = ""
    size: int = 0
    revision: str = ""

    @classmethod
    def from_stat(cls, info: os.stat_result) -> LogFileState:
        identity = f"{info.st_dev:x}:{info.st_ino:x}" if info.st_ino else ""
        # On Windows 3.12+, stat and fstat can report different meanings of
        # ctime for the same file. Birth time is consistent across both calls.
        change_time = info.st_ctime_ns
        if os.name == "nt":
            change_time = getattr(info, "st_birthtime_ns", change_time)
        # Include size so an append can be distinguished from a same-size rewrite.
        # Nanoseconds travel as text to preserve precision in JavaScript.
        return cls(identity, info.st_size, f"{info.st_size}:{info.st_mtime_ns}:{change_time}")

    def invalidates(self, previous_revision: str | None, *, resume_offset: int = 0) -> bool:
        if not previous_revision or not self.revision or self.revision == previous_revision:
            return False
        try:
            previous_size = int(previous_revision.split(":", 1)[0])
        except ValueError:
            return False
        # Equal-size rewrites and truncations invalidate already displayed bytes.
        # Emitter-only bytes beyond the last disk snapshot also need validation on reconnect.
        return self.size <= previous_size or previous_size < resume_offset


def stat_log_file(filepath: str, *, strict: bool = False) -> LogFileState:
    """Sample identity, length and revision together, including on shared storage."""

    try:
        stat_result = os.stat(filepath)
    except FileNotFoundError:
        return LogFileState()
    except OSError:
        if strict:
            raise
        return LogFileState()

    return LogFileState.from_stat(stat_result)


def log_file_identity(filepath: str, *, strict: bool = False) -> str:
    """Return a stable, opaque identity for one concrete log file."""
    return stat_log_file(filepath, strict=strict).identity


def normalize_log_newlines(text: str) -> str:
    """Leave terminal/log text unchanged; xterm handles end-of-line rendering."""

    return text or ""


def append_log(log_path: str, message: str) -> None:
    """Append text to a log file safely."""

    try:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(message)
    except Exception:
        pass


def read_log(log_path: str) -> str:
    """Read the full decoded log content from disk."""

    if not os.path.exists(log_path):
        return ""

    try:
        with open(log_path, "rb") as handle:
            return normalize_log_newlines(decode_log_bytes(handle.read()))
    except Exception:
        return ""


def read_log_chunk(log_path: str, offset: int) -> Tuple[str, int]:
    """Read new content from log file starting at ``offset``."""

    if not os.path.exists(log_path):
        return "", 0

    try:
        size = os.path.getsize(log_path)
        if size < offset:
            offset = 0

        with open(log_path, "rb") as handle:
            handle.seek(offset)
            new_bytes = handle.read()
            new_offset = handle.tell()

        if not new_bytes:
            return "", new_offset

        return normalize_log_newlines(decode_log_bytes(new_bytes)), new_offset
    except Exception:
        return "", offset


def read_last_bytes(log_path: str, n_bytes: int = 10000, *, strict: bool = False) -> Tuple[str, int]:
    """Read the last ``n_bytes`` from a log file."""

    try:
        with open(log_path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            start = max(0, size - max(0, n_bytes))
            handle.seek(start)
            # An active writer may append after the size snapshot. Leave those
            # bytes for the next chunk, with an offset matching this read.
            data = handle.read(size - start)
            content = normalize_log_newlines(decode_log_bytes(data))
            new_offset = start + len(data)
            if len(data) < size - start:
                new_offset = min(new_offset, os.fstat(handle.fileno()).st_size) if data else 0
            return content, new_offset
    except Exception:
        if strict:
            raise
        return "", 0


def read_last_lines(
    log_path: str, max_lines: int = 10000, max_bytes: int | None = None, *, strict: bool = False,
) -> Tuple[str, int]:
    """Read up to the last ``max_lines`` LF-delimited log lines."""
    content, offset, _, _ = read_log_tail(log_path, max_lines, max_bytes, strict=strict)
    return content, offset


def read_log_tail(
    log_path: str, max_lines: int, max_bytes: int | None, *, strict: bool = False,
) -> tuple[str, int, bool, bool]:
    """Return text, its end offset, and flags for omitted history and the byte cap."""
    preview = read_log_preview(log_path, max_lines, max_bytes, strict=strict)
    return preview.content, preview.offset, preview.truncated, preview.byte_limited


class LogPreview(NamedTuple):
    content: str = ""
    offset: int = 0
    truncated: bool = False
    byte_limited: bool = False
    identity: str = ""
    revision: str = ""
    file_revision: str = ""


def read_log_preview(
    log_path: str, max_lines: int, max_bytes: int | None, *, known_revision: str | None = None, strict: bool = False,
) -> LogPreview:
    """Revalidate a requested tail against the open file before reading its bytes."""

    try:
        max_lines = max(0, int(max_lines))
        byte_limit = None if max_bytes is None else max(1, int(max_bytes))
        block_size = 64 * 1024
        chunks: list[bytes] = []
        remaining_breaks = max_lines
        bytes_read = 0

        with open(log_path, "rb") as handle:
            stat = os.fstat(handle.fileno())
            size = stat.st_size
            state = LogFileState.from_stat(stat)
            identity = state.identity
            file_revision = state.revision
            revision = ""
            if known_revision is not None and identity:
                # Preview validators always come from an open handle, so they can
                # also detect edits that preserve mtime where fstat exposes them.
                revision = f"{identity}:{size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}:{max_lines}:{byte_limit}"
                if known_revision == revision:
                    return LogPreview(offset=size, identity=identity, revision=revision, file_revision=file_revision)
            if size <= 0 or max_lines == 0:
                return LogPreview(offset=size, identity=identity, revision=revision, file_revision=file_revision)
            position = size
            while position > 0 and (byte_limit is None or bytes_read < byte_limit):
                read_size = min(block_size, position)
                if byte_limit is not None:
                    read_size = min(read_size, byte_limit - bytes_read)
                position -= read_size
                handle.seek(position)
                chunk = handle.read(read_size)
                shortened = len(chunk) < read_size
                if shortened:
                    # A concurrent truncation invalidates the later blocks
                    # already read. Keep a bounded cursor for the next chunk.
                    size = min(position + len(chunk), os.fstat(handle.fileno()).st_size) if chunk else 0
                    chunks.clear()
                    remaining_breaks = max_lines
                if not chunks and chunk.endswith(b"\n"):
                    remaining_breaks += 1
                breaks = chunk.count(b"\n")
                if breaks >= remaining_breaks:
                    start = len(chunk.rsplit(b"\n", remaining_breaks)[0]) + 1
                    chunks.append(chunk[start:])
                    break
                chunks.append(chunk)
                if shortened:
                    break
                bytes_read += len(chunk)
                remaining_breaks -= breaks
                # Estimate the next read from actual line density. A long line
                # with no delimiters grows the block without a syscall per 64 KiB.
                estimate = remaining_breaks * len(chunk) // breaks + 1 if breaks else block_size * 2
                block_size = min(512 * 1024, max(64 * 1024, estimate))

            if revision:
                end_stat = os.fstat(handle.fileno())
                if (end_stat.st_size, end_stat.st_mtime_ns, end_stat.st_ctime_ns) != (
                    stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
                ):
                    revision = ""
        data = b"".join(reversed(chunks))
        omitted = size > len(data)
        byte_limited = omitted and byte_limit is not None and len(data) >= byte_limit
        return LogPreview(normalize_log_newlines(decode_log_bytes(data)), size, omitted, byte_limited,
                          identity, revision, file_revision)
    except Exception:
        if strict:
            raise
        return LogPreview()


def _complete_log_character(handle, chunk: bytes, remaining: int) -> bytes:
    """Keep a byte-limited read from ending inside a decoded character."""

    if not chunk or chunk[-1] < 0x80:
        return chunk
    extra = None
    for encoding in _log_decode_candidates():
        try:
            decoder = codecs.getincrementaldecoder(encoding)()
            decoder.decode(chunk, final=False)
            pending = decoder.getstate()[0]
        except (LookupError, UnicodeDecodeError):
            continue
        if not pending:
            return chunk
        complete_bytes = len(chunk) - len(pending)
        if complete_bytes:
            return chunk[:complete_bytes]
        # Very small chunk limits need a bounded read ahead to make progress.
        if extra is None:
            extra = handle.read(min(3, remaining))
        invalid_sequence = False
        for index, next_byte in enumerate(extra):
            try:
                decoder.decode(bytes((next_byte,)), final=False)
            except UnicodeDecodeError:
                invalid_sequence = True
                break
            if not decoder.getstate()[0]:
                return chunk + extra[:index + 1]
        if not invalid_sequence:
            return b""
    return chunk


def read_log_block(
    handle: BinaryIO, offset: int, file_size: int, max_bytes: int, *, prefer_lines: bool = True,
) -> tuple[str, int]:
    """Read up to the snapshot end, leaving any incomplete character for the next read."""
    if offset >= file_size:
        return "", file_size
    handle.seek(offset)
    chunk = handle.read(min(max_bytes, file_size - offset))
    if not chunk:
        return "", offset
    if prefer_lines and offset + len(chunk) < file_size:
        last_newline = chunk.rfind(b"\n")
        if last_newline != -1:
            chunk = chunk[:last_newline + 1]
    chunk = _complete_log_character(handle, chunk, file_size - offset - len(chunk))
    return normalize_log_newlines(decode_log_bytes(chunk)), offset + len(chunk)


def safe_read_log(filepath: str, offset: int, max_bytes: int = 50000, *, strict: bool = False) -> Tuple[str, int]:
    """Read a bounded chunk, allowing up to three extra bytes for one character."""

    try:
        file_size = os.path.getsize(filepath)
        if offset >= file_size:
            return "", file_size

        with open(filepath, "rb") as handle:
            return read_log_block(handle, offset, file_size, max_bytes)
    except OSError:
        if strict:
            raise
        return "", offset
