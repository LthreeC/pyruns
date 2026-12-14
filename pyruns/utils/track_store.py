"""Durable append storage for large task curves.

JSON metadata selects a committed generation. Each replacement prepares a
new generation and retires its predecessor only after metadata commits.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar


TRACK_STORE_KEY = "track_store"
TRACK_STORE_FILENAME = "tracks.sqlite3"
INLINE_TRACK_POINTS = 1024
INLINE_TRACK_BYTES = 256 * 1024
MAX_TRACK_EVENT_BYTES = 16 * 1024 * 1024
MAX_TRACK_BATCH_POINTS = 1024
MAX_TRACK_TITLES = 128
_SCHEMA_VERSION = 1
_GENERATION_RE = re.compile(r"[0-9a-f]{32}\Z")
_READ_BATCH_POINTS = 1024
_READ_BATCH_CHARS = 256 * 1024
_CHART_PAGE_CHARS = 1024 * 1024
_ReadResult = TypeVar("_ReadResult")
# Private to encoded events and SQLite snapshots. Never a public metric.
_CLOCK = "\0pyruns:us"
_ENCODER = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def timed_point(values: dict) -> str:
    """Timestamp at observation time, before queuing or NFS staging."""
    return encode_values({**values, _CLOCK: time.time_ns() // 1000})


def valid_times(columns: dict, times: Any) -> dict:
    """A damaged or outdated timeline must never prevent reading the observations."""
    if not isinstance(times, dict):
        return {}
    return {
        key: seq for key, seq in times.items()
        if isinstance(seq, list) and isinstance(columns.get(key), list) and len(seq) == len(columns[key])
        and all(t is None or (type(t) is int and 0 < t < 2**53) for t in seq)
    }


def append_columns(columns: dict, point: dict, times: dict | None = None) -> None:
    """Append only present keys, including their matching observation times."""
    timestamp = point.pop(_CLOCK, None)
    if times is not None and (type(timestamp) is not int or not 0 < timestamp < 2**53):
        timestamp = None
    for key, value in point.items():
        series = columns.setdefault(key, [])
        if times is not None and (timestamp is not None or key in times):
            if key not in times:
                times[key] = [None] * len(series)
            times[key].append(timestamp)
        series.append(value)


def snapshot_with_times(tracks: list, stored: dict) -> list:
    """Move the small inline timeline into the same immutable snapshot as the series."""
    clocks = stored.pop("_track_clocks", {})
    if not clocks:
        return tracks
    result = []
    for i, run in enumerate(tracks, 1):
        axis = valid_times(run, clocks.get(str(i)))
        result.append({**run, _CLOCK: axis} if axis else run)
    return result


class MissingTrackGeneration(ValueError):
    """A reader's metadata pointer may have been replaced and pruned."""


def _generation(descriptor: Any) -> str:
    if not isinstance(descriptor, dict) or descriptor.get("version") != _SCHEMA_VERSION:
        raise ValueError("Unsupported track storage version")
    generation = descriptor.get("generation")
    if not isinstance(generation, str) or not _GENERATION_RE.fullmatch(generation):
        raise ValueError("Invalid track storage generation")
    return generation


def chart_titles(data: dict[str, Any], title: str | dict[str, str]) -> dict[str, str]:
    """Name only metrics in this call, keeping the payload independent of display labels."""
    if isinstance(title, str):
        first = next((k for k in data if isinstance(k, str) and not re.search(r"(?:^|[./_])(step|epoch)$", k)), None)
        title = {first: title} if first else {}
    result: dict[str, str] = {}
    for key, label in title.items():
        if not isinstance(key, str) or not 0 < len(key) <= 512 or key not in data or not isinstance(label, str):
            continue
        text = label.strip()[:80]
        if text:
            result[key] = text.encode("utf-8", "replace").decode()
        if len(result) == MAX_TRACK_TITLES:
            break
    return result


def encode_values(data: Any) -> str:
    """Snapshot one append before touching either storage file."""
    text = _ENCODER.encode(data)
    if (len(text) if text.isascii() else len(text.encode("utf-8"))) > MAX_TRACK_EVENT_BYTES:
        raise ValueError(f"Track update exceeds {MAX_TRACK_EVENT_BYTES} bytes")
    return text


def encode_batch(
    points: Iterable[dict[str, Any]], *, title: str | dict[str, str] | None = None, prefix: str = "",
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Bound and snapshot every input point before a batch can touch storage."""
    from .metric_values import metric_fields

    payloads = []
    titles: dict[str, str] = {}
    size = 0
    for count, point in enumerate(points, 1):
        if count > MAX_TRACK_BATCH_POINTS:
            raise ValueError(f"Track batch exceeds {MAX_TRACK_BATCH_POINTS} points")
        if not isinstance(point, dict):
            raise TypeError("track expects a batch of dictionaries")
        if not point:
            continue
        point = metric_fields(point, "track", prefix)
        payload = encode_values(point)
        size += len(payload.encode("utf-8"))
        if size > MAX_TRACK_EVENT_BYTES:
            raise ValueError(f"Track batch exceeds {MAX_TRACK_EVENT_BYTES} bytes")
        payloads.append(payload)
        # Resolve titles in the same pass, even when a metric first appears late.
        if isinstance(title, str) and not titles:
            titles = chart_titles(point, title)
        elif isinstance(title, dict) and len(titles) < MAX_TRACK_TITLES:
            for key in point:
                if key in title and key not in titles:
                    titles.update(chart_titles(point, {key: title[key]}))
                    if len(titles) == MAX_TRACK_TITLES:
                        break
    return tuple(payloads), titles


def should_externalize(tracks: list) -> bool:
    points = 0
    for run in tracks:
        if not isinstance(run, dict):
            raise ValueError("Track history entries must be objects")
        for values in run.values():
            if not isinstance(values, list):
                raise ValueError("Track series must be arrays")
            points += len(values)
            if points >= INLINE_TRACK_POINTS:
                return True
    # Wide individual values must not consume the lifecycle metadata budget.
    return len(json.dumps(tracks, ensure_ascii=False, allow_nan=False).encode("utf-8")) >= INLINE_TRACK_BYTES


def _database_path(task_dir: str) -> str:
    from pyruns.utils.info_io import _stat_is_link_or_reparse, validate_task_directory, validate_workspace_file

    validate_task_directory(task_dir)
    path = os.path.join(task_dir, TRACK_STORE_FILENAME)
    validate_workspace_file(path, task_dir, label="Track storage")
    # SQLite can remove its journal between lstat and realpath. These fixed
    # sibling names share the validated database parent; inspect each leaf once.
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = path + suffix
        try:
            info = os.lstat(sidecar)
        except FileNotFoundError:
            continue
        if _stat_is_link_or_reparse(info) or not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Track storage must be a regular file, not a symlink or reparse point: {sidecar}")
    return path


@contextmanager
def _connect(task_dir: str, *, create: bool = False, readonly: bool = False):
    path = _database_path(task_dir)
    if not create and not os.path.isfile(path):
        raise FileNotFoundError(f"Track storage is missing: {path}")
    mode = "ro" if readonly else ("rwc" if create else "rw")
    uri = Path(path).resolve().as_uri() + f"?mode={mode}"
    connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        try:
            connection.execute("PRAGMA synchronous=FULL")
        except sqlite3.OperationalError as exc:
            if not (readonly and "readonly" in str(exc).lower() and os.path.isfile(path + "-journal")):
                raise
            # A hot rollback journal from an interrupted writer needs SQLite's
            # recovery writes. Clean stores remain readable without write access.
            connection.close()
            with _connect(task_dir) as recovered:
                yield recovered
            return
        if connection.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise ValueError("Track storage requires DELETE journal mode")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and create:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    if connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is not None:
                        raise ValueError("Track storage path contains an unrelated database")
                    connection.execute("""CREATE TABLE generations (
                        generation TEXT PRIMARY KEY, snapshot TEXT NOT NULL
                    )""")
                    connection.execute("""CREATE TABLE points (
                        sequence INTEGER PRIMARY KEY,
                        generation TEXT NOT NULL,
                        operation TEXT NOT NULL UNIQUE,
                        run_index INTEGER NOT NULL,
                        payload TEXT NOT NULL
                    )""")
                    connection.execute("CREATE INDEX points_generation ON points(generation, sequence)")
                    connection.execute("CREATE INDEX points_run ON points(run_index, sequence)")
                    connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
                elif version != _SCHEMA_VERSION:
                    raise ValueError(f"Unsupported track database version: {version}")
        elif version != _SCHEMA_VERSION:
            raise ValueError(f"Unsupported track database version: {version}")
        yield connection
    finally:
        connection.close()


def new_descriptor(tracks: list) -> dict[str, Any]:
    """Allocate a pointer so metadata can be validated before changing storage."""
    return {
        "version": _SCHEMA_VERSION,
        "generation": uuid.uuid4().hex,
        "max_run_index": max((index + 1 for index, run in enumerate(tracks) if any(run.values())), default=0),
    }


def prepare_generation(task_dir: str, tracks: list, descriptor: dict[str, Any]) -> None:
    """Commit an unreferenced snapshot; the caller next switches JSON metadata."""
    generation = _generation(descriptor)
    snapshot = json.dumps(tracks, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    with _connect(task_dir, create=True) as connection, connection:
        connection.execute("INSERT INTO generations VALUES (?, ?)", (generation, snapshot))


def prune_generations(task_dir: str, descriptor: dict[str, Any]) -> None:
    """Remove only generations excluded by the committed metadata pointer."""
    generation = _generation(descriptor)
    with _connect(task_dir) as connection, connection:
        if connection.execute("SELECT 1 FROM generations WHERE generation=?", (generation,)).fetchone() is None:
            raise ValueError("Referenced track generation is missing")
        connection.execute("DELETE FROM points WHERE generation<>?", (generation,))
        connection.execute("DELETE FROM generations WHERE generation<>?", (generation,))


def discard_generation(task_dir: str, descriptor: dict[str, Any]) -> None:
    """Remove an exact retired generation, leaving concurrent drafts alone."""
    generation = _generation(descriptor)
    with _connect(task_dir) as connection, connection:
        connection.execute("DELETE FROM points WHERE generation=?", (generation,))
        connection.execute("DELETE FROM generations WHERE generation=?", (generation,))


def _read_transaction(connection: sqlite3.Connection, read: Callable[[], _ReadResult]) -> _ReadResult:
    """Retry busy reads only after releasing the failed transaction's locks."""
    attempt = 0
    while True:
        try:
            with connection:
                connection.execute("BEGIN")
                return read()
        except sqlite3.OperationalError as exc:
            attempt += 1
            # sqlite_errorname is unavailable on Python 3.10. SQLITE_LOCKED is
            # distinct from another connection's temporary SQLITE_BUSY lock.
            busy = (getattr(exc, "sqlite_errorname", "").startswith("SQLITE_BUSY")
                    or str(exc) == "database is locked")
            if not busy or attempt >= 5:
                raise
            time.sleep(0.05)


def _read_snapshot(connection: sqlite3.Connection, generation: str) -> tuple[str, int]:
    row = connection.execute("SELECT snapshot FROM generations WHERE generation=?", (generation,)).fetchone()
    if row is None:
        raise MissingTrackGeneration("Referenced track generation is missing")
    maximum = connection.execute(
        "SELECT max(sequence) FROM points WHERE generation=?", (generation,),
    ).fetchone()[0] or 0
    return row[0], maximum


def _read_point_batch(
    connection: sqlite3.Connection, generation: str, after: int, maximum: int, *, indexed_run: int | None = None,
) -> list:
    """Copy a bounded batch inside the caller's short read transaction."""
    if connection.execute("SELECT 1 FROM generations WHERE generation=?", (generation,)).fetchone() is None:
        raise MissingTrackGeneration("Referenced track generation is missing")
    source = "points" if indexed_run is None else "points INDEXED BY points_run"
    condition = "" if indexed_run is None else " AND run_index=:run"
    cursor = connection.execute(
        f"SELECT sequence, run_index, payload FROM {source} "
        f"WHERE generation=:gen AND sequence>:after AND sequence<=:end{condition} ORDER BY sequence LIMIT :limit",
        {"gen": generation, "after": after, "end": maximum, "run": indexed_run, "limit": _READ_BATCH_POINTS},
    )
    rows = []
    characters = 0
    try:
        for row in cursor:
            rows.append(row)
            characters += len(row[2])
            if characters >= _READ_BATCH_CHARS:
                break
    finally:
        # An unfinished SELECT cursor can retain a read lock after COMMIT.
        cursor.close()
    return rows


def read_tracks(task_dir: str, descriptor: dict[str, Any], *, slots: int, clocks: dict | None = None) -> list:
    """Read a fixed history using short transactions, then decode without locks."""
    generation = _generation(descriptor)
    with _connect(task_dir, readonly=True) as connection:
        snapshot, maximum = _read_transaction(connection, lambda: _read_snapshot(connection, generation))
        tracks = json.loads(snapshot)
        if not isinstance(tracks, list) or any(not isinstance(run, dict) for run in tracks):
            raise ValueError("Invalid track snapshot")
        if len(tracks) > slots:
            tracks = tracks[:slots]
        tracks.extend({} for _ in range(slots - len(tracks)))
        for i, item in enumerate(tracks, 1):
            axis = item.pop(_CLOCK, None)
            if clocks is not None:
                clocks[str(i)] = valid_times(item, axis)
        previous = 0
        while previous < maximum:
            rows = _read_transaction(
                connection, lambda after=previous: _read_point_batch(connection, generation, after, maximum),
            )
            if not rows:
                raise ValueError("Track events disappeared during read")
            previous = rows[-1][0]
            for _, run_index, payload in rows:
                if not 1 <= run_index <= slots:
                    # Reserved/trimmed run slots are controlled by JSON metadata.
                    continue
                values = json.loads(payload)
                if not isinstance(values, dict):
                    raise ValueError("Invalid track point")
                append_columns(tracks[run_index - 1], values,
                               clocks[str(run_index)] if clocks is not None else None)
        return tracks


def read_chart_page(
    task_dir: str, info: dict, run: int, cursor: str = "", *, include_times: bool = False,
    export: bool = False, stop_at: int | None = None,
) -> dict:
    """Read one run as numeric columns. A new snapshot replaces the browser's series."""
    def slot(tracks: list) -> dict:
        return tracks[run - 1] if run <= len(tracks) else {}

    columns: dict[str, list] = {}
    times: dict[str, list] = {}
    maximum = 0
    descriptor = info.get(TRACK_STORE_KEY)
    more = False
    if descriptor is None:
        values = slot(info.get("tracks") or [])
        if include_times:
            times = valid_times(values, info.get("_track_clocks", {}).get(str(run)))
        digest = hashlib.blake2s(json.dumps((values, times) if times else values).encode(), digest_size=16).hexdigest()
        token = f"inline-{run}-{digest}"
        reset = cursor != token
        if reset:
            columns = values
        else:
            times = {}
    else:
        generation = _generation(descriptor)
        prefix = f"{generation}-{run}-"
        suffix = cursor.removeprefix(prefix)
        valid = cursor.startswith(prefix) and suffix.isascii() and suffix.isdecimal() and len(suffix) <= 19
        after = int(suffix) if valid else 0
        with _connect(task_dir, readonly=True) as connection:
            maximum = 0
            if valid:
                row = connection.execute(
                    "SELECT (SELECT max(sequence) FROM points WHERE generation=:gen) "
                    "FROM generations WHERE generation=:gen", {"gen": generation},
                ).fetchone()
                if row is None:
                    raise MissingTrackGeneration("Referenced track generation is missing")
                maximum = row[0] or 0
            reset = not valid or after > maximum
            if reset:
                snapshot, maximum = _read_transaction(connection, lambda: _read_snapshot(connection, generation))
                columns = slot(json.loads(snapshot))
                initial_times = columns.pop(_CLOCK, {})
                if include_times:
                    times = valid_times(columns, initial_times)
                after = 0
            if stop_at is not None:
                if reset or maximum < stop_at:
                    raise MissingTrackGeneration("Track history changed during export")
                maximum = stop_at
            # New stores can skip other runs altogether. Never migrate or
            # build an index while viewing an existing experiment.
            indexed_run = None
            if after < maximum and any(row[1] == "points_run" for row in connection.execute("PRAGMA index_list(points)")):
                indexed_run = run
            # Return the first plot quickly. Amortize network round trips on
            # later pages without lengthening any single read transaction.
            remaining = _CHART_PAGE_CHARS
            for _ in range(4 if reset else 16):
                if after >= maximum or remaining <= 0:
                    break
                rows = _read_transaction(
                    connection, lambda start=after: _read_point_batch(
                        connection, generation, start, maximum, indexed_run=indexed_run,
                    ),
                )
                if not rows:
                    if indexed_run is not None:
                        after = maximum
                        break
                    raise MissingTrackGeneration("Track events disappeared during read")
                after = rows[-1][0]
                # Decode a short batch together, after releasing the reader.
                payloads = [payload for _, index, payload in rows if index == run]
                if payloads:
                    block = ",".join(payloads)
                    remaining -= len(block)
                    points = json.loads("[" + block + "]")
                    if len(points) != len(payloads) or not all(isinstance(p, dict) for p in points):
                        raise ValueError("Invalid track point")
                    for point in points:
                        append_columns(columns, point, times if include_times else None)
            more = after < maximum
            token = f"{prefix}{after}"

    def number(value: Any) -> int | float | None:
        if type(value) is int and value.bit_length() <= 1023:
            return value
        if type(value) is float and math.isfinite(value):
            return value
        return None

    if export:
        return {"series": columns, "times": times, "cursor": token, "more": more, "end": maximum}
    titles = info.get("track_titles", {}).get(str(run), {}) if columns else {}
    return {
        "cursor": token, "reset": reset, "more": more,
        **({"times": times} if times else {}),
        **({"titles": {key: titles[key] for key in columns if key in titles}} if titles else {}),
        "series": {key: [number(value) for value in values] for key, values in columns.items()
                   if key and len(key) <= 512 and isinstance(values, list)},
    }


def append_point(task_dir: str, descriptor: dict[str, Any], run_index: int, payload: str) -> None:
    """Append one point to the selected generation."""
    append_points(task_dir, descriptor, run_index, (payload,))


def append_points(
    task_dir: str,
    descriptor: dict[str, Any],
    run_index: int,
    payloads: tuple[str, ...],
    *,
    operation_ids: tuple[str, ...] | None = None,
) -> None:
    """Commit a complete batch, retaining point identities across retries."""
    if not payloads:
        return
    generation = _generation(descriptor)
    if operation_ids is None:
        operation_ids = tuple(uuid.uuid4().hex for _ in payloads)
    rows = [
        (generation, operation, run_index, payload)
        for operation, payload in zip(operation_ids, payloads, strict=True)
    ]
    for attempt in range(5):
        try:
            with _connect(task_dir) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute("SELECT 1 FROM generations WHERE generation=?", (generation,)).fetchone() is None:
                    raise MissingTrackGeneration("Referenced track generation is missing")
                connection.executemany(
                    "INSERT OR IGNORE INTO points(generation,operation,run_index,payload) VALUES (?,?,?,?)",
                    rows,
                )
            return
        except sqlite3.OperationalError:
            if attempt == 4:
                raise
            time.sleep(0.05)
