"""Storage behavior across migration, concurrency, and interrupted commits."""

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

import pyruns
from pyruns._config import ENV_KEY_CONFIG, ENV_KEY_METRIC_TASK_DIR, ENV_KEY_RUN_ATTEMPT_ID, ENV_KEY_RUN_INDEX
from pyruns.utils import info_io, track_store
from pyruns.utils.info_io import (
    append_task_track, load_task_info, load_task_metadata, save_task_info,
    update_task_info, update_task_metadata,
)
from pyruns.utils.metric_spool import MetricSpool, append_metric_event, replay_metric_journal


@pytest.fixture
def task(tmp_path, monkeypatch):
    directory = tmp_path / "tasks" / "metrics"
    directory.mkdir(parents=True)
    (directory / "config.yaml").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(track_store, "INLINE_TRACK_POINTS", 4)
    monkeypatch.setenv(ENV_KEY_CONFIG, str(directory / "config.yaml"))
    monkeypatch.setenv(ENV_KEY_RUN_INDEX, "1")
    monkeypatch.delenv(ENV_KEY_RUN_ATTEMPT_ID, raising=False)
    save_task_info(str(directory), {"name": "metrics", "run_index": 1, "status": "running"})
    return directory


@pytest.fixture
def managed(task, monkeypatch):
    update_task_metadata(str(task), lambda info: info.update(run_attempt_ids=["attempt"]))
    monkeypatch.setenv(ENV_KEY_RUN_ATTEMPT_ID, "attempt")
    return task


def test_track_and_record_keep_valid_scalars_and_report_only_damaged_values(managed, monkeypatch, capsys):
    monkeypatch.setattr(pyruns, "_metric_warning_keys", set())

    class Tensor:
        def item(self):
            pytest.fail("must not synchronize a device")

    pyruns.track(step=1, bad=float("nan"), valid=2)
    pyruns.track([{"step": 2, "bad": float("inf"), "valid": 3}, {"step": 3, "bad": 1, "valid": 4}])
    pyruns.record("done", bad=float("-inf"), metric=0.8, tensor=Tensor())
    info = load_task_info(str(managed), raise_error=True)
    assert info["tracks"] == [{"step": [1, 2, 3], "bad": [None, None, 1], "valid": [2, 3, 4]}]
    assert info["records"] == [{"metric": 0.8, "bad": None, "tensor": None}]
    assert "done" in info["notes"]
    from pyruns.utils.metric_values import MetricDiagnostics

    diagnostics = MetricDiagnostics()
    err = capsys.readouterr().err
    assert err.count("track() non-finite") == 1
    for i in range(0, len(err), 7):
        diagnostics.feed(err[i:i+7])
    diagnostics.feed("[pyruns] warning: track() could not save metrics")
    broken = {"metric_warnings": 5}
    diagnostics.save(broken, 3)
    assert broken["metric_warnings"] == {"3": ["non-finite", "storage", "unsupported"]}


def test_numpy_scalars_are_serialized_without_syncing_arrays(managed):
    np = pytest.importorskip("numpy")
    pyruns.track(step=np.int64(1), loss=np.float32(0.75))
    pyruns.track([{"step": np.uint32(2), "loss": np.float16(0.5)}])
    pyruns.record(score=np.float64(0.5), flags=[np.bool_(True), np.str_("ok")])
    info = load_task_info(str(managed), raise_error=True)
    assert info["tracks"] == [{"step": [1, 2], "loss": [0.75, 0.5]}]
    assert info["records"] == [{"score": 0.5, "flags": [True, "ok"]}]


def test_explicit_groups_and_global_rank_policy(managed, monkeypatch):
    monkeypatch.setenv("WORLD_SIZE", "4")
    monkeypatch.setenv("LOCAL_RANK", "0")
    monkeypatch.setenv("RANK", "2")
    monkeypatch.delenv("PYRUNS_METRIC_RANKS", raising=False)
    pyruns.record("ignored", score=0)
    pyruns.track(step=10, loss=0)
    monkeypatch.setenv("RANK", "0")
    for group in ("A", "B"):
        pyruns.track({group + "/step": 1, group + "/loss": 0.5})
        pyruns.record({group + "_score": 0.5})
    monkeypatch.setenv("PYRUNS_METRIC_RANKS", "all")
    for rank in (0, 2):
        monkeypatch.setenv("RANK", str(rank))
        pyruns.track([{"step": 1, "loss": rank}], title={"loss": "Loss"})
        pyruns.track(step=2, loss=rank + 1)
        pyruns.record("rank", rank, score=rank, checkpoint=managed / "model.pt")
    info = load_task_info(str(managed), raise_error=True)
    assert info["records"][0]["A_score"] == info["records"][0]["B_score"] == 0.5
    assert "ignored" not in info["notes"] and "score" not in info["records"][0]
    assert set(info["tracks"][0]) == {
        f"{p}/{k}" for p in ("A", "B", "rank0", "rank2") for k in ("step", "loss")
    }
    for rank in (0, 2):
        assert f"[rank{rank}] rank {rank}" in info["notes"]
        assert info["track_titles"]["1"][f"rank{rank}/loss"] == "Loss"
        assert info["tracks"][0][f"rank{rank}/loss"] == [rank, rank + 1]
    assert [c["metrics"] for c in info["checkpoints"]["1"]] == [{"score": 0}, {"score": 2}]
    assert not (managed / "model.pt").exists()


def test_checkpoint_keeps_snapshot_when_summary_changes_and_deduplicates_replay(task, tmp_path):
    from pyruns.utils.metric_values import checkpoint_rows

    update_task_metadata(str(task), lambda info: info.update(run_attempt_ids=["attempt"]))
    spool = MetricSpool.create(str(tmp_path), str(task), 1, "attempt")
    append_metric_event(spool.path, record={"checkpoint": "best.pt", "step": 5, "score": 0.8})
    append_metric_event(spool.path, record={"checkpoint": "best.pt", "step": 8, "score": 0.9})
    append_metric_event(spool.path, record={"step": 10, "score": 0.7})
    replay_metric_journal(spool.path)
    replay_metric_journal(spool.path)
    info = load_task_metadata(str(task))
    assert info["records"][0]["score"] == 0.7
    assert checkpoint_rows(info, 1) == [{"key": "checkpoint", "path": "best.pt", "metrics": {"step": 8, "score": 0.9}}]


def test_observation_times_survive_externalization_and_full_edits_without_becoming_metrics(managed):
    def page():
        info = load_task_metadata(str(managed), raise_error=True)
        return track_store.read_chart_page(str(managed), info, 1, include_times=True)

    pyruns.track(step=1, loss=1)
    assert pyruns._drain_tracks()
    first = page()["times"]["loss"][0]
    assert first > 0
    pyruns.track(step=2, loss=0.5, sparse=10)
    assert pyruns._drain_tracks()
    pyruns.track([{"step": 3, "loss": 0.25}])
    pyruns.record(done=True)
    info = load_task_metadata(str(managed), raise_error=True)
    assert "track_store" in info and "_track_clocks" not in info
    assert "times" not in track_store.read_chart_page(str(managed), info, 1)
    data = page()
    assert data["times"]["loss"] == [first, data["times"]["sparse"][0], None]
    assert data["times"]["step"] == data["times"]["loss"]
    assert load_task_info(str(managed))["tracks"] == [data["series"]]
    update_task_info(str(managed), lambda current: current["tracks"][0].update(sparse=[1, 2]))
    assert page()["times"]["loss"] == data["times"]["loss"]
    assert "sparse" not in page()["times"]


@pytest.mark.parametrize("external", [False, True])
def test_observation_times_are_preserved_on_full_save_and_cleared_on_curve_replacement(managed, external, monkeypatch):
    monkeypatch.setattr(track_store, "INLINE_TRACK_POINTS", 2 if external else 1000)
    directory = str(managed)
    pyruns.track(step=1, loss=1)
    pyruns.track(step=2, loss=0.5)
    assert pyruns._drain_tracks()

    def times():
        meta = load_task_metadata(directory, raise_error=True)
        assert ("track_store" in meta) is external
        assert not external or "_track_clocks" not in meta
        return track_store.read_chart_page(directory, meta, 1, include_times=True)["times"]

    original = times()
    full = load_task_info(directory, raise_error=True)
    full["notes"] = "retain timelines"
    save_task_info(directory, full)
    assert times() == original
    full["tracks"][0]["loss"] = [0.8, 0.3]
    save_task_info(directory, full)
    assert times() == {"step": original["step"]}
    assert load_task_info(directory)["tracks"][0]["loss"] == [0.8, 0.3]


def test_broken_timeline_does_not_change_raw_series():
    for invalid in ("invalid", {"loss": "bad"}, {"loss": [5]}, {"loss": [5, "bad"]}):
        info = {"tracks": [{"loss": [10, 5]}], "_track_clocks": {"1": invalid}}
        data = track_store.read_chart_page("", info, 1, include_times=True)
        assert data["series"] == {"loss": [10, 5]} and "times" not in data


def test_raw_csv_pins_boundary_between_pages_and_preserves_gaps(managed, monkeypatch):
    import csv
    from pyruns.core.report import track_csv

    pyruns.track(step=0, score=0, **{"=bad": 1})
    assert pyruns._drain_tracks()
    pyruns.track(step=1, score=None)
    assert pyruns._drain_tracks()
    pyruns.track([{"step": i, "score": i} for i in range(2, 30)])
    monkeypatch.setattr(track_store, "_READ_BATCH_POINTS", 1)
    pages = track_csv(str(managed), load_task_metadata(str(managed)), 1)
    first = next(pages)
    pyruns.track(step=30, score=30)
    assert pyruns._drain_tracks()
    rows = list(csv.DictReader((first + "".join(pages)).splitlines()))
    assert "'=bad" in {row["metric"] for row in rows}
    scores = [row for row in rows if row["metric"] == "score"]
    assert [r["value"] for r in scores] == ["0", ""] + [str(i) for i in range(2, 30)]
    assert float(scores[0]["elapsed_seconds"]) == 0 and scores[2]["elapsed_seconds"] == ""
    assert scores[-1]["sample"] == "30"


def test_track_snapshots_and_writes_even_if_training_pauses(managed, monkeypatch):
    import pyruns.utils.track_writer as writer

    saved = threading.Event()
    save = writer._save_track_batch

    def observe(run, payloads):
        save(run, payloads)
        saved.set()

    monkeypatch.setattr(writer, "_save_track_batch", observe)
    tags = [1]
    pyruns.track(loss=1, tags=tags)
    tags.append(2)
    assert saved.wait(3), "a single point must become visible without another track call"
    assert load_task_info(str(managed))["tracks"] == [{"tags": [[1]], "loss": [1]}]


def test_track_accepts_metric_dicts_and_ignores_invalid_calls_without_losing_other_points(managed, monkeypatch, capsys):
    monkeypatch.setattr(pyruns, "_metric_warning_keys", set())
    values = {"train/loss": 0.75, "step": -1}
    pyruns.track(values, step=1, title="Training")
    values["train/loss"] = 0.5
    pyruns.track({None: "skip"}, step=2)
    pyruns.track(["bad"], 0)
    pyruns.track(values, step=2)
    pyruns.track("train/loss", 0.25, step=3)
    pyruns.track(value=42)
    pyruns.record(done=True)
    assert capsys.readouterr().err.count("warning: track()") == 1
    assert values == {"train/loss": 0.5, "step": -1}
    info = load_task_info(str(managed), raise_error=True)
    assert info["tracks"] == [{"train/loss": [0.75, 0.5, 0.25], "step": [1, 2, 3], "value": [42]}]
    assert info["track_titles"] == {"1": {"train/loss": "Training"}}


def test_track_imports_sparse_rows_with_titles_in_order(managed):
    pyruns.track(step=1, loss=0.8, title="Training")
    rows = [{"step": 2, "loss": 0.5}, {"step": 3, "loss": 0.3, "acc": 0.9}]
    pyruns.track(iter(rows), title={"loss": "Ignored", "acc": "Accuracy", "absent": "Skip"})
    rows[0]["step"] = 100
    saved = load_task_info(str(managed), raise_error=True)
    assert saved["tracks"] == [{"step": [1, 2, 3], "loss": [0.8, 0.5, 0.3], "acc": [0.9]}]
    assert saved["track_titles"] == {"1": {"loss": "Training", "acc": "Accuracy"}}

    pyruns.track([{}, {"val_step": 3}, {"val_loss": 0.1}, {"other": 1}], title="Validation")
    info = load_task_info(str(managed), raise_error=True)
    assert info["track_titles"]["1"] == {"loss": "Training", "acc": "Accuracy", "val_loss": "Validation"}


@pytest.mark.parametrize("extra", [{"step": 9}, {"value": 0}, {"title": 123}])
def test_track_batch_rejects_mixed_forms_before_consuming_rows(managed, monkeypatch, capsys, extra):
    monkeypatch.setattr(pyruns, "_metric_warning_keys", set())
    rows = iter([{"loss": 0.5}])
    before = load_task_info(str(managed), raise_error=True)
    pyruns.track(rows, **extra)
    assert list(rows) == [{"loss": 0.5}]
    assert load_task_info(str(managed), raise_error=True) == before
    assert "Pass a batch on its own" in capsys.readouterr().err


def test_track_batches_high_frequency_points_and_keeps_summary_order(managed, monkeypatch):
    from pyruns.utils import track_writer

    monkeypatch.setattr(track_writer, "_FLUSH_SECONDS", 60)
    batches = []
    save = track_writer._save_track_batch

    def observe(run, payloads):
        batches.append(len(payloads))
        save(run, payloads)

    monkeypatch.setattr(track_writer, "_save_track_batch", observe)
    limit = track_writer.MAX_TRACK_BATCH_POINTS
    count = 2 * limit + 88
    for step in range(count):
        pyruns.track(step=step)
    pyruns.track([{"step": count}])
    pyruns.track(step=count + 1)
    pyruns.record("Finished", count + 2, steps=count + 2)
    info = load_task_info(str(managed), raise_error=True)
    assert batches == [limit, limit, 88, 1]
    assert info["tracks"] == [{"step": list(range(count + 2))}]
    assert info["notes"] == f"[Run #1]\nFinished {count + 2}" and info["records"] == [{"steps": count + 2}]


def test_track_concurrent_writers_respect_byte_limit_and_producer_order(managed, monkeypatch):
    from pyruns.utils import track_writer

    monkeypatch.setattr(track_writer, "MAX_TRACK_EVENT_BYTES", 200)
    batches = []
    save = track_writer._save_track_batch

    def observe(run, payloads):
        batches.append(sum(len(point.encode("utf-8")) for point in payloads))
        save(run, payloads)

    def produce(worker):
        for step in range(40):
            pyruns.track(**{f"指标{worker}": step})

    monkeypatch.setattr(track_writer, "_save_track_batch", observe)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(produce, range(4)))
    pyruns.record(done=True)
    assert max(batches) <= 200
    assert load_task_info(str(managed))["tracks"] == [{f"指标{i}": list(range(40)) for i in range(4)}]


def test_track_keeps_original_run_and_rejects_replaced_attempt(managed, monkeypatch, capsys):
    from pyruns.utils import track_writer

    monkeypatch.setattr(track_writer, "_FLUSH_SECONDS", 60)
    monkeypatch.setattr(pyruns, "_metric_warning_keys", set())
    pyruns.track(loss=1)
    update_task_metadata(str(managed), lambda info: info.update(run_attempt_ids=["attempt", "second"]))
    monkeypatch.setenv(ENV_KEY_RUN_INDEX, "2")
    monkeypatch.setenv(ENV_KEY_RUN_ATTEMPT_ID, "second")
    pyruns.track(loss=2)
    assert track_writer.flush_pending()
    pyruns.track(loss=3)
    update_task_metadata(str(managed), lambda info: info.update(run_attempt_ids=["attempt", "reused"]))
    assert track_writer.flush_pending()
    assert "task run identity changed" in capsys.readouterr().err
    assert load_task_info(str(managed))["tracks"] == [{"loss": [1]}, {"loss": [2]}]


@pytest.mark.parametrize("exception", [False, True])
@pytest.mark.parametrize("spooled", [False, True])
def test_track_process_exit_drains_without_record(managed, monkeypatch, exception, spooled):
    if spooled:
        from pyruns._config import ENV_KEY_METRIC_SPOOL

        monkeypatch.setenv(ENV_KEY_METRIC_SPOOL, json.dumps([str(managed.parent), str(managed), 1, "attempt"]))
    code = "import pyruns as pyr\nfor step in range(1050): pyr.track(step=step)\n"
    if exception:
        code += "raise RuntimeError('experiment failed')"
    process = _child(code)
    _, error = process.communicate(timeout=15)
    assert process.returncode == int(exception), error
    assert (b"experiment failed" in error) is exception
    assert b"warning:" not in error, error
    assert load_task_info(str(managed), raise_error=True)["tracks"] == [{"step": list(range(1050))}]
    assert not list(managed.parent.glob("pyruns-metrics-*.jsonl"))


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
def test_forked_worker_does_not_duplicate_parent_or_lose_own_tail(managed):
    process = _child("""
import multiprocessing as mp
import pyruns as pyr
from pyruns.utils import track_writer
track_writer._FLUSH_SECONDS = 60
pyr.track(parent=1)
worker = mp.get_context("fork").Process(target=pyr.track, kwargs={"child": 2})
worker.start()
worker.join(5)
assert worker.exitcode == 0
pyr.track(parent=3)
""")
    _, error = process.communicate(timeout=12)
    assert process.returncode == 0, error
    assert load_task_info(str(managed))["tracks"] == [{"parent": [1, 3], "child": [2]}]


def test_track_full_queue_warns_once_and_recovers_after_stalled_io(managed, monkeypatch, capsys):
    from pyruns.utils import track_writer

    entered, resume = threading.Event(), threading.Event()
    save = track_writer._save_track_batch

    def pause(run, payloads):
        entered.set()
        resume.wait(5)
        save(run, payloads)

    monkeypatch.setattr(pyruns, "_metric_warning_keys", set())
    monkeypatch.setattr(track_writer, "_save_track_batch", pause)
    monkeypatch.setattr(track_writer, "MAX_TRACK_BATCH_POINTS", 1)
    monkeypatch.setattr(track_writer, "_WAIT_SECONDS", 0.05)
    try:
        pyruns.track(step=1)
        assert entered.wait(2)
        pyruns.track(step=2)
        for skipped in range(100):
            pyruns.track(step=skipped)
        assert capsys.readouterr().err.count("track queue full") == 1
        pyruns.track([{"step": 777}])
        assert "skipping batch" in capsys.readouterr().err
        pyruns.record("still training", phase="training")
        assert load_task_info(str(managed))["records"] == [{"phase": "training"}]
    finally:
        resume.set()
    monkeypatch.setattr(track_writer, "_WAIT_SECONDS", 3)
    deadline = time.monotonic() + 3
    while not track_writer.flush_pending() and time.monotonic() < deadline:
        time.sleep(0.01)
    pyruns.track(step=3)
    pyruns.record(steps=3)
    assert load_task_info(str(managed))["tracks"] == [{"step": [1, 2, 3]}]


def test_track_spool_replays_mixed_records_and_valid_samples_once(managed, monkeypatch, capsys):
    from pyruns._config import ENV_KEY_METRIC_SPOOL
    from pyruns.utils import metric_spool

    directory = str(managed.parent.parent)
    spool = MetricSpool.create(directory, str(managed), 1, "attempt")
    monkeypatch.setenv(ENV_KEY_METRIC_SPOOL, json.dumps([directory, str(managed), 1, "attempt"]))
    monkeypatch.setattr(pyruns, "_metric_warning_keys", set())
    # Simulate a node whose shared storage stays offline throughout training.
    monkeypatch.setattr(metric_spool, "stage_metric_event", lambda *_, **kw: append_metric_event(spool.path, **kw))
    count = 2 * track_store.MAX_TRACK_BATCH_POINTS + 99
    for i in range(count):
        pyruns.track(step=i, loss=1 / (i + 1), title="Training loss")
    pyruns.track(loss=float("nan"))
    pyruns.record("Last step", count - 1, steps=count)
    assert "warning: track()" in capsys.readouterr().err
    assert not any(load_task_info(str(managed)).get("tracks", []))
    replay_metric_journal(spool.path)
    replay_metric_journal(spool.path)
    info = load_task_info(str(managed), raise_error=True)
    assert info["tracks"][0]["step"] == list(range(count))
    assert info["records"] == [{"steps": count}]
    assert info["notes"].count(f"Last step {count - 1}") == 1
    assert info["track_titles"] == {"1": {"loss": "Training loss"}}


def test_track_titles_are_metadata_and_survive_migration_per_run(task, monkeypatch):
    def page(run):
        return track_store.read_chart_page(str(task), load_task_metadata(str(task)), run)

    pyruns.track(step=1, loss=2, title="训练损失")
    assert page(1)["titles"] == {"loss": "训练损失"}
    pyruns.track(step=2, loss=1, score=.9, title={"loss": "changed", "score": "Accuracy", "unknown": "skip"})
    assert page(1)["titles"] == {"loss": "训练损失", "score": "Accuracy"}
    assert page(1)["series"] == {"step": [1, 2], "loss": [2, 1], "score": [.9]}
    with monkeypatch.context() as patch:
        patch.setattr(info_io, "update_task_metadata", lambda *a, **k: pytest.fail("rewrote unchanged titles"))
        pyruns.track("loss", .25, title="训练损失")
    monkeypatch.setenv(ENV_KEY_RUN_INDEX, "2")
    pyruns.track(val_step=1, loss=5, title="Second run")
    assert page(2)["titles"] == {"loss": "Second run"}
    assert page(1)["series"]["loss"] == [2, 1, .25]


def test_managed_titles_first_title_wins_across_batches_and_late_metrics(managed):
    count = track_store.MAX_TRACK_BATCH_POINTS + 1
    for step in range(count):
        pyruns.track(step=step, loss=step, title=f"Epoch {step}")
    pyruns.track(val_step=count, val_loss=.25, title="Validation")
    pyruns.record("done")
    info = load_task_info(str(managed), raise_error=True)
    assert info["track_titles"] == {"1": {"loss": "Epoch 0", "val_loss": "Validation"}}
    assert info["tracks"][0]["loss"] == list(range(count))
    assert "title" not in info["tracks"][0]


@pytest.mark.parametrize("indexed", [False, True])
def test_chart_cursor_migration_paging_reset_and_run_isolation(task, monkeypatch, indexed):
    def read(cursor="", run=1):
        return track_store.read_chart_page(str(task), load_task_metadata(str(task)), run, cursor)

    pyruns.track(step=1, loss=2)
    first = read()
    assert first["reset"] and first["series"] == {"step": [1], "loss": [2]}
    assert read(first["cursor"])["series"] == {}
    pyruns.track(step=2, loss=1)
    second = read(first["cursor"])
    assert second["reset"] and second["series"] == {"step": [1, 2], "loss": [2, 1]}
    if not indexed:
        with track_store._connect(str(task)) as connection:
            connection.execute("DROP INDEX points_run")
    monkeypatch.setattr(track_store, "_READ_BATCH_POINTS", 1)
    pyruns.track({"loss": n} for n in range(3, 20))
    monkeypatch.setenv(ENV_KEY_RUN_INDEX, "2")
    pyruns.track(loss=20, note="ignore", flag=True)
    first_page = read()
    assert first_page["reset"] and first_page["more"] and first_page["series"]["loss"] == [2, 1, 3, 4, 5, 6]
    with monkeypatch.context() as no_snapshot:
        no_snapshot.setattr(track_store, "_read_snapshot", lambda *_: pytest.fail("reread snapshot"))
        page = read(second["cursor"])
        assert not page["reset"] and page["more"] and page["series"] == {"loss": list(range(3, 19))}
        tail = read(page["cursor"])
        assert not tail["more"] and tail["series"] == {"loss": [19]}
        assert read(tail["cursor"])["series"] == {}
    newer = read(tail["cursor"], 2)
    assert newer["reset"] and newer["more"] is not indexed
    if not indexed:
        newer = read(newer["cursor"], 2)
    assert newer["series"] == {"loss": [20], "note": [None], "flag": [None]}
    update_task_info(str(task), lambda info: info.update(tracks=[{"loss": [100, 101, 102, 103]}, {}]))
    replaced = read(tail["cursor"])
    assert replaced["reset"] and replaced["series"]["loss"] == [100, 101, 102, 103]


def test_chart_large_pages_and_stale_empty_cursor(task, monkeypatch):
    externalize(task)
    info = load_task_metadata(str(task))
    first = track_store.read_chart_page(str(task), info, 1)
    assert not first["more"]
    monkeypatch.setattr(track_store, "_READ_BATCH_POINTS", 1)
    monkeypatch.setattr(track_store, "_CHART_PAGE_CHARS", 1)
    pyruns.track([{"loss": 4}, {"loss": 5}])
    page = track_store.read_chart_page(str(task), info, 1, first["cursor"])
    assert page["series"] == {"loss": [4]} and page["more"]
    assert track_store.read_chart_page(str(task), info, 1, page["cursor"])["series"] == {"loss": [5]}
    update_task_info(str(task), lambda current: current.update(tracks=[{"loss": [12]}]))
    with pytest.raises(track_store.MissingTrackGeneration):
        track_store.read_chart_page(str(task), info, 1, first["cursor"])


def externalize(task):
    for index in range(4):
        append_task_track(str(task), {"loss": index}, run_index=1)
    assert track_store.TRACK_STORE_KEY in load_task_metadata(str(task), raise_error=True)


def test_inline_migration_and_append_preserve_exact_history(task, monkeypatch):
    pyruns.track({"loss": value} for value in (0, 1))
    pyruns.track(loss=2)
    raw = json.loads((task / "task_info.json").read_text())
    assert raw["tracks"] == [{"loss": [0, 1, 2]}]
    assert "track_store" not in raw

    pyruns.track([{"loss": 3}, {"loss": 4}])
    raw = json.loads((task / "task_info.json").read_text())
    assert raw["tracks"] == [{}]
    before = (task / "task_info.json").read_bytes()
    pyruns.track([{"loss": 5}, {"loss": 6}])
    pyruns.track(loss=7)
    assert (task / "task_info.json").read_bytes() == before
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": list(range(8))}]
    monkeypatch.setenv(ENV_KEY_RUN_INDEX, "2")
    pyruns.track([{"key": 0, "value": 1}, {"key": 1, "loss": 9}])
    assert load_task_info(str(task), raise_error=True)["tracks"] == [
        {"loss": list(range(8))}, {"key": [0, 1], "value": [1], "loss": [9]},
    ]


@pytest.mark.parametrize("initial", [0, 2, 4], ids=["inline", "migration", "sqlite"])
def test_local_sdk_retry_after_publication_appends_batch_only_once(task, monkeypatch, initial):
    pyruns.track({"step": index} for index in range(initial))
    original = info_io.append_task_track_payloads
    calls = 0

    def lose_first_confirmation(*args, **kwargs):
        nonlocal calls
        original(*args, **kwargs)
        calls += 1
        if calls == 1:
            # A different producer can publish between the commit and its retry.
            original(str(task), ('{"step":99}',), run_index=1)
            raise OSError("publication confirmation lost")

    monkeypatch.setattr(info_io, "append_task_track_payloads", lose_first_confirmation)
    pyruns.track([{"step": 10}, {"step": 11}])
    assert calls == 2
    assert load_task_info(str(task))["tracks"] == [{"step": [*range(initial), 10, 11, 99]}]


def test_track_batch_snapshots_input_before_retrying(task, monkeypatch):
    original = info_io.append_task_track_payloads
    point = {"loss": [0]}
    consumed, attempts = [], []

    def points():
        for value in (0, 1):
            point["loss"][0] = value
            consumed.append(value)
            yield point
        point["loss"][0] = 99

    def busy_once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("busy before acquiring the write lock")
        return original(*args, **kwargs)

    monkeypatch.setattr(info_io, "append_task_track_payloads", busy_once)
    pyruns.track(points())
    assert consumed == [0, 1] and len(attempts) == 2
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [[0], [1]]}]


def test_replayed_track_points_keep_their_identity_after_an_uncertain_commit(task, monkeypatch):
    append_task_track(str(task), {"loss": 0}, run_index=1)
    update_task_metadata(str(task), lambda info: info.update(run_attempt_ids=["attempt"]))
    original = track_store.append_points

    def commit_then_disconnect(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("shared store acknowledged no response")

    def replay(values, ids, *, attempt="attempt"):
        info_io.append_task_track_payloads(
            str(task), tuple(track_store.encode_values({"loss": value}) for value in values),
            run_index=1, expected_attempt_id=attempt, operation_ids=ids,
        )

    monkeypatch.setattr(track_store, "append_points", commit_then_disconnect)
    with pytest.raises(OSError, match="acknowledged no response"):
        replay([1, 2], ("one", "two"))
    monkeypatch.setattr(track_store, "append_points", original)
    replay([1, 2, 3], ("one", "two", "three"))
    with pytest.raises(RuntimeError, match="identity changed"):
        replay([4], ("four",), attempt="old-attempt")
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3]}]


def test_local_metric_journal_replays_after_reopen_without_reordering_records(task, tmp_path):
    update_task_metadata(str(task), lambda info: info.update(run_attempt_ids=["attempt"]))
    spool = MetricSpool.create(str(tmp_path), str(task), 1, "attempt")
    append_metric_event(spool.path, record={"phase": "start", "seed": 7})
    append_metric_event(spool.path, tracks=track_store.encode_batch([{"loss": 1}, {"loss": 2}])[0])
    with open(spool.path, "rb") as source:
        midpoint = spool.publish(source, spool.start)
    append_metric_event(spool.path, record={"phase": "end"})
    append_metric_event(spool.path, tracks=track_store.encode_batch([{"loss": 3}])[0])
    reopened = MetricSpool.reopen(spool.path)
    with open(spool.path, "rb") as source:
        end = reopened.publish(source, reopened.start)
        assert end > midpoint
        assert reopened.publish(source, reopened.start) == end
    info = load_task_info(str(task), raise_error=True)
    assert info["tracks"] == [{"loss": [1, 2, 3]}]
    assert info["records"] == [{"phase": "end", "seed": 7}]


def test_recovering_one_producer_does_not_overwrite_a_newer_producers_record(task, tmp_path):
    update_task_metadata(str(task), lambda info: info.update(run_attempt_ids=["attempt"]))
    first = MetricSpool.create(str(tmp_path), str(task), 1, "attempt")
    second = MetricSpool.create(str(tmp_path), str(task), 1, "attempt")
    append_metric_event(first.path, record={"phase": "start", "seed": 7})
    append_metric_event(second.path, record={"phase": "end"})
    replay_metric_journal(second.path)
    replay_metric_journal(first.path)
    assert load_task_info(str(task), raise_error=True)["records"] == [{"phase": "end", "seed": 7}]


def test_replayed_notes_preserve_edits_and_later_fields_when_full(task, tmp_path, monkeypatch):
    monkeypatch.setattr(info_io, "MAX_TASK_NOTES_CHARS", 32)
    update_task_metadata(str(task), lambda info: info.update(run_attempt_ids=["attempt"], notes="manual"))
    spool = MetricSpool.create(str(tmp_path), str(task), 1, "attempt")
    append_metric_event(spool.path, record={"score": 1}, note="first")
    replay_metric_journal(spool.path)
    assert load_task_metadata(str(task))["notes"] == "manual\n\n[Run #1]\nfirst"
    update_task_metadata(str(task), lambda info: info.update(notes="edited"))
    append_metric_event(spool.path, record={"score": 2}, note="second")
    append_metric_event(spool.path, record={"score": 3}, note="too long to fit")
    replay_metric_journal(spool.path)
    replay_metric_journal(spool.path)
    info = load_task_metadata(str(task))
    assert info["notes"] == "edited\n\n[Run #1]\nsecond"
    assert info["records"] == [{"score": 3}]


@pytest.mark.parametrize("invalid", ["item", "key", "bytes", "count", "iterator"])
def test_track_batch_rejects_the_entire_invalid_batch(task, monkeypatch, capsys, invalid):
    externalize(task)
    monkeypatch.setattr(pyruns, "_metric_warning_keys", set())
    monkeypatch.setattr(track_store, "MAX_TRACK_EVENT_BYTES", 40)
    monkeypatch.setattr(track_store, "MAX_TRACK_BATCH_POINTS", 2)
    before = load_task_info(str(task), raise_error=True)

    def points():
        yield {"loss": "x" * 15 if invalid == "bytes" else 4}
        if invalid == "iterator":
            raise OSError("failed while reading input")
        value = "x" * 15 if invalid == "bytes" else 5
        key = 0 if invalid == "key" else "loss"
        yield None if invalid == "item" else {key: value}
        if invalid == "count":
            yield {"loss": 6}

    pyruns.track(points())
    assert load_task_info(str(task), raise_error=True) == before
    assert capsys.readouterr().err.count("track() could not save metrics") == 1


def test_track_batch_skips_empty_batches_and_untracked_iterators(task, monkeypatch):
    before = (task / "task_info.json").read_bytes()
    monkeypatch.setattr(info_io.RevisionFile, "edit", lambda *a, **kw: pytest.fail("empty batch acquired a write lock"))
    pyruns.track(iter(()))
    pyruns.track([{}, {}])
    assert (task / "task_info.json").read_bytes() == before
    monkeypatch.delenv(ENV_KEY_CONFIG)

    def unused():
        pytest.fail("untracked iterator was consumed")
        yield {}

    pyruns.track(unused())


def test_record_repeated_summary_does_not_publish_and_preserves_json_types(task, monkeypatch):
    pyruns.record(score=1, label="validation")
    with monkeypatch.context() as patch:
        patch.setattr(info_io.RevisionFile, "_publish", lambda *a: pytest.fail("unchanged summary was rewritten"))
        pyruns.record(score=1)
    pyruns.record(score=True)
    assert load_task_metadata(str(task))["records"][0]["score"] is True


def test_record_and_lifecycle_updates_do_not_read_external_history(task, monkeypatch):
    externalize(task)
    with monkeypatch.context() as patch:
        patch.setattr(track_store, "read_tracks", lambda *a, **kw: pytest.fail("metadata path loaded curves"))
        pyruns.record(accuracy=0.9)
        update_task_metadata(str(task), lambda info: info.update(status="completed", exit_codes=[0]))
    info = load_task_info(str(task), raise_error=True)
    assert info["records"] == [{"accuracy": 0.9}]
    assert info["tracks"] == [{"loss": [0, 1, 2, 3]}]
    assert info["status"] == "completed"


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("identity", ["replaced", "missing", "missing-run"])
@pytest.mark.parametrize("shell", [False, True])
def test_sdk_attempt_mismatch_rejects_writes_before_slots_or_storage(task, monkeypatch, capsys, external, identity, shell):
    if shell:
        monkeypatch.delenv(ENV_KEY_CONFIG)
        monkeypatch.setenv(ENV_KEY_METRIC_TASK_DIR, str(task))
    if external:
        externalize(task)
    update_task_metadata(str(task), lambda info: info.update(
        status="completed", run_attempt_ids=["new-attempt"] if identity != "missing" else [],
    ))
    monkeypatch.setenv(ENV_KEY_RUN_ATTEMPT_ID, "old-attempt")
    if identity == "missing-run":
        monkeypatch.delenv(ENV_KEY_RUN_INDEX)
    monkeypatch.setattr(pyruns, "_metric_warning_keys", set())
    before = (task / "task_info.json").read_bytes()
    expected = load_task_info(str(task), raise_error=True)
    with monkeypatch.context() as patch:
        patch.setattr(track_store, "append_point", lambda *a: pytest.fail("stale attempt opened SQLite"))
        patch.setattr(track_store, "append_points", lambda *a: pytest.fail("stale attempt opened SQLite"))
        pyruns.record(score=0.5)
        pyruns.track(loss=4)
        pyruns.track([{"loss": 5}, {"loss": 6}])
    with pytest.raises(RuntimeError, match="task run identity changed"):
        pyruns.artifact_dir()
    assert not (task / "artifacts").exists()
    assert (task / "task_info.json").read_bytes() == before
    assert load_task_info(str(task), raise_error=True) == expected
    warnings = capsys.readouterr().err
    assert warnings.count("task run identity changed") == 2


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_sdk_completed_run_keeps_its_metrics_identity_during_later_run(task, monkeypatch, capsys, external, legacy):
    if external:
        externalize(task)
    update_task_metadata(str(task), lambda info: info.update(
        status="running", run_index=2, _attempt_id="new-attempt",
        run_statuses=["completed", "running"], exit_codes=[0, None],
        run_attempt_ids=[] if legacy else ["old-attempt", "new-attempt"],
    ))
    if not legacy:
        monkeypatch.setenv(ENV_KEY_RUN_ATTEMPT_ID, "old-attempt")
    pyruns.record(score=0.5)
    pyruns.track(loss=4)
    pyruns.track([{"loss": 5}, {"loss": 6}])
    artifact = pyruns.artifact_dir()
    assert artifact == str(task / "artifacts" / "run1")
    actual = load_task_info(str(task), raise_error=True)
    assert actual["records"] == [{"score": 0.5}, {}]
    assert actual["tracks"] == [{"loss": ([0, 1, 2, 3] if external else []) + [4, 5, 6]}, {}]
    assert actual["status"] == "running" and actual["run_index"] == 2
    assert actual["run_statuses"] == ["completed", "running"]
    assert not capsys.readouterr().err


@pytest.mark.parametrize("external", [False, True])
def test_sdk_move_marker_blocks_all_metric_writes_before_slots_or_storage(task, monkeypatch, capsys, external):
    from pyruns.utils.runner_device import local_runner_device
    from pyruns.utils.process_utils import get_process_create_time

    if external:
        externalize(task)
    marker = {
        "kind": "rename", "host": info_io._LOCK_OWNER_HOST, "runner_device": local_runner_device(),
        "pid": os.getpid(), "pid_create_time": get_process_create_time(os.getpid()),
        "expires_at": time.time() - 1,
    }
    update_task_metadata(str(task), lambda info: info.update(status="completed", _namespace_operation=marker))
    before = (task / "task_info.json").read_bytes()
    expected = load_task_info(str(task), raise_error=True)
    monkeypatch.setenv(ENV_KEY_RUN_INDEX, "2")
    monkeypatch.setattr(pyruns, "_metric_warning_keys", set())
    with monkeypatch.context() as patch:
        patch.setattr(track_store, "append_point", lambda *a: pytest.fail("move opened SQLite"))
        patch.setattr(track_store, "append_points", lambda *a: pytest.fail("move opened SQLite"))
        pyruns.record(score=0.5)
        pyruns.track(loss=4)
        pyruns.track([{"loss": 5}, {"loss": 6}])
    assert (task / "task_info.json").read_bytes() == before
    assert load_task_info(str(task), raise_error=True) == expected
    warnings = capsys.readouterr().err
    for operation in ("record", "track"):
        assert f"{operation}() could not save metrics" in warnings
    assert warnings.count("task directory is being prepared for rename") == 2

    # SDK calls still work for an inactive task once the marker is stale.
    marker["pid"] = 0
    update_task_metadata(str(task), lambda info: info.update(_namespace_operation=marker))
    pyruns.record(score=0.5)
    pyruns.track(loss=4)
    pyruns.track([{"loss": 5}, {"loss": 6}])
    actual = load_task_info(str(task), raise_error=True)
    assert actual["tracks"][0] == expected["tracks"][0]
    assert actual["tracks"][1] == {"loss": [4, 5, 6]}
    assert actual["records"][1] == {"score": 0.5}
    assert not capsys.readouterr().err


def test_move_marker_respects_pid_domains_and_unknown_process_identity(monkeypatch):
    from pyruns.utils import process_utils
    from pyruns.utils.runner_device import local_runner_device

    operation = {
        "host": info_io._LOCK_OWNER_HOST, "lock_protocol": "guard-v2:another-pid-domain",
        "pid": 123, "pid_create_time": 100.0, "expires_at": time.time() + 60,
    }
    with monkeypatch.context() as patch:
        patch.setattr(process_utils, "is_pid_running", lambda *a: pytest.fail("probed another PID domain"))
        patch.setattr(process_utils, "get_process_create_time", lambda *a: pytest.fail("probed another PID domain"))
        assert info_io.namespace_operation_is_live(operation)
        operation.pop("lock_protocol")
        assert info_io.namespace_operation_is_live(operation)
        operation["expires_at"] = time.time() - 1
        assert not info_io.namespace_operation_is_live(operation)

    operation["runner_device"] = local_runner_device()
    monkeypatch.setattr(process_utils, "is_pid_running", lambda pid: True)
    monkeypatch.setattr(process_utils, "get_process_create_time", lambda pid: None)
    assert info_io.namespace_operation_is_live(operation)
    monkeypatch.setattr(process_utils, "get_process_create_time", lambda pid: 100.0)
    assert info_io.namespace_operation_is_live(operation)
    operation["expires_at"] = time.time() + 60
    monkeypatch.setattr(process_utils, "get_process_create_time", lambda pid: 200.0)
    assert not info_io.namespace_operation_is_live(operation)
    monkeypatch.setattr(process_utils, "get_process_create_time", lambda pid: None)
    monkeypatch.setattr(process_utils, "is_pid_running", lambda pid: False)
    assert info_io.namespace_operation_is_live(operation)
    operation["expires_at"] = time.time() - 1
    assert not info_io.namespace_operation_is_live(operation)


def test_public_update_and_save_replace_full_history_and_return_detached_values(task):
    externalize(task)
    append_task_track(str(task), {"loss": 4})
    replacement = {"score": [{"value": 0.7}]}

    def update(info):
        assert info["tracks"] == [{"loss": [0, 1, 2, 3, 4]}]
        info["tracks"][0] = replacement
        info["notes"] = "replaced"

    returned = update_task_info(str(task), update)
    replacement["score"][0]["value"] = 100
    returned["tracks"][0]["score"][0]["value"] = 200
    info = load_task_info(str(task), raise_error=True)
    assert info["tracks"] == [{"score": [{"value": 0.7}]}]
    info["tracks"] = [{"loss": [9]}, {"accuracy": [0.5]}]
    save_task_info(str(task), info)
    info["tracks"][0]["loss"].append(10)
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [9]}, {"accuracy": [0.5]}]


def test_failed_publication_keeps_old_generation_and_retry_saves_history(task, monkeypatch):
    externalize(task)
    original = load_task_info(str(task), raise_error=True)
    with monkeypatch.context() as patch:
        patch.setattr(info_io.RevisionFile, "_publish", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            update_task_info(str(task), lambda info: info["tracks"][0]["loss"].append(100))
    assert load_task_info(str(task), raise_error=True) == original
    append_task_track(str(task), {"loss": 4})
    updated = update_task_info(str(task), lambda info: info.update(notes="retry"))
    assert updated["tracks"] == [{"loss": [0, 1, 2, 3, 4]}]
    assert load_task_info(str(task), raise_error=True)["tracks"] == updated["tracks"]


def test_interruption_after_pointer_switch_exposes_complete_new_generation(task, monkeypatch):
    externalize(task)
    original_write = info_io.RevisionFile._publish

    class Interrupted(BaseException):
        pass

    def write_then_interrupt(*args):
        original_write(*args)
        raise Interrupted()

    with monkeypatch.context() as patch:
        patch.setattr(info_io.RevisionFile, "_publish", write_then_interrupt)
        with pytest.raises(Interrupted):
            update_task_info(str(task), lambda info: info["tracks"][0]["loss"].append(4))
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3, 4]}]


def test_full_reader_rechecks_pointer_after_concurrent_replacement(task, monkeypatch):
    externalize(task)
    original_load = info_io.load_task_metadata
    first_read = True

    def load_then_replace(*args, **kwargs):
        nonlocal first_read
        info = original_load(*args, **kwargs)
        if first_read:
            first_read = False
            update_task_info(str(task), lambda data: data["tracks"][0]["loss"].append(4))
        return info

    monkeypatch.setattr(info_io, "load_task_metadata", load_then_replace)
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3, 4]}]


@pytest.mark.parametrize("damage", ["missing", "corrupt", "missing-generation"])
def test_damaged_store_is_reported_without_breaking_control_metadata(task, damage):
    externalize(task)
    database = task / track_store.TRACK_STORE_FILENAME
    if damage == "missing":
        database.unlink()
    elif damage == "corrupt":
        database.write_bytes(b"not a database")
    else:
        with sqlite3.connect(database) as connection:
            connection.execute("DELETE FROM generations")
    with pytest.raises((FileNotFoundError, sqlite3.DatabaseError, ValueError)):
        load_task_info(str(task), raise_error=True)
    assert load_task_metadata(str(task), raise_error=True)["status"] == "running"
    update_task_metadata(str(task), lambda info: info.update(status="failed"))
    assert load_task_metadata(str(task))["status"] == "failed"


def test_large_curves_do_not_exhaust_lifecycle_metadata_budget(task, monkeypatch):
    monkeypatch.setattr(info_io, "MAX_TASK_INFO_BYTES", 2048)
    values = list(range(2000))
    info = load_task_info(str(task), raise_error=True)
    info["tracks"] = [{"loss": values}]
    save_task_info(str(task), info)
    append_task_track(str(task), {"loss": 2000})
    update_task_metadata(str(task), lambda info: info.update(status="completed", exit_codes=[0], finish_times=["done"]))
    assert (task / "task_info.json").stat().st_size < 2048
    assert load_task_info(str(task), raise_error=True)["tracks"][0]["loss"] == list(range(2001))


def test_concurrent_track_and_record_updates_preserve_all_values_and_run_isolation(task):
    externalize(task)

    def write(worker):
        for value in range(15):
            append_task_track(str(task), {"value": worker * 100 + value}, run_index=worker + 1)
            update_task_metadata(str(task), lambda info: info["records"][0].update({f"worker{worker}": value}))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, range(4)))
    info = load_task_info(str(task), raise_error=True)
    for worker in range(4):
        assert info["tracks"][worker]["value"] == [worker * 100 + value for value in range(15)]
        assert info["records"][0][f"worker{worker}"] == 14
    assert info["tracks"][0]["loss"] == [0, 1, 2, 3]


def test_retry_after_committed_append_does_not_duplicate_points(task, monkeypatch):
    externalize(task)
    real_connect = track_store._connect
    fail_once = True

    class CommitThenFail:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, *args):
            return self.connection.execute(*args)

        def executemany(self, *args):
            return self.connection.executemany(*args)

        def __enter__(self):
            self.connection.__enter__()
            return self

        def __exit__(self, *args):
            nonlocal fail_once
            result = self.connection.__exit__(*args)
            if args[0] is None and fail_once:
                fail_once = False
                raise sqlite3.OperationalError("commit result interrupted")
            return result

    @contextmanager
    def flaky_connect(*args, **kwargs):
        with real_connect(*args, **kwargs) as connection:
            yield CommitThenFail(connection)

    with monkeypatch.context() as patch:
        patch.setattr(track_store, "_connect", flaky_connect)
        pyruns.track([{"loss": 4}, {"loss": 5}])
    assert fail_once is False
    append_task_track(str(task), {"loss": 6})
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": list(range(7))}]


def test_failed_generation_cleanup_does_not_turn_committed_update_into_failure(task, monkeypatch):
    externalize(task)
    monkeypatch.setattr(track_store, "discard_generation", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("busy")))
    update_task_info(str(task), lambda info: info["tracks"][0]["loss"].append(4))
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3, 4]}]


def test_metadata_only_update_rejects_curve_replacement(task):
    externalize(task)
    with pytest.raises(ValueError, match="full task update"):
        update_task_metadata(str(task), lambda info: info.update(tracks=[{"loss": [100]}]))
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3]}]


def test_full_read_does_not_require_a_writable_task_lock(task, monkeypatch):
    externalize(task)
    monkeypatch.setattr(info_io.RevisionFile, "edit", lambda *a, **kw: pytest.fail("read attempted a write lock"))
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3]}]


@pytest.mark.skipif(os.name == "nt", reason="POSIX read-only permissions")
def test_full_read_from_readonly_task_directory(task):
    externalize(task)
    modes = {path: path.stat().st_mode & 0o7777 for path in [task, *task.rglob("*")]}
    try:
        for path, mode in modes.items():
            # Keep directory traversal permission while removing all write bits.
            path.chmod(mode & ~0o222)
        assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3]}]
    finally:
        for path, mode in modes.items():
            path.chmod(mode)


@pytest.mark.parametrize("invalid", [float("nan"), "oversized"])
def test_invalid_control_metadata_does_not_create_orphan_generations(task, monkeypatch, invalid):
    externalize(task)
    before = (task / "task_info.json").read_bytes()
    monkeypatch.setattr(info_io, "MAX_TASK_INFO_BYTES", 2048)
    notes = "x" * 4096 if invalid == "oversized" else invalid
    with pytest.raises(ValueError):
        update_task_info(str(task), lambda info: info.update(notes=notes))
    assert (task / "task_info.json").read_bytes() == before
    with sqlite3.connect(task / track_store.TRACK_STORE_FILENAME) as connection:
        assert connection.execute("SELECT count(*) FROM generations").fetchone()[0] == 1


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), "x" * 500])
def test_invalid_points_leave_history_unchanged(task, monkeypatch, invalid):
    externalize(task)
    monkeypatch.setattr(track_store, "MAX_TRACK_EVENT_BYTES", 100)
    with pytest.raises(ValueError):
        append_task_track(str(task), {"loss": invalid})
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3]}]


@pytest.mark.parametrize("suffix", ["", "-journal", "-wal", "-shm"])
def test_storage_rejects_linked_database_and_sidecars(task, tmp_path, suffix):
    externalize(task)
    victim = tmp_path / "outside"
    victim.write_bytes(b"protected")
    path = task / (track_store.TRACK_STORE_FILENAME + suffix)
    if path.exists():
        path.unlink()
    try:
        path.symlink_to(victim)
    except OSError:
        pytest.skip("Symlinks unavailable")
    with pytest.raises(ValueError, match="symlink|reparse"):
        append_task_track(str(task), {"loss": 4})
    with pytest.raises(ValueError, match="symlink|reparse"):
        load_task_info(str(task), raise_error=True)
    assert victim.read_bytes() == b"protected"


def test_append_survives_journal_disappearing_during_path_validation(task, monkeypatch):
    externalize(task)
    journal = task / (track_store.TRACK_STORE_FILENAME + "-journal")
    journal.touch()
    original_lstat, original_realpath = os.lstat, os.path.realpath
    removed = False

    def lstat(path, *args, **kwargs):
        nonlocal removed
        info = original_lstat(path, *args, **kwargs)
        if not removed and os.fspath(path) == str(journal):
            journal.unlink()
            removed = True
        return info

    def realpath(path, *args, **kwargs):
        if removed and os.fspath(path) == str(journal):
            raise FileNotFoundError(path)
        return original_realpath(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(os.path, "realpath", realpath)
    append_task_track(str(task), {"loss": 4})
    assert removed
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3, 4]}]


def test_storage_rejects_regular_looking_reparse_sidecar(task, simulate_reparse):
    externalize(task)
    sidecar = task / (track_store.TRACK_STORE_FILENAME + "-wal")
    sidecar.touch()
    simulate_reparse(sidecar)
    with pytest.raises(ValueError, match="reparse"):
        append_task_track(str(task), {"loss": 4})


def test_reserved_database_path_does_not_adopt_unrelated_sqlite_file(task):
    with sqlite3.connect(task / track_store.TRACK_STORE_FILENAME) as connection:
        connection.execute("CREATE TABLE unrelated(value)")
    for value in range(3):
        append_task_track(str(task), {"loss": value})
    with pytest.raises(ValueError, match="unrelated database"):
        append_task_track(str(task), {"loss": 3})
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2]}]
    with sqlite3.connect(task / track_store.TRACK_STORE_FILENAME) as connection:
        assert connection.execute("SELECT name FROM sqlite_master").fetchall() == [("unrelated",)]


def test_sqlite_write_failure_warns_once_and_preserves_existing_history(task, monkeypatch, capsys):
    externalize(task)
    monkeypatch.setattr(pyruns, "_metric_warning_keys", set())
    real_connect = track_store._connect

    def fail_writes(*args, **kwargs):
        if not kwargs.get("readonly"):
            raise sqlite3.OperationalError("database or disk is full")
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(track_store, "_connect", fail_writes)
    pyruns.track(loss=4)
    pyruns.track(loss=5)
    assert capsys.readouterr().err.count("track() could not save metrics") == 1
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3]}]
    update_task_metadata(str(task), lambda info: info.update(status="completed"))


def _child(code, *args):
    return subprocess.Popen(
        [sys.executable, "-c", code, *map(str, args)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.mark.parametrize("commit_delay", [0, 0.08])
def test_multiple_processes_preserve_every_append_and_record(task, commit_delay):
    externalize(task)
    code = """
import sys, time
from pyruns.utils import info_io, track_store
from pyruns.utils.info_io import append_task_track, append_task_track_payloads, update_task_metadata
directory, worker = sys.argv[1], int(sys.argv[2])
delay = float(sys.argv[3])
original_write = info_io.RevisionFile._publish
def slow_write(*args, **kwargs):
    if delay:
        time.sleep(delay)
    return original_write(*args, **kwargs)
info_io.RevisionFile._publish = slow_write
for start in range(0, 20, 4):
    points = [{'worker': worker, 'value': worker * 100 + value} for value in range(start, start + 4)]
    if worker % 2 == 0:
        payloads, _ = track_store.encode_batch(points)
        append_task_track_payloads(directory, payloads)
    else:
        for point in points:
            append_task_track(directory, point)
    for value in range(start, start + 4):
        update_task_metadata(directory, lambda info: info['records'][0].update({str(worker): value}))
"""
    processes = [_child(code, task, worker, commit_delay) for worker in range(4)]
    try:
        for process in processes:
            output, error = process.communicate(timeout=30)
            if process.returncode != 0:
                pytest.fail((output + error).decode("utf-8", errors="replace"))
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.communicate()
    info = load_task_info(str(task), raise_error=True)
    assert info["records"] == [{str(worker): 19 for worker in range(4)}]
    assert sorted(info["tracks"][0]["value"]) == [worker * 100 + value for worker in range(4) for value in range(20)]
    assert all(value // 100 == worker for worker, value in zip(info["tracks"][0]["worker"], info["tracks"][0]["value"]))
    values = info["tracks"][0]["value"]
    for worker in (0, 2):
        for first in range(worker * 100, worker * 100 + 20, 4):
            index = values.index(first)
            assert values[index:index + 4] == list(range(first, first + 4))


@pytest.mark.parametrize("phase", ["prepared", "switched", "uncommitted"])
def test_process_exit_at_commit_boundaries_leaves_complete_readable_history(task, phase):
    externalize(task)
    code = """
import os, sqlite3, sys
from pyruns.utils import info_io, track_store
directory, phase = sys.argv[1:]
if phase == 'uncommitted':
    connect = sqlite3.connect
    class InterruptedBatch(sqlite3.Connection):
        def executemany(self, sql, rows):
            self.execute('PRAGMA cache_size=1')
            self.execute(sql, next(iter(rows)))
            os._exit(23)
    sqlite3.connect = lambda *args, **kwargs: connect(*args, factory=InterruptedBatch, **kwargs)
    payloads, _ = track_store.encode_batch([{'loss': 'x' * 100000}, {'loss': 4}])
    info_io.append_task_track_payloads(directory, payloads, run_index=1)
module, name = (track_store, 'prepare_generation') if phase == 'prepared' else (info_io.RevisionFile, '_publish')
original = getattr(module, name)
def exit_after(*args, **kwargs):
    original(*args, **kwargs)
    os._exit(23)
setattr(module, name, exit_after)
info_io.update_task_info(directory, lambda info: info['tracks'][0]['loss'].append(4))
"""
    process = _child(code, task, phase)
    try:
        output, error = process.communicate(timeout=20)
        assert process.returncode == 23, (output, error)
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()
    expected = [0, 1, 2, 3, 4] if phase == "switched" else [0, 1, 2, 3]
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": expected}]
    append_task_track(str(task), {"loss": 5})
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": expected + [5]}]
    with sqlite3.connect(task / track_store.TRACK_STORE_FILENAME) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_manager_and_cli_keep_control_lightweight_and_details_complete(task, monkeypatch):
    from pyruns.cli import commands
    from pyruns.core.task_manager import TaskManager

    externalize(task)
    update_task_metadata(str(task), lambda info: info.update(status="completed", run_statuses=["completed"]))
    monkeypatch.setattr(TaskManager, "_scheduler_loop", lambda self: None)
    manager = TaskManager(tasks_dir=str(task.parent), lazy_scan=False)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(track_store, "read_tracks", lambda *a, **kw: pytest.fail("control loaded curves"))
            assert manager.tasks[0]["tracks"] == [{}]
            assert manager.list_tasks(summary=True)[0]["tracks"] == []
            manager.refresh_from_disk(force_all=True)
            assert manager.set_task_pinned("metrics")[0]
            assert manager.update_task_notes("metrics", "note", "")[0]
            assert commands._task_record(manager.tasks[0])["status"] == "completed"
            assert pyruns.get_run_index() == 1
        append_task_track(str(task), {"loss": 4})
        detail = manager.get_task("metrics")
        assert detail["tracks"] == [{"loss": [0, 1, 2, 3, 4]}]
        assert "track_store" not in detail
        assert commands._task_record(manager.tasks[0], detailed=True, selected_run=1)["selected_run"]["track"] == detail["tracks"][0]
        assert manager.rename_task("metrics", "renamed") == (True, "renamed")
        renamed = task.with_name("renamed")
        assert load_task_info(str(renamed), raise_error=True)["tracks"] == detail["tracks"]
        assert manager.delete_tasks(["renamed"]) == ["renamed"]
        from pyruns._config import TRASH_DIR

        trashed, = (path for path in (task.parent / TRASH_DIR).iterdir() if path.is_dir())
        assert load_task_info(str(trashed), raise_error=True)["tracks"] == detail["tracks"]
        trashed.rename(renamed)
        manager.scan_disk()
        assert manager.get_task("renamed")["tracks"] == detail["tracks"]
    finally:
        manager.shutdown()


def test_queued_placeholder_trimming_keeps_external_curve_only_run(task):
    from pyruns.core.task_manager import TaskManager

    externalize(task)
    append_task_track(str(task), {"loss": 10}, run_index=2)
    info = update_task_metadata(str(task), lambda data: data.update(status="queued", run_index=3))
    trimmed = TaskManager._strip_queued_placeholder_run(info)
    assert trimmed["run_index"] == 2
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3]}, {"loss": [10]}, {}]


def test_failed_append_to_new_slot_can_resume_without_losing_existing_runs(task, monkeypatch):
    externalize(task)
    with monkeypatch.context() as patch:
        patch.setattr(track_store, "append_points", lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("full")))
        with pytest.raises(sqlite3.OperationalError):
            append_task_track(str(task), {"loss": 10}, run_index=2)
    # Reserving a slot precedes the append, so a failed first write can leave
    # an empty run. Resuming that run must neither hide nor duplicate points.
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3]}, {}]
    append_task_track(str(task), {"loss": 11}, run_index=2)
    update_task_metadata(str(task), lambda info: info.update(status="completed", exit_codes=[0, 0]))
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3]}, {"loss": [11]}]


def test_detail_read_recovers_from_writer_lock_without_including_later_append(task, monkeypatch):
    externalize(task)
    append_task_track(str(task), {"loss": 4})
    descriptor = load_task_metadata(str(task), raise_error=True)["track_store"]
    start_writer, locked, busy, released = (threading.Event() for _ in range(4))
    busy_errors = []
    original_connect, original_loads = sqlite3.connect, json.loads

    class ObservedReader(sqlite3.Connection):
        def execute(self, *args, **kwargs):
            try:
                return super().execute(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                if str(exc) == "database is locked":
                    busy_errors.append(exc)
                    busy.set()
                    assert released.wait(10), "writer did not release its lock"
                raise

    def connect(*args, **kwargs):
        if "mode=ro" not in str(args[0]):
            return original_connect(*args, **kwargs)
        connection = original_connect(*args, **kwargs, factory=ObservedReader)
        connection.execute("PRAGMA busy_timeout=0")
        return connection

    def decode(text, *args, **kwargs):
        if text == '[{"loss":[0,1,2,3]}]' and not start_writer.is_set():
            start_writer.set()
            assert locked.wait(10), "writer did not acquire its lock"
        return original_loads(text, *args, **kwargs)

    def write():
        try:
            assert start_writer.wait(10)
            with original_connect(task / track_store.TRACK_STORE_FILENAME) as connection:
                connection.execute("BEGIN EXCLUSIVE")
                connection.execute(
                    "INSERT INTO points(generation,operation,run_index,payload) VALUES (?,?,?,?)",
                    (descriptor["generation"], "contending-writer", 1, '{"loss":5}'),
                )
                locked.set()
                assert busy.wait(10), "reader never encountered the writer lock"
        finally:
            released.set()

    monkeypatch.setattr(track_store.sqlite3, "connect", connect)
    monkeypatch.setattr(track_store.json, "loads", decode)
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(write)
        try:
            captured = load_task_info(str(task), raise_error=True)
        finally:
            start_writer.set()
            busy.set()
            writer.result(timeout=10)
    assert busy_errors
    assert captured["tracks"] == [{"loss": [0, 1, 2, 3, 4]}]
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": [0, 1, 2, 3, 4, 5]}]


@pytest.mark.parametrize("pause_at", ["snapshot", "point", "bounded batch"])
def test_detail_decode_allows_writers_and_excludes_later_appends(task, monkeypatch, pause_at):
    externalize(task)
    append_task_track(str(task), {"loss": 4})
    expected = [0, 1, 2, 3, 4]
    if pause_at == "bounded batch":
        monkeypatch.setattr(track_store, "_READ_BATCH_CHARS", 1)
        for value in (6, 7):
            append_task_track(str(task), {"loss": value})
            expected.append(value)
    original_loads = json.loads
    target = '[{"loss":[0,1,2,3]}]' if pause_at == "snapshot" else '{"loss":4}'
    decoding = threading.Event()
    resume = threading.Event()

    def decode(text, *args, **kwargs):
        if text == target and not decoding.is_set():
            decoding.set()
            assert resume.wait(10), "reader was not released"
        return original_loads(text, *args, **kwargs)

    monkeypatch.setattr(track_store.json, "loads", decode)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reader = pool.submit(load_task_info, str(task), True)
        try:
            assert decoding.wait(5), "reader did not reach JSON decoding"
            writer = pool.submit(append_task_track, str(task), {"loss": 5})
            writer.result(timeout=3)
        finally:
            resume.set()
        assert reader.result(timeout=5)["tracks"] == [{"loss": expected}]
    assert load_task_info(str(task), raise_error=True)["tracks"] == [{"loss": expected + [5]}]


def test_replacement_between_read_batches_reloads_complete_new_generation(task, monkeypatch):
    externalize(task)
    for value in range(4, 8):
        append_task_track(str(task), {"loss": value})
    monkeypatch.setattr(track_store, "_READ_BATCH_POINTS", 1)
    original_loads = json.loads
    decoding = threading.Event()
    resume = threading.Event()

    def decode(text, *args, **kwargs):
        if text == '{"loss":4}' and not decoding.is_set():
            decoding.set()
            assert resume.wait(10), "reader was not released"
        return original_loads(text, *args, **kwargs)

    def replace():
        update_task_info(str(task), lambda info: info.update(tracks=[{"loss": [100, 101]}]))
        # Pruning allows SQLite to reuse event sequence numbers. A stale reader
        # must follow the generation identity rather than mix these new rows in.
        append_task_track(str(task), {"loss": 102})

    monkeypatch.setattr(track_store.json, "loads", decode)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reader = pool.submit(load_task_info, str(task), True)
        try:
            assert decoding.wait(5)
            pool.submit(replace).result(timeout=3)
        finally:
            resume.set()
        assert reader.result(timeout=5)["tracks"] == [{"loss": [100, 101, 102]}]
    with sqlite3.connect(task / track_store.TRACK_STORE_FILENAME) as connection:
        assert connection.execute("SELECT count(*) FROM generations").fetchone()[0] == 1


@pytest.mark.parametrize("replacements", [4, 5], ids=["last-attempt", "exhausted"])
@pytest.mark.parametrize("raise_error", [False, True], ids=["best-effort", "strict"])
def test_detail_read_bounds_retries_when_generations_keep_changing(task, monkeypatch, replacements, raise_error):
    externalize(task)
    original_read = track_store.read_tracks
    calls = 0

    def replace_before_read(task_dir, descriptor, **kwargs):
        nonlocal calls
        calls += 1
        if calls <= replacements:
            info = load_task_metadata(task_dir, raise_error=True)
            info["tracks"] = [{"loss": [calls]}]
            # Replace from scratch, without carrying a pointer to the old history.
            info.pop("track_store")
            save_task_info(task_dir, info)
        return original_read(task_dir, descriptor, **kwargs)

    monkeypatch.setattr(track_store, "read_tracks", replace_before_read)
    if replacements == 5 and raise_error:
        with pytest.raises(track_store.MissingTrackGeneration):
            load_task_info(str(task), raise_error=True)
    else:
        result = load_task_info(str(task), raise_error=raise_error)
        if replacements == 5:
            assert result == {}
        else:
            assert result["tracks"] == [{"loss": [4]}]
    assert calls == 5
