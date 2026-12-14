"""Durable node-local metrics for a managed run whose workspace is on NFS."""

from __future__ import annotations

import atexit
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any, BinaryIO
from uuid import uuid4

from pyruns.utils.file_io import regular_file_opener
from pyruns.utils.info_io import (
    append_record_note, append_task_track_payloads, ensure_run_slot, guard_task_metric_write,
    metric_position_applied, remember_metric_position, update_task_metadata,
)
from pyruns.utils.metric_values import link_checkpoint
from pyruns.utils.track_store import MAX_TRACK_BATCH_POINTS, MAX_TRACK_EVENT_BYTES, MAX_TRACK_TITLES, encode_values


# The optional run titles are separate from the point payload budget.
_MAX_LINE = MAX_TRACK_EVENT_BYTES + MAX_TRACK_BATCH_POINTS + 64 + 512 * 1024
_MAX_BATCH_BYTES = 256 * 1024
_RECORD_ORDERS = "_metric_record_orders"
_PUBLISH_INTERVAL = 0.25
_FINAL_WAIT = 2.0
logger = logging.getLogger(__name__)


def append_metric_event(
    path: str, *, record: dict[str, Any] | None = None, tracks: tuple[str, ...] = (), note: str | None = None,
    titles: dict[str, str] | None = None,
) -> None:
    """Commit a single call to local disk. O_APPEND keeps local producers ordered."""
    if record is not None:
        event: dict[str, Any] = {"record_order": time.perf_counter_ns(), "record": record}
        if note is not None:
            event["note"] = note
        data = encode_values(event).encode("utf-8")
    else:
        extra = ',"titles":' + encode_values(titles) if titles else ""
        data = ('{"tracks":[' + ",".join(tracks) + "]" + extra + "}").encode("utf-8")
    # A leading newline bounds the damage of a torn append if a later write succeeds.
    data = b"\n" + data + b"\n"
    fd = regular_file_opener(path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
    try:
        if os.write(fd, data) != len(data):
            raise OSError(f"Incomplete local metric append: {path}")
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class MetricSpool:
    path: str
    task_dir: str
    run_index: int
    attempt_id: str
    spool_id: str
    start: int

    @classmethod
    def create(cls, directory: str, task_dir: str, run_index: int, attempt_id: str) -> MetricSpool:
        task_dir = os.path.abspath(task_dir)
        fd, path = tempfile.mkstemp(prefix="pyruns-metrics-", suffix=".jsonl", dir=directory)
        spool_id = uuid4().hex
        header = json.dumps([task_dir, run_index, attempt_id, spool_id]).encode("utf-8") + b"\n"
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(header)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            os.unlink(path)
            raise
        return cls(path, task_dir, run_index, attempt_id, spool_id, len(header))

    @classmethod
    def reopen(cls, path: str) -> MetricSpool:
        with open(path, "rb", opener=regular_file_opener) as handle:
            header = handle.readline(65536)
        task_dir, run_index, attempt_id, spool_id = json.loads(header)
        if not (
            isinstance(task_dir, str) and os.path.isabs(task_dir)
            and type(run_index) is int and run_index > 0
            and isinstance(attempt_id, str) and attempt_id
            and isinstance(spool_id, str) and len(spool_id) == 32
        ):
            raise ValueError("Invalid Pyruns metric spool header")
        return cls(path, task_dir, run_index, attempt_id, spool_id, len(header))

    def publish(self, handle: BinaryIO, offset: int) -> int:
        """Publish one bounded batch, returning the new position after success."""
        handle.seek(offset)
        position = offset
        tracks: list[str] = []
        titles: dict[str, str] = {}
        operation_ids: list[str] = []
        records: list[tuple[list[Any], dict[str, Any], str | None]] = []
        while position - offset < _MAX_BATCH_BYTES and len(tracks) < MAX_TRACK_BATCH_POINTS:
            line = handle.readline(_MAX_LINE)
            if len(line) == _MAX_LINE:
                raise ValueError(f"Metric journal contains an oversized event: {self.path}")
            if not line.endswith(b"\n"):
                break
            position = handle.tell()
            if line == b"\n":
                continue
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                logger.warning("Skipping an incomplete metric event ending at byte %d in %s", position, self.path)
                continue
            if not isinstance(event, dict):
                raise ValueError(f"Invalid metric event ending at byte {position} in {self.path}")
            if "record" in event:
                recorded_at = event.get("record_order")
                note = event.get("note")
                if (type(recorded_at) is not int or not isinstance(event["record"], dict)
                        or (note is not None and not isinstance(note, str))):
                    raise ValueError(f"Invalid record event ending at byte {position} in {self.path}")
                records.append(([recorded_at, self.spool_id, position], event["record"], note))
            else:
                points = event.get("tracks")
                if not isinstance(points, list) or not all(isinstance(point, dict) for point in points):
                    raise ValueError(f"Invalid track event ending at byte {position} in {self.path}")
                if tracks and len(tracks) + len(points) > MAX_TRACK_BATCH_POINTS:
                    # Resume at the start of this event. Its byte position is
                    # part of the identity used to suppress duplicates on retry.
                    position -= len(line)
                    break
                for key, title in event.get("titles", {}).items():
                    if len(titles) < MAX_TRACK_TITLES and isinstance(title, str):
                        titles.setdefault(key, title)
                for index, point in enumerate(points):
                    tracks.append(encode_values(point))
                    operation_ids.append(f"{self.spool_id}:{position}:{index}")
        if tracks:
            append_task_track_payloads(
                self.task_dir, tuple(tracks), run_index=self.run_index,
                expected_attempt_id=self.attempt_id, operation_ids=tuple(operation_ids), titles=titles,
            )
        if records:
            def apply(info: dict[str, Any]) -> None:
                guard_task_metric_write(info, run_index=self.run_index, expected_attempt_id=self.attempt_id)
                slot = ensure_run_slot(info, self.run_index)
                values = info["records"][slot]
                orders = info.setdefault(_RECORD_ORDERS, {}).setdefault(str(self.run_index), {})
                for order, record, note in records:
                    receipt = (self.spool_id, order[2])
                    if note is not None and not metric_position_applied(info, receipt):
                        append_record_note(info, self.run_index, note)
                        remember_metric_position(info, receipt)
                    link_checkpoint(info, self.run_index, record, order)
                    for key, value in record.items():
                        if order > orders.get(key, []):
                            values[key] = value
                            orders[key] = order

            update_task_metadata(self.task_dir, apply)
        return position


class MetricPublisher:
    """Publish a single producer's journal on a daemon thread."""

    def __init__(self, spool: MetricSpool) -> None:
        self.spool = spool
        self._finished = threading.Event()
        self._published = False
        self._thread = threading.Thread(target=self._publish, name="pyruns-metrics", daemon=True)
        self._thread.start()

    def _publish(self) -> None:
        offset = self.spool.start
        try:
            with open(self.spool.path, "rb", opener=regular_file_opener) as source:
                while True:
                    finished = self._finished.is_set()
                    try:
                        position = self.spool.publish(source, offset)
                    except (OSError, sqlite3.Error):
                        if self._finished.wait(_PUBLISH_INTERVAL):
                            break
                        continue
                    if position != offset:
                        offset = position
                    elif finished:
                        self._published = offset == os.fstat(source.fileno()).st_size
                        return
                    else:
                        self._finished.wait(_PUBLISH_INTERVAL)
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning("Could not publish metrics from %s: %s", self.spool.path, exc)

    def finish(self) -> None:
        self._finished.set()
        self._thread.join(_FINAL_WAIT)
        if self._published:
            try:
                os.unlink(self.spool.path)
                return
            except OSError:
                pass
        logger.warning("Unconfirmed shared metrics are retained in %s", self.spool.path)


_publishers: dict[tuple[str, str, int, str], MetricPublisher] = {}
_producer_lock = threading.Lock()
_closing = False


def _reset_after_fork() -> None:
    # A forked experiment process owns its own journal and publisher. The
    # parent's publisher and any locks held by its threads stay in the parent.
    global _publishers, _producer_lock, _closing
    _publishers = {}
    _producer_lock = threading.Lock()
    _closing = False


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def stage_metric_event(
    directory: str,
    task_dir: str,
    run_index: int,
    attempt_id: str,
    *,
    record: dict[str, Any] | None = None,
    tracks: tuple[str, ...] = (),
    note: str | None = None,
    titles: dict[str, str] | None = None,
) -> None:
    """Persist metrics locally, including from a child that outlives its launcher."""
    key = (directory, task_dir, run_index, attempt_id)
    with _producer_lock:
        if _closing:
            raise RuntimeError("The metric producer is closing")
        publisher = _publishers.get(key)
        if publisher is None:
            try:
                spool = MetricSpool.create(directory, task_dir, run_index, attempt_id)
            except FileNotFoundError:
                # The runner can remove an empty directory before a late
                # producer's first call. Allocate a new private local journal.
                spool = MetricSpool.create(os.path.dirname(directory), task_dir, run_index, attempt_id)
            publisher = MetricPublisher(spool)
            _publishers[key] = publisher
        append_metric_event(publisher.spool.path, record=record, tracks=tracks, note=note, titles=titles)


@atexit.register
def _finish_producers() -> None:
    global _closing
    with _producer_lock:
        _closing = True
        publishers = list(_publishers.values())
    for publisher in publishers:
        publisher.finish()


def replay_metric_journal(path: str) -> None:
    """Replay a retained journal without removing a producer's local data."""
    spool = MetricSpool.reopen(path)
    with open(path, "rb", opener=regular_file_opener) as source:
        limit = os.fstat(source.fileno()).st_size
        position = spool.start
        while position < limit:
            updated = spool.publish(source, position)
            if updated <= position:
                raise ValueError(f"Unfinished metric event at byte {position} in {path}")
            position = updated


def finish_run_metrics(directory: str) -> bool:
    """Give interrupted writers a final chance to publish, reporting unconfirmed data."""
    try:
        os.rmdir(directory)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        pass
    try:
        with os.scandir(directory) as entries:
            paths = [entry.path for entry in entries if entry.name.endswith(".jsonl")]
    except FileNotFoundError:
        return True
    except OSError as exc:
        logger.warning("Could not inspect retained metrics in %s: %s", directory, exc)
        return False
    if not paths:
        return True

    confirmed = False

    def replay() -> None:
        nonlocal confirmed
        ok = True
        for path in paths:
            try:
                replay_metric_journal(path)
            except FileNotFoundError:
                pass  # The producer finished and removed its published journal.
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                logger.warning("Metrics retained at %s: %s", path, exc)
                ok = False
        confirmed = ok

    try:
        worker = threading.Thread(target=replay, name="pyruns-metric-recovery", daemon=True)
        worker.start()
        worker.join(_FINAL_WAIT)
    except RuntimeError as exc:
        logger.warning("Could not start replay of metrics in %s: %s", directory, exc)
    logger.info("Retained local metrics are available in %s", directory)
    return confirmed


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Replay a locally retained Pyruns metric journal.")
    parser.add_argument("journal")
    command = parser.parse_args()
    replay_metric_journal(command.journal)
    print(f"Published metrics from {command.journal}")
