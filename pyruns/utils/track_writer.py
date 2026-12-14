"""One bounded, lazy batch writer per training process."""

from __future__ import annotations

import atexit
import os
import sys
import threading
import time
from typing import Any

from pyruns import _MetricRun, _save_track_batch, _warn_metric_write_failure
from . import metric_spool  # noqa: F401  Register publisher shutdown before our atexit drain.
from .track_store import MAX_TRACK_BATCH_POINTS, MAX_TRACK_EVENT_BYTES, MAX_TRACK_TITLES, timed_point


_FLUSH_SECONDS = 0.5
_WAIT_SECONDS = 3.0


class _Writer:
    """One pending batch and one in flight. Never hold the condition during I/O."""

    def __init__(self) -> None:
        self.ready = threading.Condition()
        self.run: _MetricRun | None = None
        self.batch: list[str] = []
        self.titles: dict[str, str] = {}
        self.size = 0
        self.deadline = 0.0
        self.submitted = self.finished = 0
        self.stalled = False
        threading.Thread(target=self._write, name="pyruns-track", daemon=True).start()

    def _request_write(self) -> None:
        self.deadline = 0.0
        self.ready.notify_all()

    def append(self, run: _MetricRun, payload: str, titles: dict[str, str] | None) -> None:
        size = len(payload) if payload.isascii() else len(payload.encode("utf-8"))
        with self.ready:
            while self.batch and (
                self.run != run or len(self.batch) >= MAX_TRACK_BATCH_POINTS or self.size + size > MAX_TRACK_EVENT_BYTES
            ):
                self._request_write()
                if self.stalled or not self.ready.wait_for(
                    lambda batch=self.batch: self.batch is not batch, _WAIT_SECONDS,
                ):
                    self.stalled = True
                    raise TimeoutError("track queue full, skipping this observation")
            if not self.batch:
                self.run = run
                self.deadline = time.monotonic() + _FLUSH_SECONDS
                self.ready.notify_all()
            self.batch.append(payload)
            if titles:
                for key, title in titles.items():
                    if len(self.titles) < MAX_TRACK_TITLES:
                        self.titles.setdefault(key, title)
            self.size += size
            self.submitted += 1
            if len(self.batch) == MAX_TRACK_BATCH_POINTS:
                self._request_write()

    def drain(self) -> bool:
        with self.ready:
            target = self.submitted
            if self.finished >= target:
                return True
            self._request_write()
            if self.stalled or not self.ready.wait_for(lambda: self.finished >= target, _WAIT_SECONDS):
                self.stalled = True
                return False
            return True

    def _write(self) -> None:
        while True:
            with self.ready:
                self.ready.wait_for(lambda: bool(self.batch))
                while (delay := self.deadline - time.monotonic()) > 0:
                    self.ready.wait(delay)
                run, batch = self.run, self.batch
                titles, self.titles = self.titles, {}
                self.batch, self.size = [], 0
                self.ready.notify_all()
            try:
                assert run is not None
                if titles:
                    _save_track_batch(run, tuple(batch), titles=titles)
                else:
                    _save_track_batch(run, tuple(batch))
            except Exception as error:
                _warn_metric_write_failure("track", error)
            finally:
                with self.ready:
                    self.finished += len(batch)
                    self.stalled = False
                    self.ready.notify_all()
                del batch  # Release large values even if no more points arrive.


_writer: _Writer | None = None
_start_lock = threading.Lock()


def _after_fork() -> None:
    global _writer, _start_lock
    _writer = None
    _start_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def enqueue(run: _MetricRun, values: dict[str, Any], *, titles: dict[str, str] | None = None) -> None:
    global _writer
    payload = timed_point(values)
    if _writer is None:
        with _start_lock:
            if _writer is None:
                writer = _Writer()
                # multiprocessing workers can use os._exit instead of running atexit.
                if "multiprocessing.util" in sys.modules:
                    from multiprocessing.util import Finalize

                    Finalize(None, flush_pending, exitpriority=10)
                if run.spool:
                    # Start the local journal publisher now. New threads cannot be
                    # started during interpreter shutdown on Python 3.12+.
                    _save_track_batch(run, (payload,), titles=titles)
                    _writer = writer
                    return
                _writer = writer
    _writer.append(run, payload, titles)


@atexit.register
def flush_pending() -> bool:
    if _writer is None or _writer.drain():
        return True
    _warn_metric_write_failure("track", TimeoutError("pending observations are still waiting for storage"))
    return False
