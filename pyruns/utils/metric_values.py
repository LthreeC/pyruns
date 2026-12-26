"""Adapt scalar values at the SDK boundary without importing training libraries."""

from __future__ import annotations

import json
import math
import os
import re
import sys
from typing import Any


_ISSUE = re.compile(
    r"\[pyruns\] warning: (?:track|record(?:\(text\))?)\(\) (non-finite|unsupported|could not save)"
)


class MetricDiagnostics:
    """Observe SDK notices in the existing log stream. No extra log reads or writes."""

    def __init__(self) -> None:
        self.tail = ""
        self.kinds: set[str] = set()

    def feed(self, text: str) -> None:
        # A terminal read can end in the middle of a warning. Only copy the
        # short boundary, never concatenate a whole training log chunk.
        if self.tail:
            self._scan(self.tail + text[:80])
        if "[pyruns]" in text:
            self._scan(text)
        end = (self.tail + text) if len(text) < 80 else text
        self.tail = end[-80:] if "[" in end[-80:] else ""

    def _scan(self, text: str) -> None:
        for match in _ISSUE.finditer(text):
            self.kinds.add("storage" if match[1] == "could not save" else match[1])

    def save(self, info: dict, run: int) -> None:
        if self.kinds:
            save_warnings(info, run, sorted(self.kinds.copy()))


def warning_kinds(kinds: Any) -> list[str]:
    if not isinstance(kinds, list):
        return []
    return [kind for kind in ("non-finite", "storage", "unsupported") if kind in kinds]


def save_warnings(info: dict, run: int, kinds: list[str]) -> None:
    if valid := warning_kinds(kinds):
        if not isinstance(info.get("metric_warnings"), dict):
            info["metric_warnings"] = {}
        info["metric_warnings"][str(run)] = valid


def rank_prefix() -> str | None:
    """Use global ranks only. LOCAL_RANK=0 can identify several different nodes."""
    raw = os.environ.get("RANK")
    if raw is None:
        return ""
    try:
        rank = int(raw)
        world = int(os.environ.get("WORLD_SIZE", "1"))
    except ValueError:
        return ""
    if world <= 1 or not 0 <= rank < world:
        return ""
    if os.environ.get("PYRUNS_METRIC_RANKS") == "all":
        return f"rank{rank}/"
    return None if rank else ""


def _scalar(value: Any, operation: str, key: str) -> Any:
    if type(value) in (int, str, bool) or value is None:
        return value
    if type(value) is not float:
        # Never call .item() on arbitrary objects. A CUDA tensor could stall a
        # training step, and a NumPy array is not a scalar.
        np = sys.modules.get("numpy")
        if np is not None and isinstance(value, getattr(np, "generic", ())):
            if isinstance(value, np.floating):
                value = float(value)
            elif isinstance(value, np.integer):
                value = int(value)
            elif isinstance(value, np.bool_):
                value = bool(value)
            elif isinstance(value, np.str_):
                value = str(value)
        if isinstance(value, dict):
            return {k: _scalar(v, operation, key) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_scalar(v, operation, key) for v in value]
        if isinstance(value, os.PathLike):
            return os.fsdecode(value)
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        kind = "non-finite"
    elif isinstance(value, (int, str)):
        return value
    else:
        kind = "unsupported"

    from pyruns import _warn_metric_value

    _warn_metric_value(operation, key, kind)
    return None


def metric_fields(data: dict[str, Any], operation: str, prefix: str = "") -> dict[str, Any]:
    # Ordinary training steps contain only finite Python numbers. Share the
    # row until encoding, and never mutate a dictionary supplied by the user.
    fields = {} if prefix else data
    for key, value in data.items():
        if not isinstance(key, str) or "\0" in key:
            raise ValueError("Metric names must be strings without null characters")
        if not prefix and (type(value) is int or (type(value) is float and math.isfinite(value))):
            continue
        if fields is data:
            fields = data.copy()
        fields[prefix + key] = _scalar(value, operation, key)
    return fields


def comparison_metric_rows(left: Any, right: Any) -> list[dict[str, Any]]:
    """Format metrics before JSON transport can round large integers in browsers."""
    def fields(value: Any) -> dict[str, Any]:
        if value is None:
            return {}
        return value if isinstance(value, dict) else {"Record": value}

    missing = object()

    def display(value: Any) -> str:
        if value is missing:
            return "Not recorded"
        return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)

    before, after = fields(left), fields(right)
    rows = []
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key, missing), after.get(key, missing)
        left_text, right_text = display(a), display(b)
        delta = None
        if type(a) is int and type(b) is int:
            delta = str(b - a)
        elif type(a) in (int, float) and type(b) in (int, float):
            # Mixing a float with an unsafe integer loses precision or overflows.
            if not any(type(value) is int and abs(value) > 2**53 - 1 for value in (a, b)):
                difference = b - a
                if math.isfinite(difference):
                    delta = format(difference, ".8g")
        rows.append({
            "key": key, "left": left_text, "right": right_text,
            "changed": left_text != right_text, "delta": delta,
        })
    return rows


def _checkpoint_order(item: Any) -> list:
    order = item.get("_order") if isinstance(item, dict) else None
    if (isinstance(order, list) and len(order) == 3 and type(order[0]) is int
            and isinstance(order[1], str) and type(order[2]) is int):
        return order
    return []


def link_checkpoint(info: dict, run: int, fields: dict, order: list | None = None) -> None:
    """Remember the scalar values reported alongside a path, without touching the model."""
    for key, path in fields.items():
        if key.split("/")[-1] != "checkpoint" or not isinstance(path, str) or not path.strip():
            continue
        if len(key) > 512 or len(path) > 4096:
            continue
        prefix = key[:-len("checkpoint")]
        metrics = {}
        for name, value in fields.items():
            if name.startswith(prefix) and len(name) <= 512 and type(value) in (int, float):
                metrics[name[len(prefix):]] = value
                if len(metrics) == 64:
                    break
        if not isinstance(info.get("checkpoints"), dict):
            info["checkpoints"] = {}
        links = info["checkpoints"].get(str(run))
        if not isinstance(links, list):
            links = info["checkpoints"][str(run)] = []
        entry = {"key": key, "path": path, "metrics": metrics}
        if order is not None:
            entry["_order"] = order
        for index, item in enumerate(links):
            if isinstance(item, dict) and item.get("key") == key and item.get("path") == path:
                if order is None or order > _checkpoint_order(item):
                    links.pop(index)
                    links.append(entry)
                break
        else:
            links.append(entry)
        # Repeated saves to the same filename describe the newest model.
        # Do not let a per-step checkpoint loop grow task_info.json forever.
        if len(links) > 64:
            if order is not None:
                links.sort(key=_checkpoint_order)
            del links[:-64]


def checkpoint_rows(info: dict, run: int | str) -> list[dict]:
    links = info.get("checkpoints")
    values = links.get(str(run)) if isinstance(links, dict) else None
    if not isinstance(values, list):
        return []
    rows = []
    for item in values[-64:]:
        if not isinstance(item, dict) or not isinstance(item.get("metrics"), dict):
            continue
        key, path = item.get("key"), item.get("path")
        if not isinstance(key, str) or not isinstance(path, str) or not path.strip():
            continue
        # Omit private journal ordering and malformed values from every public view.
        metrics = {k: v for k, v in item["metrics"].items()
                   if type(v) is int or (type(v) is float and math.isfinite(v))}
        rows.append({"key": key, "path": path, "metrics": metrics})
    return rows
