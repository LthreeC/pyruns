import csv
from unittest.mock import patch

import pytest

from pyruns.cli.app import main


def test_explicit_recording_writes_complete_samples_and_preserves_existing_file(tmp_path):
    output = tmp_path / "host.csv"
    call = ["metrics", "--record", str(output), "--interval", "1", "--count", "2"]
    snapshot = {"cpu_percent": 30, "mem_percent": 25}
    cards = [{"util": 0, "mem_used": 5, "mem_total": 10}, {"util": 100, "mem_used": 0, "mem_total": 40}]
    with patch("pyruns.cli.metrics_record.SystemMonitor.sample", side_effect=[
            {**snapshot, "gpus": [{"util": -1, "mem_total": 4, "mem_used": 5}]}, {**snapshot, "gpus": cards}]) as read, \
            patch("pyruns.cli.metrics_record._io_totals", side_effect=[[5, 0, 0, 0], [5, 8, 10, None], [2, 8, 12, 0]]), \
            patch("pyruns.cli.metrics_record.time") as clock:
        clock.monotonic.side_effect = [1.0, 1.25, 1.26, 1.27, 2.25, 2.26]
        assert main(call) == 0
        assert read.call_count == 2
        read.assert_called_with(include_processes=False, detail=False, allow_stale_gpu=False)
        before = output.read_bytes()
        assert main(call) == 1
        assert output.read_bytes() == before and read.call_count == 2
    with output.open(newline="", encoding="utf-8") as stream:
        first, second = list(csv.DictReader(stream))
    assert first["gpu_percent"] == "" and first["network_send_Bps"] == ""
    assert first["vram_percent"] == "" and float(second["vram_percent"]) == 10 and float(second["gpu_percent"]) == 50
    assert float(first["disk_read_Bps"]) == 0
    assert second["disk_read_Bps"] == "" and float(second["disk_write_Bps"]) == 0
    assert second["utc"].endswith("+00:00")


@pytest.mark.parametrize("options", [["--count", "1"], ["--interval", "2"], ["--record", "", "--json"]])
def test_invalid_recording_options_cannot_start_collection(options):
    assert main(["metrics", *options]) == 2
