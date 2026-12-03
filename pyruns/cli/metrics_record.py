"""Explicit host recording, independent of workspaces, the UI, and task runners."""

import csv
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil

from pyruns.core.system_metrics import SystemMonitor


def _io_totals():
    totals = []
    for read, fields in ((psutil.disk_io_counters, ("read_bytes", "write_bytes")),
                         (psutil.net_io_counters, ("bytes_recv", "bytes_sent"))):
        try:
            counters = read(nowrap=False)
        except (OSError, psutil.Error, NotImplementedError):
            counters = None
        totals.extend(getattr(counters, field, None) for field in fields)
    return totals


def record_metrics(path: Path, interval: int, count: int | None) -> None:
    monitor = SystemMonitor(gpu_ttl_sec=0)
    with path.open("x", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("utc", "cpu_percent", "ram_percent", "gpu_percent", "vram_percent",
                         "disk_read_Bps", "disk_write_Bps", "network_recv_Bps", "network_send_Bps"))
        output.flush()
        print(f"Recording host metrics to {path} every {interval}s. Press Ctrl+C to finish.", file=sys.stderr, flush=True)
        previous = _io_totals()
        previous_time = time.monotonic()
        psutil.cpu_percent()  # Prime the interval counter before the first sample.
        time.sleep(0.25)
        written = 0
        while True:
            started = time.monotonic()
            metrics = monitor.sample(include_processes=False, detail=False, allow_stale_gpu=False)
            totals = _io_totals()
            now = time.monotonic()
            elapsed = now - previous_time
            rates = [round((b - a) / elapsed, 2) if a is not None and b is not None and b >= a and elapsed > 0 else None
                     for a, b in zip(previous, totals, strict=True)]
            cards = metrics["gpus"]
            util = vram = None
            if cards and all(card.get("util") is not None and 0 <= card["util"] <= 100 for card in cards):
                util = round(sum(card["util"] for card in cards) / len(cards), 2)
            if cards and all(card.get("mem_total") is not None and card["mem_total"] > 0
                             and card.get("mem_used") is not None and 0 <= card["mem_used"] <= card["mem_total"]
                             for card in cards):
                vram = round(100 * sum(card["mem_used"] for card in cards) / sum(card["mem_total"] for card in cards), 2)
            writer.writerow((datetime.now(timezone.utc).isoformat(timespec="milliseconds"), metrics["cpu_percent"],
                             metrics["mem_percent"], util, vram, *rates))
            output.flush()
            written += 1
            if count is not None and written >= count:
                return
            previous, previous_time = totals, now
            # Keep wall-clock cadence and skip slots missed during a slow device query.
            time.sleep(interval - (time.monotonic() - started) % interval)
