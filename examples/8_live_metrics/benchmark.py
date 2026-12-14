"""Compare complete local scalar writes. Optional dependency: tensorboard==2.20.0."""

import argparse
import math
import os
import statistics
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pyruns as pyr
from pyruns._config import ENV_KEY_METRIC_SPOOL, ENV_KEY_METRIC_TASK_DIR, ENV_KEY_RUN_ATTEMPT_ID, ENV_KEY_RUN_INDEX
from pyruns.utils.info_io import load_task_info, save_task_info
from pyruns.utils.track_store import MAX_TRACK_BATCH_POINTS
from pyruns.utils.track_writer import flush_pending


def benchmark(steps, repeats):
    from tensorboard.backend.event_processing.event_file_loader import LegacyEventFileLoader
    from tensorboard.compat.proto.event_pb2 import Event
    from tensorboard.compat.proto.summary_pb2 import Summary
    from tensorboard.summary.writer.event_file_writer import EventFileWriter

    points = [dict(step=i, loss=1 / (1 + i), accuracy=i / steps, lr=0.001) for i in range(steps)]
    keys = ("loss", "accuracy", "lr")

    def trial(mode, folder):
        folder.mkdir()
        save_task_info(str(folder), {
            "name": "bench", "run_index": 1, "status": "running", "run_attempt_ids": ["bench"],
        })
        if mode == "sync":  # Reproduce the per-call path used by older launchers.
            os.environ.pop(ENV_KEY_RUN_ATTEMPT_ID, None)
        else:
            os.environ[ENV_KEY_RUN_ATTEMPT_ID] = "bench"
        os.environ[ENV_KEY_METRIC_TASK_DIR] = str(folder)
        wall, cpu = time.perf_counter(), time.process_time()
        if mode.startswith("tb"):
            writer = EventFileWriter(str(folder), max_queue_size=int(mode[2:]))
            try:
                for point in points:
                    values = [Summary.Value(tag=k, simple_value=point[k]) for k in keys]
                    writer.add_event(Event(step=point["step"], wall_time=time.time(), summary=Summary(value=values)))
            finally:
                writer.close()
        elif mode == "track(batch)":
            for start in range(0, steps, MAX_TRACK_BATCH_POINTS):
                pyr.track(points[start:start + MAX_TRACK_BATCH_POINTS])
        else:
            for point in points:
                pyr.track(**point)
            if not flush_pending():  # Count the final commit in the measurement.
                raise RuntimeError("timed out waiting for metrics")
        wall, cpu = time.perf_counter() - wall, time.process_time() - cpu
        if mode.startswith("tb"):
            events = LegacyEventFileLoader(str(next(folder.glob("events.*")))).Load()
            actual = [dict(step=e.step, **{v.tag: v.simple_value for v in e.summary.value})
                      for e in events if e.summary.value]
            assert len(actual) == steps
            for expected, row in zip(points, actual, strict=True):
                assert all(math.isclose(row[k], value, rel_tol=1e-6) for k, value in expected.items())
        else:
            tracks = load_task_info(str(folder), raise_error=True)["tracks"][0]
            assert all(tracks[k] == [row[k] for row in points] for k in points[0])
        stored = sum(path.stat().st_size for path in folder.rglob("*") if path.is_file())
        return wall, cpu, stored

    with patch.dict(os.environ, {ENV_KEY_RUN_INDEX: "1"}), tempfile.TemporaryDirectory() as root:
        os.environ.pop(ENV_KEY_METRIC_SPOOL, None)
        os.environ.pop("RANK", None)  # Benchmark a single producer, even in a launcher shell.
        modes = ["sync", "track", "track(batch)", "tb10", f"tb{MAX_TRACK_BATCH_POINTS}"]
        results = {mode: [] for mode in modes}
        for repeat in range(repeats):
            for mode in (modes if repeat % 2 == 0 else reversed(modes)):
                results[mode].append(trial(mode, Path(root) / f"{mode}-{repeat}"))
        print(f"{steps} steps x 3 scalars, median of {repeats}, including flush and close, all values verified")
        for mode, trials in results.items():
            wall, cpu, stored = map(statistics.median, zip(*trials))
            print(f"{mode:12} wall={wall:.4f}s  cpu={cpu:.4f}s  stored={stored / 1024:8.1f} KiB  "
                  f"{steps / wall:9,.0f} steps/s")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--steps", type=int, default=10000)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    benchmark(args.steps, args.repeats)
