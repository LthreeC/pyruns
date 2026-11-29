import os
import re
import tempfile
import time
from collections.abc import Hashable, Iterable, Iterator, Mapping
from datetime import date, datetime, time as datetime_time
from functools import lru_cache
from importlib import import_module
from typing import Any, Dict, List, Optional, Tuple, cast

import yaml
from omegaconf import DictConfig, ListConfig, OmegaConf
from omegaconf._utils import get_omega_conf_dumper

from pyruns._config import CONFIG_DEFAULT_FILENAME, CONFIG_FILENAME, MAX_CONFIG_FILE_BYTES
from pyruns.utils.info_io import _replace_with_retry, load_task_metadata
from pyruns.utils.file_io import map_disk_reads, read_bounded_bytes, regular_file_opener
from pyruns.utils.sort_utils import normalize_task_search_text, sort_tasks_for_manager


# OmegaConf moved the loader factory from _utils to _yaml in 2.4.
try:
    _omega_yaml = import_module("omegaconf._yaml")
except ModuleNotFoundError as exc:
    if exc.name != "omegaconf._yaml":
        raise
    _omega_yaml = import_module("omegaconf._utils")
get_yaml_loader = cast(Any, _omega_yaml).get_yaml_loader


# OmegaConf's loader inherits YAML 1.1 integer resolution, which would turn
# Pyruns' ``start:stop:step`` batch syntax into a sexagesimal integer.  Build a
# private loader from OmegaConf's own loader and change only its integer
# resolver.  No process-global PyYAML state is modified.
_PYRUNS_INT_PATTERN = re.compile(
    r'''^(?:[-+]?(?:0|[1-9][0-9_]*)
         |[-+]?0b[0-1_]+
         |[-+]?0o[0-7_]+
         |[-+]?0x[0-9a-fA-F_]+)$''',
    re.X,
)


@lru_cache(maxsize=2)
def _get_pyruns_yaml_loader(*, pure_python: bool = False) -> Any:
    """Reuse the configured class; yaml.load creates a fresh parser per call."""
    loader = get_yaml_loader()
    c_loader = getattr(yaml, "CSafeLoader", None)
    if pure_python or c_loader is None:
        if not issubclass(loader, yaml.SafeLoader):
            # OmegaConf 2.4 selects libyaml itself. Put the Python parser first
            # while retaining its mapping/alias checks and scalar constructors.
            class PyrunsPythonYamlLoader(yaml.SafeLoader, loader):
                yaml_implicit_resolvers = loader.yaml_implicit_resolvers.copy()
                yaml_constructors = loader.yaml_constructors.copy()
                yaml_multi_constructors = loader.yaml_multi_constructors.copy()

            loader = PyrunsPythonYamlLoader
    elif not issubclass(loader, c_loader):
        # OmegaConf 2.3 still needs a C parser; do not repeat that base on 2.4.
        class PyrunsYamlLoader(c_loader, loader):
            pass

        loader = PyrunsYamlLoader
    loader.yaml_implicit_resolvers = {
        key: [
            (tag, regexp)
            for tag, regexp in resolvers
            if tag != "tag:yaml.org,2002:int"
        ]
        for key, resolvers in loader.yaml_implicit_resolvers.items()
    }
    loader.add_implicit_resolver(
        "tag:yaml.org,2002:int",
        _PYRUNS_INT_PATTERN,
        list("-+0123456789"),
    )
    return loader


def _parse_config_text(text: str) -> Any:
    loader = _get_pyruns_yaml_loader()
    try:
        parsed = yaml.load(text, Loader=loader)
    except (yaml.YAMLError, UnicodeError):
        python_loader = _get_pyruns_yaml_loader(pure_python=True)
        if loader is python_loader:
            raise
        # libyaml omits source snippets from errors and rejects some Unicode
        # accepted by the Python parser. Preserve existing input diagnostics.
        parsed = yaml.load(text, Loader=python_loader)
    return {} if parsed is None else parsed


def _create_config(parsed: Any) -> DictConfig | ListConfig:
    config = OmegaConf.create(parsed)
    if not isinstance(config, (DictConfig, ListConfig)):
        raise ValueError("Configuration root must be a mapping or list")
    return config


def load_config_text(text: str) -> DictConfig | ListConfig:
    """Parse YAML text into an OmegaConf container using Pyruns semantics."""
    return _create_config(_parse_config_text(text))


@lru_cache(maxsize=2)
def _get_pyruns_yaml_dumper(*, pure_python: bool = False) -> Any:
    """Use libyaml's emitter with OmegaConf's scalar representers when available."""
    omega_dumper = get_omega_conf_dumper()
    c_dumper = None if pure_python else getattr(yaml, "CDumper", None)
    base: Any = c_dumper if c_dumper is not None else yaml.Dumper

    # Copy representers onto the requested emitter. Combining C and Python
    # emitter bases would select incompatible serializer methods on 2.4.
    class PyrunsYamlDumper(base):
        yaml_representers = omega_dumper.yaml_representers.copy()
        yaml_multi_representers = omega_dumper.yaml_multi_representers.copy()

    return PyrunsYamlDumper


def dump_config_text(config: Any) -> str:
    """Serialize unresolved config values without changing scalar or key types."""
    container = to_container(config, resolve=False)
    options = {"default_flow_style": False, "allow_unicode": True, "sort_keys": False}
    try:
        return yaml.dump(container, Dumper=_get_pyruns_yaml_dumper(), **options)
    except (yaml.YAMLError, UnicodeError):
        # The Python emitter supports Unicode scalars rejected by libyaml.
        return yaml.dump(container, Dumper=_get_pyruns_yaml_dumper(pure_python=True), **options)


class _ConfigViewNeedsOmegaConf(Exception):
    pass


def _copy_config_view(value: Any, depth: int = 0) -> Any:
    if value is None or type(value) in (bool, int, float):
        return value
    if type(value) is str and "${" not in value and value != "???":
        return value
    # Keep deep/recursive YAML and special values on OmegaConf's standard path.
    if depth < 16:
        if type(value) is dict and all(type(key) is str for key in value):
            return {key: _copy_config_view(item, depth + 1) for key, item in value.items()}
        if type(value) is list:
            return [_copy_config_view(item, depth + 1) for item in value]
    raise _ConfigViewNeedsOmegaConf


def load_config_view_text(text: str) -> DictConfig | ListConfig | dict[str, Any]:
    """Load a task view without wrapping ordinary values in OmegaConf nodes."""
    parsed = _parse_config_text(text)
    if type(parsed) is dict:
        try:
            # Copy each alias branch independently, as OmegaConf does.
            return _copy_config_view(parsed)
        except _ConfigViewNeedsOmegaConf:
            pass
    return _create_config(parsed)


def to_container(value: Any, *, resolve: bool = False) -> Any:
    """Convert an OmegaConf value to safe JSON/YAML-compatible containers."""

    if OmegaConf.is_config(value):
        return OmegaConf.to_container(value, resolve=resolve, enum_to_str=True)
    return value


def parse_yaml_value(text: str) -> Any:
    """Parse exactly one YAML value using the existing Pyruns scalar syntax."""

    parsed = load_config_text(f"value: {str(text)}\n")
    if not isinstance(parsed, DictConfig) or list(parsed.keys()) != ["value"]:
        raise ValueError("expected a single YAML value")
    return to_container(parsed, resolve=False)["value"]


def _normalize_yaml_objects(value: Any) -> Any:
    """Convert Python date/time objects to stable ISO scalar strings."""

    if isinstance(value, (datetime, date, datetime_time)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {key: _normalize_yaml_objects(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, ListConfig)):
        return [_normalize_yaml_objects(item) for item in value]
    return value

def safe_filename(name: str) -> str:
    """Sanitize a string to be safe for filenames."""
    safe = "".join([c for c in name if c.isalnum() or c in (" ", "-", "_")]).strip()
    return safe.replace(" ", "_") if safe else "config"


def list_yaml_files(config_dir: str) -> List[str]:
    """List .yaml/.yml files in a directory."""
    if not os.path.isdir(config_dir):
        return []
    files = [f for f in os.listdir(config_dir) if f.endswith((".yaml", ".yml"))]
    files.sort()
    return files


def load_yaml(path: str) -> DictConfig:
    """Load a mapping YAML file into an OmegaConf ``DictConfig``."""
    try:
        data = load_config_text(_read_yaml_text_limited(path))
        if isinstance(data, DictConfig):
            return data
        return OmegaConf.create({})
    except Exception:
        return OmegaConf.create({})


def _read_yaml_text_limited(path: str) -> str:
    return _read_yaml_bytes_limited(path).decode("utf-8-sig")


def _read_yaml_bytes_limited(path: str) -> bytes:
    with open(path, "rb", opener=regular_file_opener) as handle:
        raw = read_bounded_bytes(handle, MAX_CONFIG_FILE_BYTES + 1)
    if len(raw) > MAX_CONFIG_FILE_BYTES:
        raise ValueError(
            f"YAML file is too large (max {MAX_CONFIG_FILE_BYTES} bytes): {path}"
        )
    return raw


def load_yaml_strict(path: str) -> DictConfig:
    """Load a mapping YAML file or raise a descriptive error."""
    return read_yaml_mapping(path)[1]


def read_yaml_mapping(path: str) -> tuple[bytes, DictConfig]:
    """Return the exact bytes and parsed mapping from a single file snapshot."""
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    try:
        raw = _read_yaml_bytes_limited(path)
        data = load_config_text(raw.decode("utf-8-sig"))
    except (yaml.YAMLError, ValueError) as exc:
        raise ValueError(f"Invalid YAML in '{path}': {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ValueError(f"YAML file is not valid UTF-8: {path}") from exc
    if not isinstance(data, DictConfig):
        raise ValueError(f"YAML root must be a mapping: {path}")
    return raw, data


def save_yaml(path: str, data: Any) -> None:
    """Atomically save an OmegaConf-compatible value as YAML."""
    container = _normalize_yaml_objects(to_container(data, resolve=False))
    if not container:
        text = "# empty config\n"
    else:
        text = OmegaConf.to_yaml(
            OmegaConf.create(container, flags={"allow_objects": True}),
            resolve=False,
        )
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_CONFIG_FILE_BYTES:
        raise ValueError(
            f"YAML file is too large (max {MAX_CONFIG_FILE_BYTES} bytes): {path}"
        )

    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.",
        suffix=".tmp",
        dir=parent,
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(temp_path, path)
        temp_path = ""
    finally:
        # Failed writes reach finally before the path is cleared.
        if temp_path and os.path.lexists(temp_path):  # ty: ignore[redundant-condition]
            try:
                os.remove(temp_path)
            except OSError:
                pass


def parse_value(val_str: Any) -> Any:
    """Parse UI / CLI input into Python values.

    Supports both string and non-string input. Non-string values (e.g. bool
    from a switch widget) are returned as-is.
    """
    if not isinstance(val_str, str):
        return val_str
    try:
        return parse_yaml_value(val_str)
    except Exception:
        return val_str


ConfigPath = tuple[Any, ...]


def iter_config_fields(
    config: Mapping[Any, Any] | DictConfig,
    parent: ConfigPath = (),
    *,
    include_empty: bool = False,
) -> Iterator[tuple[ConfigPath, Any]]:
    """Yield raw key paths and unresolved values; lists remain single fields."""
    items = config.items_ex(resolve=False) if isinstance(config, DictConfig) else config.items()
    for key, value in items:
        path = (*parent, key)
        if isinstance(value, Mapping):
            if value:
                yield from iter_config_fields(value, path, include_empty=include_empty)
            elif include_empty:
                yield path, value
        else:
            yield path, value


def flatten_dict(
    d: Mapping[Any, Any] | DictConfig,
    parent_key: Hashable = '',
    sep: str = '.',
) -> Dict[Hashable, Any]:
    """Flatten using dotted keys; keys without a nonempty parent keep their type."""
    items = []
    source_items = d.items_ex(resolve=False) if isinstance(d, DictConfig) else d.items()
    for k, v in source_items:
        new_key = f"{parent_key}{sep}{k}" if parent_key else k
        if isinstance(v, Mapping) or isinstance(v, DictConfig):
            items.extend(flatten_dict(v, new_key, sep=sep).items())
        else:
            items.append((new_key, v))
    return dict(items)


def unflatten_dict(d: Dict[str, Any], sep: str = '.') -> Dict[str, Any]:
    """Reverse of ``flatten_dict``: ``{'a.b': 1}`` → ``{a: {b: 1}}``."""
    result = {}
    for k, v in d.items():
        parts = k.split(sep)
        target = result
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = v
    return result


def get_nested(data: Mapping[str, Any], full_key: str):
    """Retrieve parent_dict, key, value for a dotted key path."""
    parts = full_key.split('.')
    d = data
    for p in parts[:-1]:
        if p not in d or not isinstance(d[p], Mapping):
            return None, None, None
        d = d[p]
    k = parts[-1]
    if k in d:
        return d, k, d[k]
    return None, None, None


def template_task_entry(task_dir: str, payload_path: str, info: Dict[str, Any]) -> Dict[str, Any]:
    """Extract the sort keys and picker path for a single loadable task."""
    from pyruns._config import TASK_INFO_FILENAME

    created_at = info.get("created_at")
    if not created_at:
        for path in (os.path.join(task_dir, TASK_INFO_FILENAME), payload_path):
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            created_at = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(mtime)) if mtime else ""
            break
    return {
        "name": os.path.basename(task_dir),
        "status": info.get("status", "pending"),
        "created_at": created_at or "",
        "start_times": info.get("start_times", []),
        "finish_times": info.get("finish_times", []),
        "pinned": info.get("pinned", False),
        "task_order": info.get("task_order"),
        "_template_path": os.path.relpath(payload_path, os.path.dirname(os.path.dirname(task_dir))).replace("\\", "/"),
    }


def list_template_files(run_root: str) -> Dict[str, str]:
    """
    Scan a Run Root directory for loadable YAML config files.

    Returns dict of ``{relative_path: display_name}``.
    Searches both ``tasks/<name>/config.yaml`` and ``config_default.yaml``.
    The default template is listed first because it is the workspace parameter source.
    Task configs then follow the same logical order as Manager and Monitor.
    """
    if not os.path.isdir(run_root):
        return {}

    options: Dict[str, str] = {}

    from pyruns._config import TASKS_DIR
    from pyruns.utils.task_storage import visible_task_roots

    # config_default.yaml is the canonical workspace template for the Generator.
    default_path = os.path.abspath(os.path.join(run_root, CONFIG_DEFAULT_FILENAME)).replace("\\", "/")
    if os.path.exists(default_path):
        options[default_path] = "config_default.yaml"

    def load_entry(task_dir: str) -> Dict[str, Any] | None:
        cfg_path = os.path.join(task_dir, CONFIG_FILENAME)
        if not os.path.isfile(cfg_path):
            return None
        return template_task_entry(task_dir, cfg_path, load_task_metadata(task_dir))

    for actual_tasks_dir in visible_task_roots(os.path.join(run_root, TASKS_DIR)):
        if not os.path.isdir(actual_tasks_dir):
            continue
        try:
            with os.scandir(actual_tasks_dir) as entries:
                folders = sorted(entry.path for entry in entries
                                 if not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False))
            task_entries = [entry for entry in map_disk_reads(folders, load_entry) if entry is not None]
            for task in sort_tasks_for_manager(task_entries):
                options[str(task["_template_path"])] = str(task["name"])
        except OSError:
            pass

    return options


def preview_config_line(cfg: Mapping[Any, Any] | DictConfig, max_items: int = 6, max_len: int = 120) -> str:
    """Build a short preview string from config values (including nested).

    Visits nested fields without merging literal dotted keys with key paths.
    Truncates long values and adds ellipsis when exceeding max_items or max_len.
    """
    if not isinstance(cfg, Mapping):
        return ""
    fields = list(iter_config_fields(cfg))
    items = []
    for path, v in fields:
        if str(path[0]).startswith("_meta"):
            continue
        short_key = str(path[-1])
        # Truncate long values
        v_str = str(v)
        if len(v_str) > 20:
            v_str = v_str[:18] + ".."
        items.append(f"{short_key}={v_str}")
        if len(items) >= max_items:
            break

    result = ", ".join(items)
    remaining = len(fields) - len(items)
    if remaining > 0:
        result += f" …+{remaining}"
    if len(result) > max_len:
        result = result[:max_len - 3] + "..."
    return result


def iter_config_search_lines(cfg: Mapping[Any, Any] | DictConfig) -> Iterator[tuple[str, str]]:
    """Share the config field text used by filtering and match previews."""
    for path, value in iter_config_fields(cfg, include_empty=True):
        if str(path[0]).startswith("_meta"):
            continue
        key_text = ".".join(map(str, path))
        if value is None:
            value_text = "null"
        elif isinstance(value, bool):
            value_text = str(value).lower()
        elif isinstance(value, (list, ListConfig)):
            value_text = yaml.dump(
                to_container(value), Dumper=getattr(yaml, "CSafeDumper", yaml.SafeDumper),
                default_flow_style=True, allow_unicode=True, sort_keys=False, width=2**31 - 1,
            ).rstrip("\n")
        else:
            value_text = str(value)
        for line in f"{key_text}: {value_text}".splitlines():
            if line.strip():
                yield key_text, line


def build_config_preview_and_search_text(
    cfg: Mapping[Any, Any] | DictConfig,
    *,
    task_name: str = "",
    notes: str = "",
    max_items: int = 6,
    max_len: int = 120,
) -> Tuple[str, str]:
    """Build cached preview and normalized search text for a task config."""
    preview = preview_config_line(cfg, max_items=max_items, max_len=max_len)
    if not isinstance(cfg, Mapping):
        cfg = {}

    search_lines = [str(task_name or ""), str(notes or "")]
    search_lines.extend(line for _, line in iter_config_search_lines(cfg))

    blob = "\n".join(search_lines)
    normalized_blob = normalize_task_search_text(blob)
    return preview, normalized_blob


def validate_config_types_against_template(
    orig_config: Mapping[Any, Any] | DictConfig,
    new_configs: Iterable[Mapping[Any, Any] | DictConfig],
) -> Optional[str]:
    """Ensure generated configs match the primitive types of the original template.

    Allows int → float coercion (safe widening), and permits strings
    as wildcards (any type can parse from a string input).  Returns an
    error message string if a mismatch is found, or None if fully valid.
    """
    flat_orig = dict(iter_config_fields(orig_config))
    for config in new_configs:
        for k, v in iter_config_fields(config):
            if k in flat_orig:
                ov = flat_orig[k]
                if ov is None or isinstance(ov, str):
                    continue  # strings or null are untyped wildcards
                
                t_o = type(ov)
                t_n = type(v)
                
                if t_o is float and t_n is int:
                    continue  # safe coercion
                    
                if t_o is not t_n:
                    key_text = ".".join(map(str, k))
                    return (
                        f"输入类型错误!\n"
                        f"参数 '{key_text}' 原本是 {t_o.__name__}，"
                        f"但实际生成了 {t_n.__name__} 类型的 '{v}'。\n"
                        f"请检查并在生成器中重新输入纯{t_o.__name__}内容。"
                    )
    return None
