"""GPU-aware admission control for local task scheduling."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
import threading
from typing import Any, Callable, Dict, List, Optional, Protocol

from pyruns._config import DEFAULT_GPU_MIN_FREE_MEMORY_GB
from pyruns.core.system_metrics import SystemMonitor
from pyruns.utils.gpu_wait import GpuWaitRule, parse_gpu_wait_rule


CUDA_VISIBLE_DEVICES = "CUDA_VISIBLE_DEVICES"
PYRUNS_ASSIGNED_GPUS = "PYRUNS_ASSIGNED_GPUS"
_STABLE_SAMPLE_MAX_GAP_SECONDS = 1.0
GPU_SELECTION_AUTO = "auto"
GPU_SELECTION_SPECIFIED = "specified"


@dataclass(frozen=True)
class GpuDevice:
    """One GPU snapshot normalized for scheduling decisions."""

    index: int
    name: str
    uuid: str
    memory_used_mb: float | None
    memory_total_mb: float | None
    compute_util_pct: float | None

    def __post_init__(self) -> None:
        for field_name in ("memory_used_mb", "memory_total_mb", "compute_util_pct"):
            object.__setattr__(
                self, field_name,
                SystemMonitor._coerce_optional_float(getattr(self, field_name)),
            )

    @classmethod
    def from_metric(cls, metric: Dict[str, Any]) -> "GpuDevice":
        return cls(
            index=int(metric.get("index", metric.get("id", 0)) or 0),
            name=str(metric.get("name", "") or "GPU"),
            uuid=str(metric.get("uuid", "") or ""),
            memory_used_mb=metric.get("mem_used"),
            memory_total_mb=metric.get("mem_total"),
            compute_util_pct=metric.get("util"),
        )

    @property
    def _memory_metrics_available(self) -> bool:
        return (
            self.memory_used_mb is not None
            and self.memory_total_mb is not None
            and self.memory_total_mb > 0
            and 0 <= self.memory_used_mb <= self.memory_total_mb
        )

    @property
    def metrics_available(self) -> bool:
        return (
            self._memory_metrics_available
            and self.compute_util_pct is not None
            and 0 <= self.compute_util_pct <= 100
        )

    @property
    def memory_used_pct(self) -> float | None:
        if not self._memory_metrics_available:
            return None
        assert self.memory_used_mb is not None and self.memory_total_mb is not None
        return (self.memory_used_mb / self.memory_total_mb) * 100.0

    @property
    def free_memory_mb(self) -> float | None:
        if not self._memory_metrics_available:
            return None
        assert self.memory_total_mb is not None and self.memory_used_mb is not None
        return self.memory_total_mb - self.memory_used_mb

    @property
    def free_memory_gb(self) -> float | None:
        free = self.free_memory_mb
        return free / 1024.0 if free is not None else None


class GpuProvider(Protocol):
    def sample(self) -> List[GpuDevice]:
        """Return a normalized GPU snapshot."""


class SystemGpuProvider:
    """GPU provider backed by the existing ``SystemMonitor``."""

    def __init__(self, monitor: Optional[SystemMonitor] = None) -> None:
        self.monitor = monitor or SystemMonitor(gpu_ttl_sec=_STABLE_SAMPLE_MAX_GAP_SECONDS)

    def sample(self) -> List[GpuDevice]:
        try:
            snapshot = self.monitor.sample(
                include_processes=False,
                allow_stale_gpu=False,
            )
        except TypeError:
            # Keep monitors with either earlier sample() signature working.
            try:
                snapshot = self.monitor.sample(include_processes=False)
            except TypeError:
                snapshot = self.monitor.sample()
        metrics = snapshot.get("gpus", [])
        if not isinstance(metrics, list):
            return []
        return [GpuDevice.from_metric(metric) for metric in metrics if isinstance(metric, dict)]


@dataclass
class GpuSchedulerConfig:
    enabled: bool = False
    task_mode: str = "single"
    selection_mode: str = GPU_SELECTION_AUTO
    gpus_per_task: int = 1
    device_ids: List[int] = field(default_factory=list)
    memory_used_pct: float = 100.0
    min_free_memory_gb: float = DEFAULT_GPU_MIN_FREE_MEMORY_GB
    compute_used_pct: float = 30.0
    stable_seconds: float = 15.0
    max_wait_seconds: float = 172800.0
    max_tasks_per_gpu: int = 1
    respect_cuda_visible_devices: bool = True
    require_same_gpu_model: bool = False

    def __post_init__(self) -> None:
        self.stable_seconds = max(0.0, _coerce_float(self.stable_seconds, 15.0))
        self.selection_mode = _coerce_selection_mode(self.selection_mode)

    @classmethod
    def from_settings(cls, settings: Dict[str, Any]) -> "GpuSchedulerConfig":
        task_mode = str(settings.get("gpu_scheduler_task_mode", "single") or "single").strip().lower()
        task_mode = "multi" if task_mode == "multi" else "single"
        return cls(
            enabled=_coerce_bool(settings.get("gpu_scheduler_enabled", False), False),
            task_mode=task_mode,
            selection_mode=settings.get("gpu_scheduler_selection_mode", GPU_SELECTION_AUTO),
            gpus_per_task=max(1, _coerce_int(settings.get("gpu_scheduler_gpus_per_task"), 1)),
            device_ids=_coerce_device_ids(settings.get("gpu_scheduler_device_ids", [])),
            min_free_memory_gb=max(
                0.0,
                _coerce_float(
                    settings.get("gpu_scheduler_min_free_memory_gb"),
                    DEFAULT_GPU_MIN_FREE_MEMORY_GB,
                ),
            ),
            compute_used_pct=100.0 - _coerce_pct(settings.get("gpu_scheduler_min_idle_pct"), 70.0),
            stable_seconds=max(0.0, _coerce_float(settings.get("gpu_scheduler_stable_seconds"), 15.0)),
            max_wait_seconds=max(0.0, _coerce_float(settings.get("gpu_scheduler_max_wait_seconds"), 172800.0)),
            respect_cuda_visible_devices=_coerce_bool(settings.get("gpu_scheduler_respect_cuda_visible_devices", True), True),
            require_same_gpu_model=_coerce_bool(settings.get("gpu_scheduler_require_same_gpu_model", False), False),
        )

    @classmethod
    def from_wait_rule(cls, value: str) -> "GpuSchedulerConfig":
        rule = parse_gpu_wait_rule(value)
        return cls(
            enabled=rule.enabled,
            task_mode="multi" if rule.gpu_count > 1 else "single",
            selection_mode=GPU_SELECTION_SPECIFIED if rule.device_ids else GPU_SELECTION_AUTO,
            gpus_per_task=rule.gpu_count,
            device_ids=list(rule.device_ids),
            min_free_memory_gb=rule.min_free_memory_gb,
            compute_used_pct=100.0 - rule.min_idle_pct,
            stable_seconds=rule.stable_seconds,
            max_wait_seconds=rule.max_wait_seconds,
        )

    def to_wait_rule(self) -> str:
        """Serialize the effective admission policy for one run.

        The compact rule is stored with a queued attempt so a later change to
        project settings cannot change an already submitted run.  The rule
        format intentionally contains only the public GPU Queue fields.
        """
        if not self.enabled:
            return "off"
        return GpuWaitRule(
            enabled=True,
            gpu_count=self.required_gpu_count,
            device_ids=tuple(self.device_ids) if self.uses_specified_devices else (),
            min_free_memory_gb=self.min_free_memory_gb,
            min_idle_pct=100.0 - self.compute_used_pct,
            stable_seconds=self.stable_seconds,
            max_wait_seconds=self.max_wait_seconds,
        ).canonical

    @property
    def required_gpu_count(self) -> int:
        if self.task_mode == "multi":
            return max(1, int(self.gpus_per_task or 1))
        return 1

    @property
    def uses_specified_devices(self) -> bool:
        return self.selection_mode == GPU_SELECTION_SPECIFIED


@dataclass(frozen=True)
class GpuAssignment:
    task_name: str
    run_index: int
    gpu_ids: List[int]
    cuda_visible_devices: str
    env: Dict[str, str]
    waited_seconds: float


@dataclass(frozen=True)
class GpuDecision:
    assignment: Optional[GpuAssignment]
    reason: str
    snapshot: List[GpuDevice]
    eligible_gpu_count: int = 0
    total_gpu_count: int = 0
    devices: List["GpuDeviceDecision"] = field(default_factory=list)


@dataclass(frozen=True)
class GpuDeviceDecision:
    """One device's eligibility result for UI and diagnostics."""

    index: int
    name: str
    uuid: str
    eligible: bool
    reason: str
    memory_used_pct: float | None
    free_memory_gb: float | None
    compute_util_pct: float | None
    stable_elapsed_seconds: float = 0.0


class GpuResourceScheduler:
    """Small in-memory GPU reservation manager.

    Admission checks resample on each scheduling pass. ``stable_seconds``
    controls how long a GPU must remain eligible before it can be reserved.
    """

    def __init__(
        self,
        provider: Optional[GpuProvider] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        import time

        self.provider = provider or SystemGpuProvider()
        self.clock = clock or time.monotonic
        self._snapshot: List[GpuDevice] = []
        self._snapshot_at: float = -10**12
        self._eligible_since: Dict[tuple[Any, ...], float] = {}
        self._eligible_last_seen: Dict[tuple[Any, ...], float] = {}
        self._reservations: Dict[str, List[int]] = {}
        self._lock = threading.RLock()

    def snapshot(self, config: GpuSchedulerConfig, *, now: float | None = None) -> List[GpuDevice]:
        with self._lock:
            started_at = self.clock()
            sample_at = started_at if now is None else now
            self._snapshot = self.provider.sample()
            # GPU queries are not observations of the entire time they take.
            sample_at += max(0.0, self.clock() - started_at)
            self._snapshot_at = sample_at
            self._refresh_eligible_since(config, sample_at)
            return self._snapshot

    def release(self, task_name: str) -> None:
        with self._lock:
            self._reservations.pop(str(task_name), None)

    def reserved_task_names(self) -> set[str]:
        with self._lock:
            return set(self._reservations)

    def sync_reservations(self, reservations: Dict[str, List[int]]) -> None:
        """Replace local reservations with active assignments recovered from disk."""

        normalized: Dict[str, List[int]] = {}
        for task_name, gpu_ids in (reservations or {}).items():
            clean_ids: List[int] = []
            for gpu_id in gpu_ids or []:
                try:
                    parsed = int(gpu_id)
                except (TypeError, ValueError):
                    continue
                if parsed not in clean_ids:
                    clean_ids.append(parsed)
            if clean_ids:
                normalized[str(task_name)] = clean_ids
        with self._lock:
            self._reservations = normalized

    def try_reserve(
        self,
        task_name: str,
        run_index: int,
        config: GpuSchedulerConfig,
        *,
        task_env: Dict[str, str] | None,
        queued_since: float | None = None,
        refresh_snapshot: bool = True,
    ) -> GpuDecision:
        with self._lock:
            now = self.clock()
            env = {str(k): str(v) for k, v in (task_env or {}).items() if str(k)}
            snapshot = self.snapshot(config, now=now) if refresh_snapshot else list(self._snapshot)
            if not refresh_snapshot:
                self._refresh_eligible_since(config, self._snapshot_at)
            now = self.clock()
            waited = max(0.0, now - queued_since) if queued_since is not None else 0.0

            existing_cuda = str(env.get(CUDA_VISIBLE_DEVICES, "") or "").strip()
            if existing_cuda and not any(part.strip() for part in existing_cuda.split(",")):
                existing_cuda = ""
            if config.respect_cuda_visible_devices and CUDA_VISIBLE_DEVICES in env and not existing_cuda:
                return self._decision(None, "CUDA_VISIBLE_DEVICES exposes no GPUs", snapshot, [])
            requested_tokens, parse_error = _parse_cuda_visible_devices(existing_cuda) if existing_cuda else ([], "")
            if existing_cuda and config.respect_cuda_visible_devices and parse_error:
                return self._decision(None, parse_error, snapshot, [])

            requested_ids: List[int] = []
            if requested_tokens and config.respect_cuda_visible_devices:
                requested_ids, resolve_error = self._resolve_cuda_visible_devices(requested_tokens)
                if resolve_error:
                    return self._decision(None, resolve_error, snapshot, [])

            device_decisions = self._device_decisions(
                config, now, allowed_ids=set(requested_ids) if requested_ids else None,
            )

            if requested_ids and config.respect_cuda_visible_devices:
                required_ids = requested_ids
                visible = existing_cuda
                inject_cuda = False
                if config.uses_specified_devices:
                    required_ids, reason = self._configured_fixed_ids(config)
                    if not required_ids:
                        return self._decision(None, reason, snapshot, device_decisions)
                    missing = [gpu_id for gpu_id in required_ids if gpu_id not in requested_ids]
                    if missing:
                        return self._decision(
                            None, f"GPU {missing[0]} outside CUDA_VISIBLE_DEVICES", snapshot, device_decisions,
                        )
                elif len(requested_ids) > config.required_gpu_count:
                    required_ids, reason = self._select_available_group(config, now, allowed_ids=set(requested_ids))
                    if not required_ids:
                        return self._decision(None, reason, snapshot, device_decisions)
                tokens_by_id = dict(zip(requested_ids, requested_tokens, strict=True))
                visible = ",".join(tokens_by_id[gpu_id] for gpu_id in required_ids)
                inject_cuda = visible != existing_cuda
            elif config.uses_specified_devices:
                required_ids, reason = self._configured_fixed_ids(config)
                if not required_ids:
                    return self._decision(None, reason, snapshot, device_decisions)
                visible = ",".join(str(gpu_id) for gpu_id in required_ids)
                inject_cuda = True
            else:
                required_ids = []
                visible = ""
                inject_cuda = True

            if required_ids:
                selected, reason = self._validate_fixed_ids(required_ids, config, now)
            else:
                selected, reason = self._select_available_group(config, now)

            if not selected:
                return self._decision(None, reason, snapshot, device_decisions)

            self._reservations[str(task_name)] = selected
            if not visible:
                visible = ",".join(str(gpu_id) for gpu_id in selected)
            injected_env = {PYRUNS_ASSIGNED_GPUS: ",".join(str(gpu_id) for gpu_id in selected)}
            if inject_cuda:
                injected_env[CUDA_VISIBLE_DEVICES] = visible
            assignment = GpuAssignment(
                task_name=task_name,
                run_index=run_index,
                gpu_ids=selected,
                cuda_visible_devices=visible,
                env=injected_env,
                waited_seconds=waited,
            )
            return self._decision(assignment, "assigned", snapshot, device_decisions)

    @staticmethod
    def _decision(
        assignment: Optional[GpuAssignment],
        reason: str,
        snapshot: List[GpuDevice],
        devices: List[GpuDeviceDecision],
    ) -> GpuDecision:
        return GpuDecision(
            assignment=assignment,
            reason=reason,
            snapshot=list(snapshot),
            eligible_gpu_count=sum(1 for device in devices if device.eligible),
            total_gpu_count=len(devices),
            devices=list(devices),
        )

    def _refresh_eligible_since(self, config: GpuSchedulerConfig, now: float) -> None:
        candidates = self._candidate_devices(config)
        limits = self._stability_limits(config)
        visible_keys = {(*limits, _gpu_stability_key(gpu)) for gpu in candidates}
        for gpu in candidates:
            key = (*limits, _gpu_stability_key(gpu))
            if self._meets_static_limits(gpu, config):
                last_seen = self._eligible_last_seen.get(key)
                # A long sampling gap means we did not observe every second in the stable window.
                if (
                    last_seen is None
                    or now < last_seen
                    or now - last_seen > _STABLE_SAMPLE_MAX_GAP_SECONDS
                ):
                    self._eligible_since[key] = now
                else:
                    self._eligible_since.setdefault(key, now)
                self._eligible_last_seen[key] = now
            else:
                self._eligible_since.pop(key, None)
                self._eligible_last_seen.pop(key, None)
        for key in list(self._eligible_since):
            if key[:-1] == limits and key not in visible_keys:
                self._eligible_since.pop(key, None)
        for key in list(self._eligible_last_seen):
            if key[:-1] == limits and key not in visible_keys:
                self._eligible_last_seen.pop(key, None)

    @staticmethod
    def _stability_limits(config: GpuSchedulerConfig) -> tuple[Any, ...]:
        return (
            config.memory_used_pct, config.min_free_memory_gb,
            config.compute_used_pct, tuple(config.device_ids),
        )

    def _candidate_devices(self, config: GpuSchedulerConfig) -> List[GpuDevice]:
        allowed = set(config.device_ids or [])
        devices = [gpu for gpu in self._snapshot if not allowed or gpu.index in allowed]
        devices.sort(key=lambda gpu: (
            not gpu.metrics_available,
            -(gpu.free_memory_mb or 0.0),
            gpu.compute_util_pct or 0.0,
            gpu.index,
        ))
        return devices

    def _select_available_group(
        self, config: GpuSchedulerConfig, now: float, *, allowed_ids: set[int] | None = None,
    ) -> tuple[List[int], str]:
        required_count = config.required_gpu_count
        eligible: List[GpuDevice] = []
        blocked: List[str] = []
        for gpu in self._candidate_devices(config):
            if allowed_ids is not None and gpu.index not in allowed_ids:
                continue
            reason = self._blocked_reason(gpu, config, now)
            if reason:
                blocked.append(reason)
                continue
            eligible.append(gpu)

        if len(eligible) >= required_count:
            if required_count > 1 and config.require_same_gpu_model:
                same_model_ids, same_model_reason = self._select_same_model_group(eligible, required_count)
                if same_model_ids:
                    return same_model_ids, "assigned"
                return [], same_model_reason
            return [gpu.index for gpu in eligible[:required_count]], "assigned"

        if not self._snapshot:
            return [], "no NVIDIA GPU metrics available"
        if eligible:
            return [], f"need {required_count} eligible GPUs, only {len(eligible)} available"
        return [], "; ".join(blocked[:3]) or f"waiting for GPUs to be stable for {config.stable_seconds:g}s"

    def _select_same_model_group(self, devices: List[GpuDevice], required_count: int) -> tuple[List[int], str]:
        groups: Dict[str, List[GpuDevice]] = {}
        for gpu in devices:
            model = _gpu_model_name(gpu)
            group = groups.setdefault(model, [])
            group.append(gpu)
            if len(group) >= required_count:
                return [item.index for item in group[:required_count]], "assigned"

        if not groups:
            return [], f"need {required_count} eligible GPUs with same model"
        best_model, best_group = max(groups.items(), key=lambda item: len(item[1]))
        return [], f"need {required_count} eligible GPUs with same model, best {best_model} has {len(best_group)}"

    def _configured_fixed_ids(self, config: GpuSchedulerConfig) -> tuple[List[int], str]:
        requested_ids = list(config.device_ids or [])
        required_count = config.required_gpu_count
        if len(requested_ids) < required_count:
            return [], f"specified mode needs {required_count} GPU IDs, only {len(requested_ids)} configured"
        if len(requested_ids) > required_count:
            return [], f"specified mode needs exactly {required_count} GPU IDs, got {len(requested_ids)} configured"
        return requested_ids, "assigned"

    def _validate_fixed_ids(
        self,
        requested_ids: List[int],
        config: GpuSchedulerConfig,
        now: float,
    ) -> tuple[List[int], str]:
        required_count = config.required_gpu_count
        if len(requested_ids) < required_count:
            return [], f"need {required_count} requested GPUs, only {len(requested_ids)} provided"

        allowed = set(config.device_ids or [])
        devices_by_id = {gpu.index: gpu for gpu in self._snapshot}
        selected_devices: List[GpuDevice] = []
        for gpu_id in requested_ids:
            if allowed and gpu_id not in allowed:
                return [], f"GPU {gpu_id} outside configured GPU pool"
            gpu = devices_by_id.get(gpu_id)
            if gpu is None:
                return [], f"GPU {gpu_id} unavailable"
            reason = self._blocked_reason(gpu, config, now)
            if reason:
                return [], reason
            selected_devices.append(gpu)
        same_model_reason = self._same_model_violation(selected_devices, config, scope="requested")
        if same_model_reason:
            return [], same_model_reason
        return list(requested_ids), "assigned"

    def _resolve_cuda_visible_devices(self, tokens: List[str]) -> tuple[List[int], str]:
        """Resolve numeric, GPU UUID, and parent-addressable MIG masks to physical GPUs."""

        resolved: List[int] = []
        for token in tokens:
            if token.isdigit():
                gpu_id = int(token)
            else:
                physical_uuid = _physical_uuid_from_cuda_token(token)
                if not physical_uuid:
                    return [], f"CUDA_VISIBLE_DEVICES entry {token!r} cannot be mapped to a physical GPU"
                matches = [
                    gpu.index
                    for gpu in self._snapshot
                    if _uuid_matches(physical_uuid, gpu.uuid)
                ]
                if not matches:
                    return [], f"CUDA_VISIBLE_DEVICES device {token!r} unavailable"
                if len(matches) > 1:
                    return [], f"CUDA_VISIBLE_DEVICES device {token!r} is ambiguous"
                gpu_id = matches[0]
            if gpu_id in resolved:
                return [], (
                    "CUDA_VISIBLE_DEVICES entries map to the same physical "
                    f"GPU {gpu_id}; distinct reservation cannot be guaranteed"
                )
            resolved.append(gpu_id)
        return resolved, ""

    def _same_model_violation(self, devices: List[GpuDevice], config: GpuSchedulerConfig, *, scope: str) -> str:
        if not config.require_same_gpu_model or len(devices) <= 1:
            return ""
        models = sorted({_gpu_model_name(gpu) for gpu in devices})
        if len(models) <= 1:
            return ""
        return f"{scope} GPUs must use the same model, got {', '.join(models)}"

    def _blocked_reason(self, gpu: GpuDevice, config: GpuSchedulerConfig, now: float) -> str:
        if not gpu.metrics_available:
            return f"GPU {gpu.index} metrics unavailable or invalid"
        if now < self._snapshot_at or now - self._snapshot_at > _STABLE_SAMPLE_MAX_GAP_SECONDS:
            return f"GPU {gpu.index} metrics expired; waiting for a fresh snapshot"
        reserved = self._reserved_count(gpu.index)
        if reserved >= config.max_tasks_per_gpu:
            return f"GPU {gpu.index} reserved ({reserved}/{config.max_tasks_per_gpu})"
        memory_used_pct = gpu.memory_used_pct
        # The frozen snapshot passed the availability guard above.
        assert memory_used_pct is not None
        if memory_used_pct > config.memory_used_pct:
            return f"GPU {gpu.index} memory {memory_used_pct:.0f}% > {config.memory_used_pct:g}%"
        free_memory_gb = gpu.free_memory_gb
        assert free_memory_gb is not None
        if free_memory_gb < config.min_free_memory_gb:
            return f"GPU {gpu.index} free {free_memory_gb:.1f} GiB < {config.min_free_memory_gb:g} GiB"
        compute_util_pct = gpu.compute_util_pct
        assert compute_util_pct is not None
        if compute_util_pct > config.compute_used_pct:
            return (
                f"GPU {gpu.index} idle {100 - compute_util_pct:.0f}% < {100 - config.compute_used_pct:g}% "
                f"(compute {compute_util_pct:.0f}% > {config.compute_used_pct:g}%)"
            )
        since = self._eligible_since.get((*self._stability_limits(config), _gpu_stability_key(gpu)))
        observed = self._stable_elapsed_seconds(gpu, config)
        if since is None or observed < config.stable_seconds:
            return f"GPU {gpu.index} stabilizing {observed:.1f}/{config.stable_seconds:g}s"
        return ""

    def _stable_elapsed_seconds(self, gpu: GpuDevice, config: GpuSchedulerConfig) -> float:
        since = self._eligible_since.get((*self._stability_limits(config), _gpu_stability_key(gpu)))
        return 0.0 if since is None else max(0.0, self._snapshot_at - since)

    def _device_decisions(
        self, config: GpuSchedulerConfig, now: float, *, allowed_ids: set[int] | None = None,
    ) -> List[GpuDeviceDecision]:
        decisions: List[GpuDeviceDecision] = []
        for gpu in sorted(self._candidate_devices(config), key=lambda item: item.index):
            if allowed_ids is not None and gpu.index not in allowed_ids:
                continue
            reason = self._blocked_reason(gpu, config, now)
            decisions.append(
                GpuDeviceDecision(
                    index=gpu.index,
                    name=gpu.name,
                    uuid=gpu.uuid,
                    eligible=not reason,
                    reason=reason,
                    memory_used_pct=gpu.memory_used_pct,
                    free_memory_gb=gpu.free_memory_gb,
                    compute_util_pct=gpu.compute_util_pct,
                    stable_elapsed_seconds=self._stable_elapsed_seconds(gpu, config),
                )
            )
        return decisions

    def _meets_static_limits(self, gpu: GpuDevice, config: GpuSchedulerConfig) -> bool:
        if not gpu.metrics_available:
            return False
        memory_used_pct = gpu.memory_used_pct
        assert memory_used_pct is not None
        if not memory_used_pct <= config.memory_used_pct:
            return False
        free_memory_gb = gpu.free_memory_gb
        assert free_memory_gb is not None
        if not free_memory_gb >= config.min_free_memory_gb:
            return False
        compute_util_pct = gpu.compute_util_pct
        assert compute_util_pct is not None
        return compute_util_pct <= config.compute_used_pct

    def _reserved_count(self, gpu_id: int) -> int:
        return sum(1 for gpu_ids in self._reservations.values() if gpu_id in gpu_ids)


def format_gpu_queue_block(title: str, lines: List[str]) -> str:
    """Format a Pyruns-owned GPU queue event for ``queue.log``."""

    clean_title = str(title or "GPU").strip().upper()
    clean_lines = [str(line).strip() for line in lines if str(line).strip()]
    summary = clean_lines[0] if clean_lines else ""
    body_lines = clean_lines[1:]

    header = f"[PYRUNS] [{clean_title}]"
    if summary:
        header = f"{header} {summary}"
    block = [header]
    block.extend(f"[PYRUNS]   {line}" for line in body_lines)
    return "\n".join(block) + "\n"


def format_gpu_rule(config: GpuSchedulerConfig) -> str:
    rule = (
        f"Rule: GPU idle >= {100 - config.compute_used_pct:g}%; "
        f"free memory >= {config.min_free_memory_gb:g} GiB; "
        f"stable for {config.stable_seconds:g}s"
    )
    if config.uses_specified_devices:
        rule += "; specified GPUs only"
    if config.require_same_gpu_model and config.required_gpu_count > 1:
        rule += "; same model required"
    return rule


def _gpu_model_name(gpu: GpuDevice) -> str:
    return str(gpu.name or "GPU").strip() or "GPU"


def _gpu_stability_key(gpu: GpuDevice) -> str:
    uuid = str(gpu.uuid or "").strip().lower()
    return f"uuid:{uuid}" if uuid else f"index:{gpu.index}"


_GPU_UUID_RE = re.compile(r"^GPU-[A-Za-z0-9-]+$")
_MIG_PARENT_RE = re.compile(r"^(MIG-)?(GPU-[A-Za-z0-9-]+)(?:/\d+/\d+)?$")
_MIG_UUID_RE = re.compile(r"^MIG-[A-Za-z0-9-]+$")


def _parse_cuda_visible_devices(value: str) -> tuple[List[str], str]:
    parts = [part.strip() for part in str(value or "").split(",") if part.strip()]
    if not parts:
        return [], ""
    parsed: List[str] = []
    seen: set[str] = set()
    for part in parts:
        if not (part.isdigit() or _GPU_UUID_RE.fullmatch(part) or _MIG_PARENT_RE.fullmatch(part) or _MIG_UUID_RE.fullmatch(part)):
            return [], f"invalid CUDA_VISIBLE_DEVICES entry {part!r}"
        normalized = part.lower()
        if normalized in seen:
            return [], f"duplicate CUDA_VISIBLE_DEVICES entry {part!r}"
        parsed.append(part)
        seen.add(normalized)
    return parsed, ""


def _physical_uuid_from_cuda_token(token: str) -> str:
    if _GPU_UUID_RE.fullmatch(token):
        return token
    match = _MIG_PARENT_RE.fullmatch(token)
    if match:
        return match.group(2)
    return ""


def _uuid_matches(requested: str, actual: str) -> bool:
    requested_key = str(requested or "").strip().lower()
    actual_key = str(actual or "").strip().lower()
    return bool(requested_key and actual_key and (actual_key == requested_key or actual_key.startswith(requested_key)))


def _coerce_int(value: Any, default: int) -> int:
    try:
        parsed = float(str(value).strip())
        if not math.isfinite(parsed):
            return default
        return int(parsed)
    except (TypeError, ValueError, OverflowError):
        return default


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _coerce_float(value: Any, default: float) -> float:
    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _coerce_pct(value: Any, default: float) -> float:
    return min(100.0, max(0.0, _coerce_float(value, default)))


def _coerce_selection_mode(value: Any) -> str:
    text = str(value or GPU_SELECTION_AUTO).strip().lower()
    return GPU_SELECTION_SPECIFIED if text == GPU_SELECTION_SPECIFIED else GPU_SELECTION_AUTO


def _coerce_device_ids(value: Any) -> List[int]:
    if value in (None, "", "auto"):
        return []
    if isinstance(value, str):
        raw_items = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        return []
    ids: List[int] = []
    seen: set[int] = set()
    for raw in raw_items:
        text = str(raw).strip()
        if text.isdigit():
            value = int(text)
            if value not in seen:
                ids.append(value)
                seen.add(value)
    return ids
