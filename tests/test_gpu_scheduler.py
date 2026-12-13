from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from pyruns.core.executor import _detect_cuda_oom_text
from pyruns.core.task_manager import TaskManager
from pyruns.core.gpu_scheduler import (
    GpuDevice,
    GpuResourceScheduler,
    GpuSchedulerConfig,
    SystemGpuProvider,
    format_gpu_queue_block,
)


class SequenceGpuProvider:
    def __init__(self, snapshots: list[list[GpuDevice]]):
        self.snapshots = snapshots
        self.calls = 0

    def sample(self) -> list[GpuDevice]:
        self.calls += 1
        index = min(self.calls - 1, len(self.snapshots) - 1)
        return self.snapshots[index]


def _gpu(
    index: int,
    *,
    used: float,
    total: float = 40960.0,
    util: float = 0.0,
    name: str | None = None,
    uuid: str | None = None,
) -> GpuDevice:
    return GpuDevice(
        index=index,
        name=name or f"GPU {index}",
        uuid=uuid or f"GPU-{index}",
        memory_used_mb=used,
        memory_total_mb=total,
        compute_util_pct=util,
    )


def _warm_stable_window(scheduler: GpuResourceScheduler, now: list[float], config: GpuSchedulerConfig) -> None:
    scheduler.snapshot(config)
    deadline = now[0] + config.stable_seconds
    while now[0] < deadline:
        now[0] = min(deadline, now[0] + 1.0)
        scheduler.snapshot(config)


def test_system_gpu_provider_default_monitor_refreshes_within_stable_sample_gap():
    provider = SystemGpuProvider()

    assert provider.monitor._gpu_ttl_sec <= 1.0


@pytest.mark.parametrize("max_fails", [1, 3])
def test_gpu_scheduler_waits_for_fresh_metrics_after_query_failure(monkeypatch, max_fails):
    now = [100.0]
    available = [True]
    monkeypatch.setattr("pyruns.core.system_metrics.time", SimpleNamespace(monotonic=lambda: now[0]))
    provider = SystemGpuProvider()
    provider.monitor._gpu_max_fails = max_fails

    def query_snapshot(*, detail):
        if not available[0]:
            raise OSError("NVIDIA query unavailable")
        return "0, GPU, GPU-AAA, 5, 1024, 81920\n", False

    monkeypatch.setattr(provider.monitor, "_query_gpu_snapshot", query_snapshot)
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(enabled=True, stable_seconds=2)
    assert scheduler.try_reserve("task-a", 1, config, task_env={}).assignment is None

    available[0] = False
    now[0] = 101.0
    failed = scheduler.try_reserve("task-a", 1, config, task_env={})
    now[0] = 102.0
    still_failed = scheduler.try_reserve("task-a", 1, config, task_env={})
    assert still_failed.assignment is None
    assert failed.snapshot == still_failed.snapshot == []
    assert provider.monitor.sample(include_processes=False)["gpus"][0]["uuid"] == "GPU-AAA"

    available[0] = True
    for timestamp in (135.0, 136.0):
        now[0] = timestamp
        recovering = scheduler.try_reserve("task-a", 1, config, task_env={})
        assert recovering.assignment is None
        assert "stabilizing" in recovering.reason
    now[0] = 137.0
    assert scheduler.try_reserve("task-a", 1, config, task_env={}).assignment is not None


@pytest.mark.parametrize("bad_values", [
    "[N/A], 1024, 81920",
    "5, [N/A], 81920",
    "5, 1024, Infinity",
])
def test_gpu_scheduler_keeps_unavailable_gpu_blocked_while_healthy_gpu_can_run(monkeypatch, bad_values):
    now = [100.0]
    monkeypatch.setattr("pyruns.core.system_metrics.time", SimpleNamespace(monotonic=lambda: now[0]))
    provider = SystemGpuProvider()
    output = f"0, GPU, GPU-AAA, {bad_values}\n1, GPU, GPU-BBB, 5, 4096, 81920\n"
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(enabled=True, stable_seconds=1)
    with patch.object(provider.monitor, "_query_gpu_snapshot", return_value=(output, False)):
        assert scheduler.try_reserve("task-a", 1, config, task_env={}).assignment is None
        now[0] += 1.0
        decision = scheduler.try_reserve("task-a", 1, config, task_env={})
    assert decision.assignment is not None
    assert decision.assignment.gpu_ids == [1]
    assert decision.devices[0].eligible is False
    assert "metrics" in decision.devices[0].reason
    diagnostic = TaskManager._gpu_device_status_lines(decision, config)[0]
    assert "GPU 0 [blocked]" in diagnostic
    assert "metrics unavailable or invalid" in diagnostic
    assert "stable unknown" in diagnostic


@pytest.mark.parametrize("used,total", [(1e308, 1e-308), (-1e308, 1e308), (0, 0)])
def test_invalid_gpu_memory_cannot_overflow_queue_diagnostics(used, total):
    device = _gpu(0, used=used, total=total, util=5)
    scheduler = GpuResourceScheduler(provider=SequenceGpuProvider([[device]]), clock=lambda: 100.0)
    decision = scheduler.try_reserve("task-a", 1, GpuSchedulerConfig(enabled=True), task_env={})
    json.dumps(asdict(decision), allow_nan=False)
    assert decision.assignment is None
    assert decision.devices[0].memory_used_pct is None
    assert decision.devices[0].free_memory_gb is None


def test_gpu_scheduler_reserves_multi_gpu_after_stable_window():
    now = [100.0]
    provider = SequenceGpuProvider([
        [_gpu(0, used=4096, util=0), _gpu(1, used=8192, util=10)],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="multi",
        gpus_per_task=2,
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=4,
    )

    first = scheduler.try_reserve("task-a", 1, config, task_env={})
    assert first.assignment is None
    assert "stabilizing 0.0/4s" in first.reason
    assert [device.stable_elapsed_seconds for device in first.devices] == [0.0, 0.0]

    second_task = scheduler.try_reserve("task-b", 1, config, task_env={})
    assert second_task.assignment is None
    assert provider.calls == 2

    for timestamp in (101.0, 102.0, 103.0):
        now[0] = timestamp
        warming = scheduler.try_reserve("task-a", 1, config, task_env={})
        assert warming.assignment is None
        assert [device.stable_elapsed_seconds for device in warming.devices] == [timestamp - 100.0] * 2

    now[0] = 104.0
    assigned = scheduler.try_reserve("task-a", 1, config, task_env={})
    assert assigned.assignment is not None
    assert assigned.assignment.gpu_ids == [0, 1]
    assert assigned.assignment.env["CUDA_VISIBLE_DEVICES"] == "0,1"
    assert assigned.assignment.env["PYRUNS_ASSIGNED_GPUS"] == "0,1"
    assert [device.stable_elapsed_seconds for device in assigned.devices] == [4.0, 4.0]

    blocked_by_reservation = scheduler.try_reserve("task-b", 1, config, task_env={})
    assert blocked_by_reservation.assignment is None
    assert "reserved" in blocked_by_reservation.reason
    assert all(not device.eligible for device in blocked_by_reservation.devices)
    assert [device.stable_elapsed_seconds for device in blocked_by_reservation.devices] == [4.0, 4.0]

    scheduler.release("task-a")
    released = scheduler.try_reserve("task-b", 1, config, task_env={})
    assert released.assignment is not None
    assert released.assignment.gpu_ids == [0, 1]


def test_gpu_scheduler_synced_reservations_block_new_assignments():
    now = [20.0]
    provider = SequenceGpuProvider([[_gpu(0, used=1024, util=0)]])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(enabled=True, task_mode="single", stable_seconds=1)
    _warm_stable_window(scheduler, now, config)

    scheduler.sync_reservations({"remote": [0]})
    decision = scheduler.try_reserve("local", 1, config, task_env={})

    assert decision.assignment is None
    assert "GPU 0 reserved (1/1)" in decision.reason


def test_gpu_device_decisions_report_separate_stability_progress():
    now = [0.0]
    ready = _gpu(0, used=1024)
    second_ready = _gpu(1, used=1024)
    second_busy = _gpu(1, used=1024, util=80)
    scheduler = GpuResourceScheduler(
        provider=SequenceGpuProvider([
            [ready, second_busy], [ready, second_ready],
            [ready, second_ready], [ready, second_busy],
        ]),
        clock=lambda: now[0],
    )
    config = GpuSchedulerConfig.from_wait_rule("2-8-70-2-1")

    for timestamp, elapsed in enumerate(([0, 0], [1, 0], [2, 1], [3, 0])):
        now[0] = float(timestamp)
        decision = scheduler.try_reserve("two-cards", 1, config, task_env={})
        assert decision.assignment is None
        assert [device.stable_elapsed_seconds for device in decision.devices] == elapsed
        assert [device.eligible for device in decision.devices] == [timestamp >= 2, False]


def test_gpu_scheduler_respects_existing_cuda_visible_devices_when_parseable():
    now = [10.0]
    provider = SequenceGpuProvider([
        [_gpu(0, used=1024, util=0), _gpu(1, used=2048, util=0), _gpu(2, used=1024, util=0)],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        gpus_per_task=1,
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
        respect_cuda_visible_devices=True,
    )
    _warm_stable_window(scheduler, now, config)

    decision = scheduler.try_reserve(
        "manual",
        1,
        config,
        task_env={"CUDA_VISIBLE_DEVICES": "1,2"},
    )

    assert decision.assignment is not None
    assert decision.assignment.gpu_ids == [2]
    assert decision.assignment.cuda_visible_devices == "2"
    assert decision.assignment.env == {"PYRUNS_ASSIGNED_GPUS": "2", "CUDA_VISIBLE_DEVICES": "2"}


def test_gpu_scheduler_resolves_uuid_and_mig_masks_before_reserving():
    now = [10.0]
    provider = SequenceGpuProvider([[_gpu(0, used=1024, uuid="GPU-uuid-0")]])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
        respect_cuda_visible_devices=True,
    )

    _warm_stable_window(scheduler, now, config)
    uuid_decision = scheduler.try_reserve(
        "manual-uuid",
        1,
        config,
        task_env={"CUDA_VISIBLE_DEVICES": "GPU-uuid-0"},
    )
    scheduler.release("manual-uuid")
    mig_decision = scheduler.try_reserve(
        "manual-mig",
        1,
        config,
        task_env={"CUDA_VISIBLE_DEVICES": "MIG-GPU-uuid-0/0/1"},
    )

    assert uuid_decision.assignment is not None
    assert uuid_decision.assignment.gpu_ids == [0]
    assert uuid_decision.assignment.cuda_visible_devices == "GPU-uuid-0"
    assert mig_decision.assignment is not None
    assert mig_decision.assignment.gpu_ids == [0]
    assert mig_decision.assignment.env == {"PYRUNS_ASSIGNED_GPUS": "0"}
    assert mig_decision.assignment.cuda_visible_devices == "MIG-GPU-uuid-0/0/1"


def test_gpu_scheduler_single_mode_skips_blocked_devices_and_prefers_most_free_memory():
    now = [20.0]
    provider = SequenceGpuProvider([
        [
            _gpu(0, used=30000, util=5),
            _gpu(1, used=2048, util=10),
            _gpu(2, used=1024, util=91),
        ],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
    )
    _warm_stable_window(scheduler, now, config)

    decision = scheduler.try_reserve("single", 1, config, task_env={})

    assert decision.assignment is not None
    assert decision.assignment.gpu_ids == [1]
    assert decision.assignment.env["CUDA_VISIBLE_DEVICES"] == "1"


def test_gpu_scheduler_limits_to_gpu_pool_and_reports_insufficient_multi_gpu_capacity():
    now = [30.0]
    provider = SequenceGpuProvider([
        [
            _gpu(0, used=1024, util=0),
            _gpu(1, used=1024, util=0),
            _gpu(2, used=1024, util=0),
        ],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="multi",
        gpus_per_task=2,
        device_ids=[2],
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
    )
    _warm_stable_window(scheduler, now, config)

    decision = scheduler.try_reserve("multi", 1, config, task_env={})

    assert decision.assignment is None
    assert decision.reason == "need 2 eligible GPUs, only 1 available"


def test_gpu_scheduler_multi_mode_can_request_one_gpu_when_limit_is_one():
    now = [35.0]
    provider = SequenceGpuProvider([[_gpu(0, used=1024, util=0)]])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="multi",
        gpus_per_task=1,
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
    )
    _warm_stable_window(scheduler, now, config)

    decision = scheduler.try_reserve("multi-one", 1, config, task_env={})

    assert decision.assignment is not None
    assert decision.assignment.gpu_ids == [0]
    assert decision.assignment.env["CUDA_VISIBLE_DEVICES"] == "0"


def test_gpu_scheduler_specified_selection_waits_for_configured_single_gpu():
    now = [36.0]
    provider = SequenceGpuProvider([
        [
            _gpu(0, used=1024, util=0),
            _gpu(2, used=4096, util=0),
        ],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        selection_mode="specified",
        device_ids=[2],
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
    )
    _warm_stable_window(scheduler, now, config)

    decision = scheduler.try_reserve("specified-single", 1, config, task_env={})

    assert decision.assignment is not None
    assert decision.assignment.gpu_ids == [2]
    assert decision.assignment.env["CUDA_VISIBLE_DEVICES"] == "2"


def test_gpu_scheduler_specified_selection_requires_exact_configured_count():
    provider = SequenceGpuProvider([[_gpu(0, used=1024), _gpu(1, used=1024), _gpu(2, used=1024)]])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: 37.0)
    too_few_config = GpuSchedulerConfig(
        enabled=True,
        task_mode="multi",
        selection_mode="specified",
        gpus_per_task=2,
        device_ids=[0],
        stable_seconds=1,
    )
    too_many_config = GpuSchedulerConfig(
        enabled=True,
        task_mode="multi",
        selection_mode="specified",
        gpus_per_task=2,
        device_ids=[0, 1, 2],
        stable_seconds=1,
    )

    too_few = scheduler.try_reserve("specified-too-few", 1, too_few_config, task_env={})
    too_many = scheduler.try_reserve("specified-too-many", 1, too_many_config, task_env={})

    assert too_few.assignment is None
    assert too_few.reason == "specified mode needs 2 GPU IDs, only 1 configured"
    assert too_many.assignment is None
    assert too_many.reason == "specified mode needs exactly 2 GPU IDs, got 3 configured"


def test_gpu_scheduler_specified_multi_waits_for_configured_ids():
    now = [38.0]
    provider = SequenceGpuProvider([
        [
            _gpu(0, used=1024, util=0),
            _gpu(1, used=4096, util=0),
            _gpu(2, used=1024, util=0),
        ],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="multi",
        selection_mode="specified",
        gpus_per_task=2,
        device_ids=[1, 2],
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
    )
    _warm_stable_window(scheduler, now, config)

    decision = scheduler.try_reserve("specified-multi", 1, config, task_env={})

    assert decision.assignment is not None
    assert decision.assignment.gpu_ids == [1, 2]
    assert decision.assignment.env["CUDA_VISIBLE_DEVICES"] == "1,2"


def test_gpu_scheduler_requires_same_model_when_auto_selecting_multi_gpu():
    now = [39.0]
    provider = SequenceGpuProvider([
        [
            _gpu(0, used=1024, total=81920, util=0, name="RTX 4090"),
            _gpu(1, used=4096, total=40960, util=0, name="A800"),
            _gpu(2, used=4096, total=40960, util=0, name="A800"),
        ],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="multi",
        gpus_per_task=2,
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
        require_same_gpu_model=True,
    )
    _warm_stable_window(scheduler, now, config)

    decision = scheduler.try_reserve("same-model", 1, config, task_env={})

    assert decision.assignment is not None
    assert decision.assignment.gpu_ids == [1, 2]
    assert decision.assignment.env["CUDA_VISIBLE_DEVICES"] == "1,2"


def test_gpu_scheduler_waits_when_same_model_group_is_too_small():
    now = [39.5]
    provider = SequenceGpuProvider([
        [
            _gpu(0, used=1024, total=81920, util=0, name="RTX 4090"),
            _gpu(1, used=1024, total=40960, util=0, name="A800"),
            _gpu(2, used=1024, total=40960, util=0, name="L40S"),
        ],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="multi",
        gpus_per_task=2,
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
        require_same_gpu_model=True,
    )
    _warm_stable_window(scheduler, now, config)

    decision = scheduler.try_reserve("same-model-missing", 1, config, task_env={})

    assert decision.assignment is None
    assert decision.reason == "need 2 eligible GPUs with same model, best RTX 4090 has 1"


def test_gpu_scheduler_allows_same_gpu_concurrency_until_configured_limit():
    now = [40.0]
    provider = SequenceGpuProvider([[_gpu(0, used=1024, util=0)]])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
        max_tasks_per_gpu=2,
    )
    _warm_stable_window(scheduler, now, config)

    first = scheduler.try_reserve("task-a", 1, config, task_env={})
    second = scheduler.try_reserve("task-b", 1, config, task_env={})
    third = scheduler.try_reserve("task-c", 1, config, task_env={})

    assert first.assignment is not None
    assert first.assignment.gpu_ids == [0]
    assert second.assignment is not None
    assert second.assignment.gpu_ids == [0]
    assert third.assignment is None
    assert third.reason == "GPU 0 reserved (2/2)"

    scheduler.release("task-a")
    after_release = scheduler.try_reserve("task-c", 1, config, task_env={})
    assert after_release.assignment is not None
    assert after_release.assignment.gpu_ids == [0]


def test_gpu_scheduler_waits_when_no_gpu_metrics_are_available():
    provider = SequenceGpuProvider([[]])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: 50.0)
    config = GpuSchedulerConfig(enabled=True, task_mode="single", stable_seconds=1)

    decision = scheduler.try_reserve("no-gpu", 1, config, task_env={})

    assert decision.assignment is None
    assert decision.reason == "no NVIDIA GPU metrics available"


def test_gpu_scheduler_resamples_each_check_but_waits_for_stable_window():
    now = [50.0]
    provider = SequenceGpuProvider([
        [],
        [_gpu(0, used=1024, util=0)],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
    )

    first = scheduler.try_reserve("no-gpu-a", 1, config, task_env={})
    second = scheduler.try_reserve("no-gpu-b", 1, config, task_env={})

    assert first.assignment is None
    assert second.assignment is None
    assert provider.calls == 2
    assert "stabilizing 0.0/1s" in second.reason

    now[0] = 50.5
    still_warming = scheduler.try_reserve("gpu-warming", 1, config, task_env={})
    assert still_warming.assignment is None
    assert "stabilizing 0.5/1s" in still_warming.reason

    now[0] = 51.0
    scheduler.snapshot(config)
    now[0] = 52.0
    assigned = scheduler.try_reserve("gpu-ready", 1, config, task_env={})

    assert assigned.assignment is not None
    assert assigned.assignment.gpu_ids == [0]


def test_gpu_scheduler_restarts_stable_window_after_unsampled_gap():
    now = [70.0]
    provider = SequenceGpuProvider([
        [_gpu(0, used=1024, util=0)],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=4,
    )

    first = scheduler.try_reserve("gap", 1, config, task_env={})
    assert first.assignment is None

    now[0] = 74.1
    stale_sample = scheduler.try_reserve("gap", 1, config, task_env={})
    assert stale_sample.assignment is None
    assert "stabilizing 0.0/4s" in stale_sample.reason
    assert stale_sample.devices[0].stable_elapsed_seconds == 0.0

    for timestamp in (75.1, 76.1, 77.1):
        now[0] = timestamp
        warming = scheduler.try_reserve("gap", 1, config, task_env={})
        assert warming.assignment is None

    now[0] = 78.1
    assigned = scheduler.try_reserve("gap", 1, config, task_env={})
    assert assigned.assignment is not None
    assert assigned.assignment.gpu_ids == [0]


def test_gpu_scheduler_validates_fixed_cuda_devices_against_pool_and_required_count():
    now = [60.0]
    provider = SequenceGpuProvider([
        [_gpu(0, used=1024, util=0), _gpu(1, used=1024, util=0), _gpu(2, used=1024, util=0)],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="multi",
        gpus_per_task=2,
        device_ids=[0, 1],
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
        respect_cuda_visible_devices=True,
    )
    _warm_stable_window(scheduler, now, config)

    too_few = scheduler.try_reserve("manual-one", 1, config, task_env={"CUDA_VISIBLE_DEVICES": "0"})
    outside_pool = scheduler.try_reserve("manual-outside", 1, config, task_env={"CUDA_VISIBLE_DEVICES": "0,2"})

    assert too_few.assignment is None
    assert too_few.reason == "need 2 requested GPUs, only 1 provided"
    assert outside_pool.assignment is None
    assert outside_pool.reason == "GPU 2 outside configured GPU pool"


def test_gpu_scheduler_rejects_fixed_cuda_devices_when_same_model_required():
    now = [60.5]
    provider = SequenceGpuProvider([
        [
            _gpu(0, used=1024, util=0, name="A800"),
            _gpu(1, used=1024, util=0, name="RTX 4090"),
        ],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="multi",
        gpus_per_task=2,
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
        respect_cuda_visible_devices=True,
        require_same_gpu_model=True,
    )
    _warm_stable_window(scheduler, now, config)

    decision = scheduler.try_reserve("manual-mixed", 1, config, task_env={"CUDA_VISIBLE_DEVICES": "0,1"})

    assert decision.assignment is None
    assert decision.reason == "requested GPUs must use the same model, got A800, RTX 4090"


def test_gpu_scheduler_reports_fixed_cuda_device_block_reason_when_threshold_fails():
    provider = SequenceGpuProvider([
        [_gpu(0, used=30720, total=40960, util=0)],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: 61.0)
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        memory_used_pct=50,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
        respect_cuda_visible_devices=True,
    )

    decision = scheduler.try_reserve("manual-blocked", 1, config, task_env={"CUDA_VISIBLE_DEVICES": "0"})

    assert decision.assignment is None
    assert decision.reason == "GPU 0 memory 75% > 50%"


def test_gpu_scheduler_respects_blank_cuda_visible_devices_that_hide_all_gpus():
    now = [62.0]
    provider = SequenceGpuProvider([
        [_gpu(0, used=1024, util=0)],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
        respect_cuda_visible_devices=True,
    )
    _warm_stable_window(scheduler, now, config)

    decision = scheduler.try_reserve("blank-cuda", 1, config, task_env={"CUDA_VISIBLE_DEVICES": " , "})

    assert decision.assignment is None
    assert decision.reason == "CUDA_VISIBLE_DEVICES exposes no GPUs"


def test_gpu_queue_log_block_uses_compact_title_and_final_assignment(tmp_path: Path):
    block = format_gpu_queue_block(
        "GPU ASSIGNED",
        [
            "Run #3 assigned GPUs 0,1 after 00:03:42",
            "CUDA_VISIBLE_DEVICES=0,1",
        ],
    )

    assert "[PYRUNS] [GPU ASSIGNED] Run #3 assigned GPUs 0,1 after 00:03:42" in block
    assert "[PYRUNS]   CUDA_VISIBLE_DEVICES=0,1" in block
    assert "=================" not in block


def test_gpu_scheduler_config_normalizes_setting_variants():
    def check(settings, **expected):
        config = GpuSchedulerConfig.from_settings(settings)
        actual = {key: getattr(config, key) for key in expected}
        assert actual == expected

    check(
        {
            "gpu_scheduler_enabled": "false",
            "gpu_scheduler_respect_cuda_visible_devices": "off",
        },
        enabled=False,
        respect_cuda_visible_devices=False,
    )
    check(
        {
            "gpu_scheduler_enabled": "yes",
            "gpu_scheduler_respect_cuda_visible_devices": "on",
        },
        enabled=True,
        respect_cuda_visible_devices=True,
    )
    check(
        {},
        enabled=False,
        task_mode="single",
        selection_mode="auto",
        gpus_per_task=1,
        device_ids=[],
        memory_used_pct=100.0,
        min_free_memory_gb=8.0,
        compute_used_pct=30.0,
        stable_seconds=15.0,
        max_wait_seconds=172800.0,
        max_tasks_per_gpu=1,
        respect_cuda_visible_devices=True,
        require_same_gpu_model=False,
    )
    check(
        {"gpu_scheduler_task_mode": "multi", "gpu_scheduler_gpus_per_task": 1},
        gpus_per_task=1,
        required_gpu_count=1,
    )
    check(
        {
            "gpu_scheduler_memory_used_pct": 250,
            "gpu_scheduler_min_idle_pct": 105,
        },
        memory_used_pct=100.0,
        compute_used_pct=0.0,
    )
    check(
        {
            "gpu_scheduler_enabled": "maybe",
            "gpu_scheduler_selection_mode": "specified",
            "gpu_scheduler_device_ids": ["0", "0", "x", 2],
            "gpu_scheduler_gpus_per_task": "bad",
            "gpu_scheduler_min_free_memory_gb": -4,
            "gpu_scheduler_stable_seconds": 0,
            "gpu_scheduler_max_wait_seconds": 0,
            "gpu_scheduler_max_tasks_per_gpu": 0,
            "gpu_scheduler_require_same_gpu_model": "yes",
        },
        enabled=False,
        selection_mode="specified",
        device_ids=[0, 2],
        gpus_per_task=1,
        min_free_memory_gb=0.0,
        stable_seconds=0.0,
        max_wait_seconds=0.0,
        max_tasks_per_gpu=1,
        require_same_gpu_model=True,
    )
    check({"gpu_scheduler_selection_mode": "random"}, selection_mode="auto")
    check({"gpu_scheduler_min_free_memory_gb": "bad"}, min_free_memory_gb=8.0)
    check({"gpu_scheduler_device_ids": "auto"}, device_ids=[])
    check({"gpu_scheduler_device_ids": {"0": True}}, device_ids=[])
    check(
        {
            "gpu_scheduler_gpus_per_task": "Infinity",
            "gpu_scheduler_memory_used_pct": "NaN",
            "gpu_scheduler_min_free_memory_gb": "Infinity",
            "gpu_scheduler_min_idle_pct": "-Infinity",
            "gpu_scheduler_stable_seconds": "Infinity",
            "gpu_scheduler_max_wait_seconds": "NaN",
            "gpu_scheduler_max_tasks_per_gpu": "Infinity",
        },
        gpus_per_task=1,
        memory_used_pct=100.0,
        min_free_memory_gb=8.0,
        compute_used_pct=30.0,
        stable_seconds=15.0,
        max_wait_seconds=172800.0,
        max_tasks_per_gpu=1,
    )


def test_gpu_device_normalizes_metric_fallbacks_and_zero_total_memory():
    device = GpuDevice.from_metric({
        "id": "7",
        "mem_used": "10",
        "mem_total": "0",
        "util": "3",
    })

    assert device.index == 7
    assert device.name == "GPU"
    assert device.memory_used_mb == 10.0
    assert device.memory_used_pct is None
    assert device.free_memory_gb is None
    assert device.metrics_available is False


def test_system_gpu_provider_filters_non_dict_metrics_and_non_list_payloads():
    class Monitor:
        def __init__(self, payload):
            self.payload = payload

        def sample(self):
            return self.payload

    assert SystemGpuProvider(Monitor({"gpus": "bad"})).sample() == []
    devices = SystemGpuProvider(Monitor({"gpus": [{"index": 0}, "skip", {"id": 2}]})).sample()

    assert [device.index for device in devices] == [0, 2]


def test_system_gpu_provider_keeps_legacy_monitor_process_queries_disabled():
    class Monitor:
        def sample(self, *, include_processes=True):
            assert include_processes is False
            return {"gpus": [{"index": 0}]}

    assert [device.index for device in SystemGpuProvider(Monitor()).sample()] == [0]


def test_gpu_scheduler_rejects_duplicate_cuda_visible_devices_and_reports_missing_fixed_gpu():
    now = [70.0]
    provider = SequenceGpuProvider([
        [_gpu(0, used=1024, util=0)],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
        respect_cuda_visible_devices=True,
    )
    _warm_stable_window(scheduler, now, config)

    assigned = scheduler.try_reserve("manual-dup", 1, config, task_env={"CUDA_VISIBLE_DEVICES": "0,0"})
    missing = scheduler.try_reserve("manual-missing", 1, config, task_env={"CUDA_VISIBLE_DEVICES": "3"})

    assert assigned.assignment is None
    assert assigned.reason == "duplicate CUDA_VISIBLE_DEVICES entry '0'"
    assert missing.assignment is None
    assert missing.reason == "GPU 3 unavailable"


def test_gpu_scheduler_reports_memory_free_memory_and_compute_block_reasons():
    memory_config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        memory_used_pct=50,
        min_free_memory_gb=20,
        compute_used_pct=30,
        stable_seconds=1,
    )
    free_config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        memory_used_pct=90,
        min_free_memory_gb=20,
        compute_used_pct=30,
        stable_seconds=1,
    )
    compute_config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        memory_used_pct=90,
        min_free_memory_gb=20,
        compute_used_pct=30,
        stable_seconds=1,
    )

    memory_scheduler = GpuResourceScheduler(
        provider=SequenceGpuProvider([[_gpu(0, used=30720, total=40960, util=0)]]),
        clock=lambda: 80.0,
    )
    free_scheduler = GpuResourceScheduler(
        provider=SequenceGpuProvider([[_gpu(1, used=71680, total=81920, util=0)]]),
        clock=lambda: 80.0,
    )
    compute_scheduler = GpuResourceScheduler(
        provider=SequenceGpuProvider([[_gpu(2, used=1024, total=81920, util=80)]]),
        clock=lambda: 80.0,
    )

    assert "memory 75% > 50%" in memory_scheduler.try_reserve("mem", 1, memory_config, task_env={}).reason
    assert "free 10.0 GiB < 20 GiB" in free_scheduler.try_reserve("free", 1, free_config, task_env={}).reason
    assert "compute 80% > 30%" in compute_scheduler.try_reserve("compute", 1, compute_config, task_env={}).reason


def test_gpu_scheduler_clears_stable_window_for_devices_that_leave_pool():
    now = [90.0]
    provider = SequenceGpuProvider([
        [_gpu(0, used=1024, util=0), _gpu(1, used=1024, util=0)],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config_gpu_0 = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        device_ids=[0],
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=10,
    )
    config_gpu_1 = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        device_ids=[1],
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=10,
    )

    assert scheduler.try_reserve("warm-0", 1, config_gpu_0, task_env={}).assignment is None
    now[0] = 91.0
    assert scheduler.try_reserve("warm-1", 1, config_gpu_1, task_env={}).assignment is None

    now[0] = 101.0
    stale_gpu_0 = scheduler.try_reserve("stale-0", 1, config_gpu_0, task_env={})
    now[0] = 102.0
    restarted_gpu_1 = scheduler.try_reserve("restarted-1", 1, config_gpu_1, task_env={})
    for timestamp in range(103, 112):
        now[0] = float(timestamp)
        warming_gpu_1 = scheduler.try_reserve(f"warming-1-{timestamp}", 1, config_gpu_1, task_env={})
        assert warming_gpu_1.assignment is None

    now[0] = 112.0
    ready_gpu_1 = scheduler.try_reserve("ready-1", 1, config_gpu_1, task_env={})

    assert stale_gpu_0.assignment is None
    assert "GPU 0 stabilizing" in stale_gpu_0.reason
    assert restarted_gpu_1.assignment is None
    assert "GPU 1 stabilizing" in restarted_gpu_1.reason
    assert ready_gpu_1.assignment is not None
    assert ready_gpu_1.assignment.gpu_ids == [1]


def test_gpu_scheduler_ignores_existing_cuda_visible_devices_when_respect_is_disabled():
    now = [100.0]
    provider = SequenceGpuProvider([
        [_gpu(0, used=1024, util=0), _gpu(1, used=2048, util=0)],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        task_mode="single",
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
        respect_cuda_visible_devices=False,
    )
    _warm_stable_window(scheduler, now, config)

    decision = scheduler.try_reserve(
        "override",
        1,
        config,
        task_env={"CUDA_VISIBLE_DEVICES": "1"},
    )

    assert decision.assignment is not None
    assert decision.assignment.gpu_ids == [0]
    assert decision.assignment.env["CUDA_VISIBLE_DEVICES"] == "0"
    assert decision.assignment.env["PYRUNS_ASSIGNED_GPUS"] == "0"


def test_gpu_scheduler_rejects_blank_and_invalid_cuda_visible_devices_safely():
    scheduler = GpuResourceScheduler(provider=SequenceGpuProvider([[]]), clock=lambda: 110.0)
    config = GpuSchedulerConfig(enabled=True, task_mode="single", stable_seconds=1)

    blank = scheduler.try_reserve("blank", 1, config, task_env={"CUDA_VISIBLE_DEVICES": "  "})
    non_numeric = scheduler.try_reserve("bad", 1, config, task_env={"CUDA_VISIBLE_DEVICES": "0,gpu"})

    assert blank.assignment is None
    assert blank.reason == "CUDA_VISIBLE_DEVICES exposes no GPUs"
    assert non_numeric.assignment is None
    assert non_numeric.reason == "invalid CUDA_VISIBLE_DEVICES entry 'gpu'"


def test_gpu_decision_exposes_eligible_counts_and_per_device_blocking_reasons():
    now = [120.0]
    provider = SequenceGpuProvider([[
        _gpu(0, used=1024, total=24576, util=0),
        _gpu(1, used=22000, total=24576, util=80),
    ]])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        memory_used_pct=50,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
    )
    _warm_stable_window(scheduler, now, config)

    decision = scheduler.try_reserve("diagnostics", 1, config, task_env={})

    assert decision.assignment is not None
    assert decision.eligible_gpu_count == 1
    assert decision.total_gpu_count == 2
    assert decision.devices[0].eligible is True
    assert decision.devices[0].reason == ""
    assert decision.devices[1].eligible is False
    assert "memory" in decision.devices[1].reason


def test_gpu_stable_window_tracks_uuid_when_device_index_changes():
    now = [130.0]
    provider = SequenceGpuProvider([
        [_gpu(0, used=1024, uuid="GPU-stable")],
        [_gpu(1, used=1024, uuid="GPU-stable")],
    ])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        memory_used_pct=75,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
    )

    first = scheduler.try_reserve("index-change", 1, config, task_env={})
    now[0] += 1.0
    second = scheduler.try_reserve("index-change", 1, config, task_env={})

    assert first.assignment is None
    assert second.assignment is not None
    assert second.assignment.gpu_ids == [1]


def test_gpu_scheduler_can_reuse_one_snapshot_across_a_queue_pass():
    now = [140.0]
    provider = SequenceGpuProvider([[_gpu(0, used=30000, util=90)]])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(
        enabled=True,
        memory_used_pct=40,
        min_free_memory_gb=8,
        compute_used_pct=30,
        stable_seconds=1,
    )

    scheduler.snapshot(config, now=now[0])
    first = scheduler.try_reserve("blocked-a", 1, config, task_env={}, refresh_snapshot=False)
    second = scheduler.try_reserve("blocked-b", 1, config, task_env={}, refresh_snapshot=False)

    assert first.assignment is None
    assert second.assignment is None
    assert provider.calls == 1


@pytest.mark.parametrize("stable_seconds", [0, 1])
def test_gpu_scheduler_rejects_expired_shared_snapshot_before_assignment(stable_seconds):
    now = [160.0]
    provider = SequenceGpuProvider([[_gpu(0, used=1024)]])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(enabled=True, min_free_memory_gb=8, stable_seconds=stable_seconds)
    scheduler.snapshot(config, now=now[0])

    now[0] += 2.0
    expired = scheduler.try_reserve("expired", 1, config, task_env={}, refresh_snapshot=False)

    assert expired.assignment is None
    assert expired.eligible_gpu_count == 0
    assert "fresh" in expired.reason
    assert provider.calls == 1

    refreshed = scheduler.try_reserve("expired", 1, config, task_env={})
    if stable_seconds:
        assert refreshed.assignment is None
        assert "stabilizing 0.0/1s" in refreshed.reason
        now[0] += 1.0
        refreshed = scheduler.try_reserve("expired", 1, config, task_env={})
    assert refreshed.assignment is not None


def test_gpu_scheduler_observes_stability_from_sample_completion():
    now = [170.0]

    class SlowProvider(SequenceGpuProvider):
        def sample(self):
            if self.calls == 0:
                now[0] += 0.75
            return super().sample()

    provider = SlowProvider([[_gpu(0, used=1024)]])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(enabled=True, min_free_memory_gb=8, stable_seconds=0.5)
    scheduler.snapshot(config, now=now[0])

    initial = scheduler.try_reserve("slow", 1, config, task_env={}, refresh_snapshot=False)
    assert initial.assignment is None
    assert "stabilizing 0.0/0.5s" in initial.reason
    assert initial.devices[0].stable_elapsed_seconds == 0.0

    now[0] += 0.5
    observed = scheduler.try_reserve("slow", 1, config, task_env={})
    assert observed.assignment is not None
    assert provider.calls == 2
    assert observed.devices[0].stable_elapsed_seconds == 0.5


def test_shared_snapshot_age_does_not_extend_observed_stability():
    now = [175.0]
    provider = SequenceGpuProvider([[_gpu(0, used=1024)]])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: now[0])
    config = GpuSchedulerConfig(enabled=True, min_free_memory_gb=8, stable_seconds=0.5)
    scheduler.snapshot(config, now=now[0])

    now[0] += 0.75
    unobserved = scheduler.try_reserve("delayed", 1, config, task_env={}, refresh_snapshot=False)
    assert unobserved.assignment is None
    assert "stabilizing 0.0/0.5s" in unobserved.reason
    assert provider.calls == 1
    assert unobserved.devices[0].stable_elapsed_seconds == 0.0

    observed = scheduler.try_reserve("delayed", 1, config, task_env={})
    assert observed.assignment is not None
    assert observed.devices[0].stable_elapsed_seconds == 0.75


@pytest.mark.parametrize("mask", ["0", "GPU-0", "MIG-GPU-0/0/1"])
def test_gpu_wait_diagnostics_only_count_visible_candidate_devices(mask):
    provider = SequenceGpuProvider([[
        _gpu(0, used=1024, util=90),
        _gpu(1, used=1024),
        _gpu(2, used=1024),
    ]])
    scheduler = GpuResourceScheduler(provider=provider, clock=lambda: 180.0)
    config = GpuSchedulerConfig.from_wait_rule("2-8-70-0-1")

    decision = scheduler.try_reserve("masked", 1, config, task_env={"CUDA_VISIBLE_DEVICES": mask})

    assert decision.assignment is None
    assert decision.eligible_gpu_count == 0
    assert decision.total_gpu_count == 1
    assert [device.index for device in decision.devices] == [0]
    diagnostic = "\n".join(TaskManager._gpu_device_status_lines(decision, config))
    assert "GPU 0 [blocked]" in diagnostic
    assert "GPU 1" not in diagnostic
    assert "GPU 2" not in diagnostic


def test_gpu_scheduler_keeps_unmappable_mig_uuid_waiting():
    scheduler = GpuResourceScheduler(
        provider=SequenceGpuProvider([[_gpu(0, used=1024, uuid="GPU-parent")]]),
        clock=lambda: 150.0,
    )
    config = GpuSchedulerConfig(enabled=True, stable_seconds=1)

    decision = scheduler.try_reserve(
        "opaque-mig",
        1,
        config,
        task_env={"CUDA_VISIBLE_DEVICES": "MIG-instance-uuid"},
    )

    assert decision.assignment is None
    assert "cannot be mapped" in decision.reason


def test_cuda_oom_text_detection_matches_common_framework_errors():
    assert _detect_cuda_oom_text("torch.cuda.OutOfMemoryError: CUDA out of memory")
    assert _detect_cuda_oom_text("RuntimeError: CUBLAS_STATUS_ALLOC_FAILED")
    assert not _detect_cuda_oom_text("RuntimeError: invalid command line option")
