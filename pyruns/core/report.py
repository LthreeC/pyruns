"""
Report / Export service — builds CSV/JSON reports from monitor data.

Data-loading utilities (load_record_data, get_log_options) live in
``pyruns.utils.info_io``. This module only contains export business logic.
"""
import io
import csv
import json
from typing import TYPE_CHECKING, Dict, Any, List

# Imported for internal use
from pyruns.utils.info_io import load_task_metadata, run_history_status, run_slot_count
from pyruns.utils.run_result import recover_run_result
from pyruns.utils import get_now_str

if TYPE_CHECKING:
    from pyruns.core.task_manager import TaskManager

_LIFECYCLE_COLUMNS = {
    "name",
    "status",
    "run",
    "start_time",
    "finish_time",
    "duration_seconds",
    "exit_code",
    "pid",
}


def _spreadsheet_safe(value: Any) -> Any:
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + value
    return value


# ═══════════════════════════════════════════════════════════════
#  Export builders
# ═══════════════════════════════════════════════════════════════

def _build_export_rows(
    tasks: List[Dict[str, Any]],
    *,
    statuses: set[str] | None = None,
    manager: "TaskManager | None" = None,
) -> List[Dict[str, Any]]:
    """Return one export row per task run, including runs without monitor data."""

    all_rows: List[Dict[str, Any]] = []
    for task in tasks:
        all_rows.extend(run_export_rows(task.get("name", ""), load_export_metadata(task, manager), statuses=statuses))
    return all_rows


def load_export_metadata(task: Dict[str, Any], manager: "TaskManager | None" = None) -> Dict[str, Any]:
    try:
        info = load_task_metadata(task["dir"], raise_error=True)
        if manager is not None:
            return manager.observe_task_info(task["name"], task["dir"], info)
        return recover_run_result(task["dir"], info, read_only=True)[0]
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot export task '{task.get('name', '')}': could not read task metadata ({exc})") from exc


def run_export_rows(
    name: str, info: Dict[str, Any], *, statuses: set[str] | None = None,
) -> List[Dict[str, Any]]:
    all_rows: List[Dict[str, Any]] = []
    # A rerun may have started since selection; keep lifecycle and records together.
    starts = info.get("start_times") or []
    finishes = info.get("finish_times") or []
    pids = info.get("pids") or []
    durations = info.get("durations") or []
    exit_codes = info.get("exit_codes") or []
    data = info.get("records", [])
    n_runs = run_slot_count(info)

    for i in range(n_runs):
        exit_code = exit_codes[i] if i < len(exit_codes) else ""
        row: Dict[str, Any] = {
            "name": name,
            "status": run_history_status(info, i + 1) or "unknown",
            "run": i + 1,
            "start_time": starts[i] if i < len(starts) else "",
            "finish_time": finishes[i] if i < len(finishes) else "",
            "duration_seconds": durations[i] if i < len(durations) else "",
            "exit_code": exit_code,
            "pid": pids[i] if i < len(pids) else "",
        }

        # Attach monitor entries that belong to this run (by index).
        # If there are fewer monitor entries than runs, leave blank.
        if i < len(data):
            entry = data[i]
            if isinstance(entry, dict):
                for k, v in entry.items():
                    if isinstance(k, str) and k not in _LIFECYCLE_COLUMNS:
                        row[k] = v

        if statuses is None or row["status"] in statuses:
            all_rows.append(row)

    return all_rows


def build_export_csv(
    tasks: List[Dict[str, Any]],
    *,
    statuses: set[str] | None = None,
    manager: "TaskManager | None" = None,
) -> str:
    """Build CSV string — one row per task per run.

    Columns: name, status, run, start_time, finish_time, duration_seconds,
             exit_code, pid,
             plus any monitor data keys.
    """
    all_rows = _build_export_rows(tasks, statuses=statuses, manager=manager)

    if not all_rows:
        return ""

    all_keys = {key for row in all_rows for key in row}

    priority = [
        "name",
        "status",
        "run",
        "start_time",
        "finish_time",
        "duration_seconds",
        "exit_code",
        "pid",
    ]
    cols = [c for c in priority if c in all_keys]
    cols += sorted(all_keys - set(priority))

    safe_columns: Dict[str, str] = {}
    used_columns: set[str] = set()
    for column in cols:
        safe_column = str(_spreadsheet_safe(column))
        while safe_column in used_columns:
            safe_column = "'" + safe_column
        safe_columns[column] = safe_column
        used_columns.add(safe_column)

    output = io.StringIO(newline="")
    writer = csv.DictWriter(
        output,
        fieldnames=[safe_columns[column] for column in cols],
        extrasaction="ignore",
        lineterminator="\n",
    )
    writer.writeheader()
    for row in all_rows:
        writer.writerow(
            {
                safe_columns[key]: _spreadsheet_safe(value)
                for key, value in row.items()
                if key in safe_columns
            }
        )
    return output.getvalue()


def build_export_json(
    tasks: List[Dict[str, Any]],
    *,
    statuses: set[str] | None = None,
    manager: "TaskManager | None" = None,
) -> str:
    """Build JSON with the same one-row-per-run semantics as CSV export."""

    rows = _build_export_rows(tasks, statuses=statuses, manager=manager)
    try:
        return json.dumps(
            rows,
            indent=2,
            ensure_ascii=True,
            allow_nan=False,
        )
    except ValueError as exc:
        raise ValueError("Export contains values that are not valid strict JSON") from exc


def export_timestamp() -> str:
    """Return a timestamp string for export filenames."""
    return get_now_str()
