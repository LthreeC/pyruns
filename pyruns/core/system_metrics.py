"""System metrics collector for CPU, RAM, and NVIDIA GPUs."""

from __future__ import annotations

import csv
import heapq
import math
import os
import platform
import shlex
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterator, List

import psutil

from pyruns.utils.process_utils import hidden_subprocess_kwargs


def _process_working_sets() -> Iterator[tuple[int, int]]:
    if os.name == "nt":
        from pyruns.utils.windows_memory import working_sets
        yield from working_sets(psutil.pids())
        return
    for process in psutil.process_iter():
        try:
            rss = process.memory_info().rss
        except (psutil.Error, OSError):
            continue
        if rss > 0:
            yield process.pid, rss


def _disk_counters() -> dict[str, float] | None:
    try:
        counters = psutil.disk_io_counters(nowrap=False)
    except (OSError, psutil.Error, NotImplementedError):
        return None
    if counters is None:
        return None
    return {
        "time": time.monotonic(),
        "read_bytes": counters.read_bytes, "write_bytes": counters.write_bytes,
        "reads": counters.read_count, "writes": counters.write_count,
    }


def _process_cpu_times() -> dict[tuple[int, float], float]:
    if os.name == "nt":
        from pyruns.utils.windows_memory import process_cpu_times
        return process_cpu_times(psutil.pids())
    times = {}
    for process in psutil.process_iter():
        try:
            with process.oneshot():
                cpu = process.cpu_times()
                times[process.pid, process.create_time()] = cpu.user + cpu.system
        except (psutil.Error, OSError):
            continue
    return times


def _process_name(pid: int) -> str:
    try:
        return psutil.Process(pid).name()
    except (psutil.Error, OSError):
        return ""


def _process_directory() -> Iterator[tuple[int, int | None, str, int | None]]:
    if os.name == "nt":
        from pyruns.utils.windows_memory import process_names_and_parents
        memory = dict(_process_working_sets())
        for pid, parent, name in process_names_and_parents():
            yield pid, parent, name, memory.get(pid)
        return
    for process in psutil.process_iter():
        try:
            info = process.as_dict(attrs=["name", "ppid", "memory_info"])
        except (psutil.NoSuchProcess, OSError):
            continue
        yield process.pid, info["ppid"], info["name"] or "", getattr(info["memory_info"], "rss", None)


def _device_counters(kind: str) -> dict[str, Any] | None:
    try:
        if kind == "network":
            devices = psutil.net_io_counters(pernic=True, nowrap=False)
            fields = ("bytes_recv", "bytes_sent", "packets_recv", "packets_sent", "errin", "errout", "dropin", "dropout")
        else:
            devices = psutil.disk_io_counters(perdisk=True, nowrap=False)
            fields = ("read_bytes", "write_bytes", "read_count", "write_count", "read_time", "write_time", "busy_time")
    except (psutil.Error, OSError, NotImplementedError):
        return None
    return {"time": time.monotonic(), "devices": {
        name: {field: getattr(values, field) for field in fields if hasattr(values, field)}
        for name, values in (devices or {}).items()
    }}


def _linux_pressure() -> dict[str, dict[str, float]]:
    """Read kernel PSI percentages of time at least one task was stalled."""
    pressure = {}
    if sys.platform.startswith("linux"):
        for resource in ("cpu", "memory", "io"):
            try:
                with open(f"/proc/pressure/{resource}", encoding="ascii") as stream:
                    for line in stream:
                        if line.startswith("some "):
                            values = dict(item.split("=", 1) for item in line.split()[1:])
                            pressure[resource] = {key: float(values[key]) for key in ("avg10", "avg60", "avg300")}
                            break
            except (OSError, KeyError, ValueError):
                continue
    return pressure


def _monotonic_ns() -> int:
    """Return a monotonic nanosecond tick with a lightweight test fallback."""
    clock = getattr(time, "monotonic_ns", None)
    if callable(clock):
        return int(clock())
    return int(time.monotonic() * 1_000_000_000)


class _SampleClock:
    """Keep one sample's clock reads consistent without losing elapsed time."""

    __slots__ = ("start", "_start_ns")

    def __init__(self) -> None:
        self.start = time.monotonic()
        self._start_ns = _monotonic_ns()

    def now(self) -> float:
        elapsed_ns = _monotonic_ns() - self._start_ns
        return self.start + max(0.0, elapsed_ns / 1_000_000_000)


class SystemMonitor:
    """Collect CPU, RAM, and optional GPU utilization metrics."""

    _GPU_QUERY_TIMEOUT_SEC = 1.0
    _GPU_PROCESS_QUERY_TIMEOUT_SEC = 5.0
    _PROCESS_COMMAND_LIMIT = 16_384
    _PROCESS_TEXT_LIMIT = 4_096
    _GPU_SUMMARY_FIELDS = (
        "index,name,uuid,utilization.gpu,memory.used,memory.total"
    )
    _GPU_DETAIL_FIELDS = (
        f"{_GPU_SUMMARY_FIELDS},utilization.memory,memory.free,"
        "temperature.gpu,"
        "fan.speed,power.draw,power.limit,pstate,compute_mode,"
        "clocks.current.graphics,clocks.current.memory,pci.bus_id,"
        "driver_version"
    )
    _GPU_SUMMARY_KEYS = (
        "id",
        "index",
        "name",
        "uuid",
        "util",
        "mem_used",
        "mem_total",
        "sampled_at",
    )

    def __init__(self, *, gpu_ttl_sec: float = 1.5) -> None:
        self._gpu_lock = threading.Lock()
        self._gpu_process_lock = threading.Lock()
        self._gpu_cache: List[Dict[str, Any]] = []
        self._gpu_cache_at: float = 0.0
        self._gpu_cache_valid: bool = False
        self._gpu_cache_has_details: bool = False
        self._gpu_process_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._gpu_process_cache_at: float = 0.0
        self._gpu_process_cache_valid: bool = False
        self._gpu_process_error: str = ""
        try:
            ttl = float(gpu_ttl_sec)
        except (TypeError, ValueError):
            ttl = 1.5
        self._gpu_ttl_sec: float = max(0.0, ttl)
        self._gpu_available: bool = True
        self._gpu_detail_query_supported: bool = True
        self._gpu_fail_count: int = 0
        self._gpu_max_fails: int = 3
        self._gpu_disabled_at: float = 0.0
        self._gpu_retry_sec: float = 30.0

    def sample(
        self,
        *,
        include_processes: bool = True,
        detail: bool | None = None,
        allow_stale_gpu: bool = True,
        include_memory_details: bool = False,
    ) -> Dict[str, Any]:
        """Collect metrics, optionally rejecting GPU data after a query failure."""

        include_detail = include_processes if detail is None else bool(detail)
        memory = psutil.virtual_memory()
        return {
            "cpu_percent": psutil.cpu_percent(),
            "mem_percent": memory.percent,
            "mem_total_bytes": memory.total,
            "mem_available_bytes": memory.available,
            **({"memory_details": self.sample_memory_details(memory)} if include_memory_details else {}),
            "gpus": self._get_gpu_metrics(
                include_processes=include_processes,
                detail=include_detail,
                allow_stale=allow_stale_gpu,
            ),
        }

    @staticmethod
    def sample_cpu_cores() -> list[float]:
        """Measure logical CPU use over a short interval when requested."""
        return psutil.cpu_percent(interval=0.2, percpu=True)

    def sample_cpu_details(self) -> dict[str, Any]:
        # Use the per-core sample's existing interval for the host-wide time split.
        before = psutil.cpu_times()._asdict()
        cores = self.sample_cpu_cores()
        after = psutil.cpu_times()._asdict()
        fields = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal")
        times = {key: max(0, after[key] - before[key]) for key in fields if key in before and key in after}
        # On BSD interrupt time is separate. Windows interrupt/DPC already count as system time.
        if os.name != "nt" and "interrupt" in after and "interrupt" in before:
            times["irq"] = max(0, after["interrupt"] - before["interrupt"])
        total = sum(times.values())
        return {"per_core_percent": cores, "time_percent": {
            key: round(value * 100 / total, 1) for key, value in times.items() if total
        }}

    @staticmethod
    def top_cpu_processes() -> list[dict[str, Any]]:
        before = _process_cpu_times()
        started = time.monotonic()
        time.sleep(0.25)
        after = _process_cpu_times()
        elapsed = time.monotonic() - started
        if elapsed <= 0:
            return []
        # Compare the same PID and creation time. One fully occupied core is 100%.
        active = ((value - before[key], key[0]) for key, value in after.items()
                  if key in before and value > before[key])
        return [{"pid": pid, "name": _process_name(pid), "cpu_percent": delta * 100 / elapsed}
                for delta, pid in heapq.nlargest(10, active)]

    @staticmethod
    def process_snapshot() -> list[dict[str, Any]]:
        """One explicit full-host sample. Command lines are read only for a selected PID."""
        before = _process_cpu_times()
        start = time.monotonic()
        directory = list(_process_directory())
        time.sleep(max(0, 0.25 - (time.monotonic() - start)))
        after = _process_cpu_times()
        elapsed = time.monotonic() - start
        initial_ids = dict(before.keys())
        final_ids = dict(after.keys())
        rows = []
        for pid, parent, name, rss in directory:
            created = final_ids.get(pid, initial_ids.get(pid))
            if pid in initial_ids and initial_ids[pid] != created:
                continue  # The directory entry could belong to either instance.
            first, last = before.get((pid, created)), after.get((pid, created))
            percent = round((last - first) * 100 / elapsed, 1) if first is not None and last is not None and last >= first and elapsed > 0 else None
            rows.append({"pid": pid, "parent_pid": parent, "name": name, "rss_bytes": rss,
                         "cpu_percent": percent, "created_at": created})
        return rows

    @staticmethod
    def local_filesystems() -> list[dict[str, Any]]:
        if os.name == "nt":
            from pyruns.utils.windows_memory import fixed_drives
            mounts = dict.fromkeys(fixed_drives(), "")
        else:
            # Filter using the mount table before statvfs; avoid network mounts and automounters.
            local = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "vfat", "exfat",
                     "ntfs", "ntfs3", "apfs", "hfs", "ufs"}
            table = {p.mountpoint: p.fstype for p in psutil.disk_partitions(all=True)}
            remote_roots = [path.rstrip("/") + "/" for path, fs in table.items()
                            if fs in {"nfs", "nfs4", "autofs", "cifs", "smb3", "9p", "ceph"} or fs.startswith("fuse")]
            mounts = {path: fs for path, fs in table.items()
                      if (fs in local or (path == "/" and fs == "overlay"))
                      and not any(path.startswith(root) for root in remote_roots)}
        rows = []
        for path, kind in mounts.items():
            try:
                usage = psutil.disk_usage(path)
            except (OSError, psutil.Error):
                continue
            rows.append({"mount": path, "kind": kind, "free": usage.free, "total": usage.total})
        return rows

    @staticmethod
    def device_activity(kind: str, *, initial: bool) -> dict[str, Any]:
        first = _device_counters(kind)
        if not initial or not first or not first["devices"]:
            return {"current": first, "previous": None}
        time.sleep(0.25)
        result = {"current": _device_counters(kind), "previous": first}
        if kind == "network":
            try:
                links = psutil.net_if_stats()
            except (OSError, psutil.Error, NotImplementedError):
                links = {}
            result["links"] = {name: {"up": link.isup, "speed_mbps": link.speed, "mtu": link.mtu}
                               for name, link in links.items()}
        return result

    @staticmethod
    def temperatures() -> list[dict[str, Any]]:
        read = getattr(psutil, "sensors_temperatures", None)
        if not read:
            return []
        try:
            chips = read()
        except (OSError, psutil.Error, NotImplementedError):
            return []
        rows = []
        for chip, sensors in chips.items():
            for sensor in sensors:
                if sensor.current is None or not math.isfinite(sensor.current):
                    continue
                rows.append({"chip": chip, "label": sensor.label, "current": sensor.current,
                             "high": sensor.high if sensor.high is not None and math.isfinite(sensor.high) else None,
                             "critical": sensor.critical if sensor.critical is not None and math.isfinite(sensor.critical) else None})
        return rows

    @staticmethod
    def host_details() -> dict[str, Any]:
        try:
            load = os.getloadavg() if hasattr(os, "getloadavg") else None
        except OSError:
            load = None
        return {
            "os": f"{platform.system()} {platform.release()}",
            "architecture": platform.machine(),
            "logical_cpus": os.cpu_count(),
            "uptime_seconds": max(0, time.time() - psutil.boot_time()),
            "load_average": load,
            "pressure": _linux_pressure(),
        }

    @staticmethod
    def sample_memory_details(memory=None) -> Dict[str, int | None]:
        """Reuse the web summary's RAM snapshot; swap can be unavailable independently."""
        if memory is None:
            memory = psutil.virtual_memory()
        try:
            swap = psutil.swap_memory()
        except (OSError, psutil.Error, NotImplementedError):
            swap = None
        return {
            "cached_bytes": getattr(memory, "cached", None),
            "buffers_bytes": getattr(memory, "buffers", None),
            **{f"{field}_bytes": getattr(memory, field) for field in ("active", "inactive", "shared", "free", "slab", "wired")
               if hasattr(memory, field)},
            "swap_used_bytes": swap.used if swap is not None else None,
            "swap_total_bytes": swap.total if swap is not None else None,
        }

    @staticmethod
    def top_memory_processes() -> list[Dict[str, Any]]:
        """Read RSS once per accessible process and look up only the top ten names."""
        top = heapq.nlargest(10, _process_working_sets(), key=lambda row: (row[1], -row[0]))
        return [{"pid": pid, "name": _process_name(pid), "rss_bytes": rss} for pid, rss in top]

    @staticmethod
    def sample_disk_io(*, counters_only: bool = False) -> Dict[str, Any] | None:
        """Warm up an opened view once; later polls need only one counter read."""
        before = _disk_counters()
        if before is None:
            return None
        if counters_only:
            return {"counters": before}

        time.sleep(0.25)
        after = _disk_counters()
        if after is None:
            return None
        elapsed = after["time"] - before["time"]
        deltas = {key: after[key] - before[key] for key in ("read_bytes", "write_bytes", "reads", "writes")}
        if elapsed <= 0 or any(delta < 0 for delta in deltas.values()):
            return None
        return {"counters": after, **{f"{key}_per_sec": delta / elapsed for key, delta in deltas.items()}}

    @staticmethod
    def _coerce_float(value: str, default: float = 0.0) -> float:
        """Parse one float-like CSV field safely."""

        try:
            return float(str(value or "").strip())
        except (TypeError, ValueError):
            return default

    @classmethod
    def _coerce_int(cls, value: str, default: int = 0) -> int:
        """Parse one integer-like CSV field safely."""

        try:
            return int(float(str(value or "").strip()))
        except (TypeError, ValueError, OverflowError):
            return default

    @staticmethod
    def _coerce_optional_float(value: Any) -> float | None:
        """Parse an optional NVIDIA value without turning ``N/A`` into zero."""

        if isinstance(value, bool):
            return None
        text = str("" if value is None else value).strip()
        normalized = text.strip("[]").strip().lower()
        if normalized in {"", "n/a", "na", "unknown", "not supported"}:
            return None
        try:
            number = float(text)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    @staticmethod
    def _coerce_optional_text(value: str) -> str:
        """Normalize an optional textual NVIDIA field."""

        text = str(value or "").strip()
        if text.strip("[]").strip().lower() in {
            "", "n/a", "na", "unknown", "not supported"
        }:
            return ""
        return text

    @staticmethod
    def _read_process_value(process: Any, method_name: str) -> Any:
        """Read one psutil value without losing other process metadata."""

        try:
            return getattr(process, method_name)()
        except Exception:
            return None

    @classmethod
    def _bounded_process_text(
        cls,
        value: Any,
        *,
        limit: int | None = None,
    ) -> str:
        if not isinstance(value, str):
            return ""
        text = value.strip()
        max_chars = (
            cls._PROCESS_TEXT_LIMIT
            if limit is None
            else max(0, int(limit))
        )
        return text[:max_chars]

    @staticmethod
    def _optional_process_number(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) else None

    @classmethod
    def _format_process_command(cls, value: Any) -> tuple[str, bool]:
        if isinstance(value, (list, tuple)):
            argv = [str(item) for item in value]
            try:
                text = (
                    subprocess.list2cmdline(argv)
                    if os.name == "nt"
                    else shlex.join(argv)
                )
            except (TypeError, ValueError):
                text = " ".join(argv)
        elif isinstance(value, str):
            text = value
        else:
            text = ""
        text = text.strip()
        truncated = len(text) > cls._PROCESS_COMMAND_LIMIT
        return text[: cls._PROCESS_COMMAND_LIMIT], truncated

    @classmethod
    def _process_details(cls, pid: int) -> Dict[str, Any]:
        """Return bounded, best-effort OS metadata for one selected process."""

        details: Dict[str, Any] = {
            "available": False,
            "user": "unknown",
            "process_name": "",
            "status": "",
            "executable": "",
            "command_line": "",
            "command_line_truncated": False,
            "working_directory": "",
            "created_at": None,
            "host_memory_mb": None,
            "host_memory_percent": None,
            "thread_count": None,
            "parent_pid": None,
        }
        if pid < 0:
            return details
        try:
            process = psutil.Process(pid)
            details["available"] = True
            with process.oneshot():
                username = cls._bounded_process_text(
                    cls._read_process_value(process, "username")
                )
                details["user"] = username or "unknown"
                details["process_name"] = cls._bounded_process_text(
                    cls._read_process_value(process, "name")
                )
                details["status"] = cls._bounded_process_text(
                    cls._read_process_value(process, "status")
                )
                details["executable"] = cls._bounded_process_text(
                    cls._read_process_value(process, "exe")
                )
                details["working_directory"] = cls._bounded_process_text(
                    cls._read_process_value(process, "cwd")
                )
                command, truncated = cls._format_process_command(
                    cls._read_process_value(process, "cmdline")
                )
                details["command_line"] = command
                details["command_line_truncated"] = truncated
                created_at = cls._optional_process_number(
                    cls._read_process_value(process, "create_time")
                )
                details["created_at"] = (
                    created_at if created_at and created_at > 0 else None
                )
                memory_info = cls._read_process_value(process, "memory_info")
                rss = cls._optional_process_number(
                    getattr(memory_info, "rss", None)
                )
                details["host_memory_mb"] = (
                    max(0.0, rss / (1024 * 1024))
                    if rss is not None
                    else None
                )
                memory_percent = cls._optional_process_number(
                    cls._read_process_value(process, "memory_percent")
                )
                details["host_memory_percent"] = (
                    max(0.0, memory_percent)
                    if memory_percent is not None
                    else None
                )
                thread_count = cls._optional_process_number(
                    cls._read_process_value(process, "num_threads")
                )
                details["thread_count"] = (
                    max(0, int(thread_count))
                    if thread_count is not None
                    else None
                )
                parent_pid = cls._optional_process_number(
                    cls._read_process_value(process, "ppid")
                )
                details["parent_pid"] = (
                    max(0, int(parent_pid))
                    if parent_pid is not None
                    else None
                )
        except Exception:
            pass
        return details

    @classmethod
    def get_process_details(cls, pid: int) -> Dict[str, Any]:
        """Return detailed metadata for one process on explicit request."""

        if isinstance(pid, bool) or pid <= 0:
            raise ValueError("Process ID must be a positive integer.")
        return {"pid": pid, **cls._process_details(pid)}

    @staticmethod
    def _parse_csv_rows(output: str) -> List[List[str]]:
        """Parse NVIDIA CSV without assuming names contain no commas."""

        return [
            [item.strip() for item in row]
            for row in csv.reader(output.splitlines(), skipinitialspace=True)
            if any(str(item).strip() for item in row)
        ]

    def _query_nvidia_smi(self, fields: str, *, scope: str) -> str:
        """Run one ``nvidia-smi`` CSV query and return stripped text."""

        query_flag = (
            "--query-gpu" if scope == "gpu" else "--query-compute-apps"
        )
        return subprocess.check_output(
            [
                "nvidia-smi",
                f"{query_flag}={fields}",
                "--format=csv,noheader,nounits",
            ],
            timeout=(self._GPU_QUERY_TIMEOUT_SEC if scope == "gpu"
                     else self._GPU_PROCESS_QUERY_TIMEOUT_SEC),
            stderr=subprocess.PIPE,
            **hidden_subprocess_kwargs(),
        ).decode("utf-8", errors="replace").strip()

    def _query_gpu_snapshot(self, *, detail: bool) -> tuple[str, bool]:
        """Query GPU rows and report whether detailed fields were returned."""

        if not detail or not self._gpu_detail_query_supported:
            return (
                self._query_nvidia_smi(
                    self._GPU_SUMMARY_FIELDS,
                    scope="gpu",
                ),
                False,
            )
        try:
            return (
                self._query_nvidia_smi(
                    self._GPU_DETAIL_FIELDS,
                    scope="gpu",
                ),
                True,
            )
        except subprocess.CalledProcessError:
            result = self._query_nvidia_smi(
                self._GPU_SUMMARY_FIELDS,
                scope="gpu",
            )
            self._gpu_detail_query_supported = False
            return result, False

    def _get_gpu_processes(self) -> Dict[str, List[Dict[str, Any]]]:
        """Return GPU processes keyed by GPU UUID."""

        out = self._query_nvidia_smi(
            "gpu_uuid,pid,process_name,used_memory",
            scope="compute",
        )

        processes_by_uuid: Dict[str, List[Dict[str, Any]]] = {}
        users_by_pid: Dict[int, str] = {}
        for parts in self._parse_csv_rows(out):
            if len(parts) < 4:
                raise ValueError("NVIDIA returned an unrecognized GPU process response.")

            gpu_uuid, pid_raw, process_name, memory_raw = parts[:4]
            if not gpu_uuid:
                continue

            pid = self._coerce_int(pid_raw, default=-1)
            if pid not in users_by_pid:
                user = "unknown"
                if pid > 0:
                    try:
                        user = psutil.Process(pid).username() or "unknown"
                    except (psutil.Error, OSError):
                        # Exited, inaccessible, or outside this PID namespace.
                        pass
                users_by_pid[pid] = user
            process_info = {
                "pid": pid,
                "name": process_name or "unknown",
                "user": users_by_pid[pid],
                "memory_mb": self._coerce_optional_float(memory_raw),
            }
            processes_by_uuid.setdefault(gpu_uuid, []).append(process_info)

        for process_list in processes_by_uuid.values():
            process_list.sort(
                key=lambda item: (
                    float(item.get("memory_mb") or -1.0),
                    int(item.get("pid", -1)),
                ),
                reverse=True,
            )

        return processes_by_uuid

    def _get_cached_gpu_processes(
        self,
        *,
        refresh: bool,
        now: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> tuple[Dict[str, List[Dict[str, Any]]], str]:
        """Share one process query without blocking device-only requests."""

        with self._gpu_process_lock:
            if now is None:
                now = time.monotonic()
            if clock is None:
                clock = time.monotonic
            process_error = self._gpu_process_error
            cache_expired = (
                self._gpu_ttl_sec <= 0
                or now - self._gpu_process_cache_at >= self._gpu_ttl_sec
            )
            if refresh and (
                (not self._gpu_process_cache_valid and not process_error)
                or cache_expired
            ):
                try:
                    processes = self._get_gpu_processes()
                except subprocess.TimeoutExpired:
                    process_error = (
                        "NVIDIA process query timed out after "
                        f"{self._GPU_PROCESS_QUERY_TIMEOUT_SEC:g}s. Retry to refresh."
                    )
                except Exception as exc:
                    detail = getattr(exc, "stderr", None) or getattr(exc, "output", None) or str(exc)
                    if isinstance(detail, bytes):
                        detail = detail.decode("utf-8", errors="replace")
                    process_error = f"Could not query NVIDIA processes: {str(detail).strip()[:512]}"
                else:
                    self._gpu_process_cache = processes
                    self._gpu_process_cache_valid = True
                    process_error = ""
                self._gpu_process_cache_at = clock()
                self._gpu_process_error = process_error
            if self._gpu_process_cache_valid:
                return self._gpu_process_cache, process_error
            if not refresh:
                process_error = "GPU process data is unavailable because NVIDIA device discovery failed."
            return {}, process_error

    def _attach_gpu_processes(
        self,
        gpus: List[Dict[str, Any]],
        *,
        include_processes: bool,
        refresh_processes: bool = True,
        now: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> List[Dict[str, Any]]:
        """Attach optional, separately cached process data to GPU rows."""

        processes_by_uuid: Dict[str, List[Dict[str, Any]]] = {}
        process_error = ""
        if include_processes:
            processes_by_uuid, process_error = self._get_cached_gpu_processes(
                refresh=refresh_processes,
                now=now,
                clock=clock,
            )

        result = [
            {
                **gpu,
                "processes": list(
                    processes_by_uuid.get(str(gpu.get("uuid", "")), [])
                ),
                **({"processes_error": process_error} if process_error else {}),
            }
            for gpu in gpus
        ]
        return result

    @staticmethod
    def _copy_cached_gpu_rows(
        gpus: List[Dict[str, Any]],
        *,
        detail: bool = True,
    ) -> List[Dict[str, Any]]:
        """Return well-formed cached rows without another GPU query."""

        return [
            {
                **(
                    gpu
                    if detail
                    else {
                        key: gpu.get(key)
                        for key in SystemMonitor._GPU_SUMMARY_KEYS
                    }
                ),
                "processes": list(gpu.get("processes") or []),
            }
            for gpu in gpus
        ]

    def _get_gpu_metrics(
        self,
        *,
        include_processes: bool = True,
        detail: bool | None = None,
        allow_stale: bool = True,
    ) -> List[Dict[str, Any]]:
        """Return cached GPU metrics and load process details on demand."""

        include_detail = include_processes if detail is None else bool(detail)
        clock = _SampleClock()
        with self._gpu_lock:
            gpus, refresh_processes = self._get_gpu_metrics_locked(
                detail=include_detail,
                allow_stale=allow_stale,
                now=clock.start,
                clock=clock.now,
            )
        return self._attach_gpu_processes(
            gpus,
            include_processes=include_processes,
            refresh_processes=refresh_processes,
            now=clock.now(),
            clock=clock.now,
        )

    def _get_gpu_metrics_locked(
        self,
        *,
        detail: bool,
        allow_stale: bool,
        now: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> tuple[List[Dict[str, Any]], bool]:
        """Return device rows and whether process discovery can proceed."""

        if now is None:
            now = time.monotonic()
        if clock is None:
            clock = time.monotonic
        cache_fresh = now - self._gpu_cache_at < self._gpu_ttl_sec
        cache_satisfies_request = (
            not detail
            or self._gpu_cache_has_details
            or not self._gpu_detail_query_supported
        )
        if (
            self._gpu_cache_valid
            and cache_fresh
            and cache_satisfies_request
        ):
            cached_gpus = self._copy_cached_gpu_rows(
                self._gpu_cache,
                detail=detail,
            )
            return cached_gpus, True

        if not self._gpu_available:
            if now - self._gpu_disabled_at < self._gpu_retry_sec:
                return (
                    self._copy_cached_gpu_rows(
                        self._gpu_cache if allow_stale else [],
                        detail=detail,
                    ),
                    allow_stale and bool(self._gpu_cache),
                )
            self._gpu_available = True
            self._gpu_fail_count = 0

        try:
            out, has_details = self._query_gpu_snapshot(
                detail=detail,
            )
            gpus: List[Dict[str, Any]] = []
            sampled_at = clock()
            for parts in self._parse_csv_rows(out):
                if len(parts) < 6:
                    continue

                index = self._coerce_int(parts[0], default=0)
                name = parts[1] or f"GPU {index}"
                uuid = parts[2]
                gpu_info = {
                    "id": index,
                    "index": index,
                    "name": name,
                    "uuid": uuid,
                    "sampled_at": sampled_at,
                    "util": self._coerce_optional_float(parts[3]),
                    "mem_used": self._coerce_optional_float(parts[4]),
                    "mem_total": self._coerce_optional_float(parts[5]),
                }
                if has_details:
                    gpu_info.update(
                        {
                            "mem_util": self._coerce_optional_float(
                                parts[6] if len(parts) > 6 else ""
                            ),
                            "mem_free": self._coerce_optional_float(
                                parts[7] if len(parts) > 7 else ""
                            ),
                            "temperature_c": self._coerce_optional_float(
                                parts[8] if len(parts) > 8 else ""
                            ),
                            "fan_speed_pct": self._coerce_optional_float(
                                parts[9] if len(parts) > 9 else ""
                            ),
                            "power_draw_w": self._coerce_optional_float(
                                parts[10] if len(parts) > 10 else ""
                            ),
                            "power_limit_w": self._coerce_optional_float(
                                parts[11] if len(parts) > 11 else ""
                            ),
                            "performance_state": self._coerce_optional_text(
                                parts[12] if len(parts) > 12 else ""
                            ),
                            "compute_mode": self._coerce_optional_text(
                                parts[13] if len(parts) > 13 else ""
                            ),
                            "graphics_clock_mhz": self._coerce_optional_float(
                                parts[14] if len(parts) > 14 else ""
                            ),
                            "memory_clock_mhz": self._coerce_optional_float(
                                parts[15] if len(parts) > 15 else ""
                            ),
                            "pci_bus_id": self._coerce_optional_text(
                                parts[16] if len(parts) > 16 else ""
                            ),
                            "driver_version": self._coerce_optional_text(
                                parts[17] if len(parts) > 17 else ""
                            ),
                        }
                    )
                gpus.append(gpu_info)

            self._gpu_cache = gpus
            self._gpu_cache_at = sampled_at
            self._gpu_cache_valid = True
            self._gpu_cache_has_details = has_details
            self._gpu_fail_count = 0
            self._gpu_disabled_at = 0.0
            return gpus, True
        except Exception:
            self._gpu_fail_count += 1
            if self._gpu_fail_count >= self._gpu_max_fails:
                self._gpu_available = False
                self._gpu_disabled_at = clock()
            return (
                self._copy_cached_gpu_rows(
                    self._gpu_cache if allow_stale else [],
                    detail=detail,
                ),
                allow_stale and bool(self._gpu_cache),
            )
