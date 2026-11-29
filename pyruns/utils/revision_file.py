"""Atomic read/modify/write of a regular file, without a process holding a lock."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from collections.abc import Callable
from uuid import uuid4

from pyruns.utils.file_boundary import extended_io_path
from pyruns.utils.file_io import atomic_create_bytes, read_bounded_bytes, regular_file_opener


_HEAD = re.compile(r"current-(?:base-[0-9a-f]{32}|([0-9a-f]{32})-([0-9a-f]{64})-(-?\d+)-(\d+))\Z")


def _move_revision(source: str, target: str, *, replace: bool = True) -> None:
    if os.name == "nt":
        from pyruns.utils.windows_rename import rename_once

        rename_once(source, target, replace=replace)
    else:
        (os.replace if replace else os.rename)(source, target)


class RevisionFile:
    """Move one versioned directory entry to commit an already complete draft.

    The source name uniquely identifies the input revision. A second writer
    cannot move that same name and must recompute its change from the winner.
    Any writer can install the winning draft at the ordinary file path. Its
    source name can be consumed only once, so a late writer cannot roll it back.
    """

    def __init__(self, path: str, max_bytes: int, *, empty_document: bytes | None = None):
        self.path = path
        self.directory = extended_io_path(f"{path}.revisions")
        self.max_bytes = max_bytes
        self.empty_document = empty_document

    def _head(self) -> str:
        from pyruns.utils.info_io import validate_workspace_directory

        try:
            os.lstat(self.directory)
            validate_workspace_directory(self.directory)
            with os.scandir(self.directory) as entries:
                heads = [entry.name for entry in entries if _HEAD.fullmatch(entry.name)]
        except FileNotFoundError:
            return ""
        if len(heads) != 1:
            raise BlockingIOError(f"Could not see one current revision for {self.path}")
        return heads[0]

    def _initialize(self) -> None:
        directory = os.path.join(os.path.dirname(self.directory) or ".", f".pyruns-revision-{uuid4().hex}")
        os.mkdir(directory, 0o700)
        initial = os.path.join(directory, f"current-base-{uuid4().hex}")
        ignore = os.path.join(directory, ".gitignore")
        try:
            with open(initial, "xb"):
                pass
            with open(ignore, "xb") as handle:
                handle.write(b"*\n")
            try:
                os.rename(directory, self.directory)
            except OSError:
                if not self._head():
                    raise
        finally:
            try:
                os.unlink(initial)
                os.unlink(ignore)
                os.rmdir(directory)
            except FileNotFoundError:
                pass

    def _read(self, path: str) -> tuple[bytes, os.stat_result]:
        try:
            with open(extended_io_path(path), "rb", opener=regular_file_opener) as handle:
                data = read_bounded_bytes(handle, self.max_bytes + 1)
                info = os.fstat(handle.fileno())
        except PermissionError as exc:
            if os.name != "nt":
                raise
            # The CRT reports sharing violations as EACCES while the short
            # rename handle still has DELETE access to the newly moved name.
            raise BlockingIOError(f"Could not read the current revision of {self.path}: {exc}") from exc
        if len(data) > self.max_bytes:
            raise ValueError(f"File is too large (max {self.max_bytes} bytes): {self.path}")
        return data, info

    def _draft(self, revision: str) -> str:
        return os.path.join(self.directory, f"draft-{revision}")

    def _prepared_draft(self, revision: str) -> str:
        from pyruns.utils.info_io import validate_workspace_file

        draft = self._draft(revision)
        os.lstat(draft)
        # A concurrent installer can move the opened file to the ordinary
        # document path while Windows is resolving its final name.
        validate_workspace_file(draft, os.path.dirname(self.directory) or ".", label="Prepared revision")
        return draft

    def _install(self, draft: str) -> None:
        from pyruns.utils.info_io import _replace_with_retry

        _replace_with_retry(draft, self.path, _move_revision)

    def _snapshot(self, head: str) -> bytes | None:
        revision, digest, timestamp, inode = None, None, None, None
        if match := _HEAD.fullmatch(head):
            revision, digest, timestamp, inode = match.groups()
        if revision:
            try:
                self._install(self._prepared_draft(revision))
            except FileNotFoundError:
                pass
        try:
            data, info = self._read(self.path)
        except FileNotFoundError:
            if revision and self.empty_document is not None:
                # Confirm a manual reset with an atomic no-replace operation.
                # An NFS reader may see a stale negative lookup after publication.
                if not atomic_create_bytes(extended_io_path(self.path), self.empty_document):
                    raise BlockingIOError(f"Waiting for the current revision of {self.path}") from None
                return self.empty_document
            return None
        if (
            timestamp and inode and (not int(inode) or info.st_ino != int(inode))
            and info.st_mtime_ns <= int(timestamp) and hashlib.sha256(data).hexdigest() != digest
        ):
            # The reference may invalidate a cached predecessor on a shared mount.
            raise BlockingIOError(f"Waiting for the current revision of {self.path}")
        return data

    def read_pending(self) -> bytes | None:
        match = _HEAD.fullmatch(self._head())
        if match is not None and (revision := match[1]):
            try:
                return self._read(self._prepared_draft(revision))[0]
            except FileNotFoundError:
                pass
        return None

    def edit(self, change: Callable[[bytes | None], bytes | None], *, timeout: float = 5.0) -> None:
        """Commit updated bytes. The edit callback can run again on contention."""
        deadline = time.monotonic() + timeout
        while True:
            unreadable = False
            try:
                head = self._head()
                old = self._snapshot(head)
                new = change(old)
                if new is None or new == old:
                    return
                if not head:
                    self._initialize()
                elif self._publish(head, new):
                    return
            except BlockingIOError:
                unreadable = True
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Could not update {self.path}: concurrent changes or delayed filesystem reads")
            if unreadable:
                time.sleep(0.01)

    def _publish(self, head: str, data: bytes) -> bool:
        if len(data) > self.max_bytes:
            raise ValueError(f"File is too large (max {self.max_bytes} bytes): {self.path}")
        revision = uuid4().hex
        draft = self._draft(revision)
        keep_draft = False
        try:
            fd = os.open(draft, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            # Windows finalizes modification timestamps when the writer closes.
            info = os.stat(draft)
            digest = hashlib.sha256(data).hexdigest()
            destination = f"current-{revision}-{digest}-{info.st_mtime_ns}-{info.st_ino}"
            try:
                _move_revision(
                    os.path.join(self.directory, head), os.path.join(self.directory, destination), replace=False,
                )
            except OSError as exc:
                if getattr(exc, "winerror", None) == 32:  # Another Windows handle is moving this name.
                    raise BlockingIOError(f"Windows is moving the current revision of {self.path}") from exc
                # NFS can report a failed rename after committing it. Keep the
                # draft until the reference shows which writer actually won.
                keep_draft = True
                observed = ""
                for attempt in range(3):
                    try:
                        observed = self._head()
                    except BlockingIOError:
                        pass
                    if observed and observed != head:
                        break
                    if not isinstance(exc, FileNotFoundError):
                        raise
                    if attempt < 2:
                        time.sleep(0.01)
                else:
                    raise TimeoutError(f"Could not confirm whether the revision of {self.path} was saved") from exc
                if observed != destination:
                    try:
                        os.lstat(draft)
                    except FileNotFoundError:
                        return True  # A newer revision already consumed our draft.
                    keep_draft = False
                    return False
            keep_draft = True
            try:
                self._install(draft)
            except FileNotFoundError:
                pass  # A subsequent writer installed this same revision.
            except OSError as exc:
                # The selected draft is already readable. A later writer can
                # finish moving it after this filesystem error clears.
                logging.getLogger(__name__).debug("Could not materialize %s: %s", self.path, exc)
            return True
        finally:
            if not keep_draft:
                try:
                    os.unlink(draft)
                except FileNotFoundError:
                    pass
