"""
Shared fixtures for pyruns tests.
"""
import os
import shutil
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest


# Editor/sync backup copies must not run alongside the maintained test modules.
collect_ignore_glob = ["test_*-TKB[0-9]*.py"]


_DEFAULT_TMP_ROOT = Path(tempfile.gettempdir()) / "pyruns-tests"
_LOCAL_TMP_ROOT = Path(os.environ.get("PYRUNS_TEST_TMP_ROOT", _DEFAULT_TMP_ROOT))


def _pyruns_project_ancestor(path: Path) -> Path | None:
    """Return the nearest ancestor whose project data could affect discovery."""

    resolved = path.resolve()
    for directory in (resolved, *resolved.parents):
        if directory.name == "_pyruns_":
            return directory.parent
        if (directory / "_pyruns_").is_dir():
            return directory
    return None


def _isolated_tmp_root(path: Path) -> Path:
    """Move the default test root outside every existing Pyruns project."""

    candidate = path.resolve()
    while (project := _pyruns_project_ancestor(candidate)) is not None:
        if "PYRUNS_TEST_TMP_ROOT" in os.environ:
            raise RuntimeError(
                "PYRUNS_TEST_TMP_ROOT must not be inside an existing Pyruns project: "
                f"{project}"
            )
        parent = project.parent
        if parent == project:
            raise RuntimeError(
                "cannot create an isolated Pyruns test directory on this filesystem"
            )
        candidate = parent / _DEFAULT_TMP_ROOT.name
    return candidate


@pytest.fixture(autouse=True)
def _prevent_windows_test_console_windows(monkeypatch):
    """Keep every process spawned by tests invisible on Windows.

    ``subprocess.Popen`` is not the only process creation path on Windows:
    ``multiprocessing`` calls ``_winapi.CreateProcess`` directly.  Cover both
    entry points so a test cannot accidentally allocate a new console window.
    """

    if os.name != "nt":
        yield
        return

    import _winapi

    def hidden_creation_flags(value: int | None) -> int:
        creationflags = int(value or 0)
        creationflags &= ~subprocess.CREATE_NEW_CONSOLE
        return creationflags | subprocess.CREATE_NO_WINDOW

    def hidden_startupinfo(startupinfo):
        if startupinfo is None:
            startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        return startupinfo

    original_init = subprocess.Popen.__init__

    def hidden_init(self, *args, **kwargs):
        kwargs["creationflags"] = hidden_creation_flags(kwargs.get("creationflags"))
        kwargs["startupinfo"] = hidden_startupinfo(kwargs.get("startupinfo"))
        original_init(self, *args, **kwargs)

    original_create_process = _winapi.CreateProcess

    def hidden_create_process(
        application_name,
        command_line,
        process_attributes,
        thread_attributes,
        inherit_handles,
        creation_flags,
        environment,
        current_directory,
        startup_info,
    ):
        return original_create_process(
            application_name,
            command_line,
            process_attributes,
            thread_attributes,
            inherit_handles,
            hidden_creation_flags(creation_flags),
            environment,
            current_directory,
            hidden_startupinfo(startup_info),
        )

    monkeypatch.setattr(subprocess.Popen, "__init__", hidden_init)
    monkeypatch.setattr(_winapi, "CreateProcess", hidden_create_process)
    yield


@pytest.fixture(autouse=True)
def _isolate_process_state(monkeypatch, tmp_path):
    """Keep installation-wide state beside, rather than inside, each test root."""

    # The project's custom ``tmp_path`` avoids the locked pytest temp root on
    # Windows/OneDrive.  Keep process state in a sibling so tests that assert
    # their workspace directory contents are not polluted by this fixture.
    # ``tempfile.mkdtemp`` requests a private 0700 directory on Windows.  A
    # number of OneDrive and managed Windows profiles reject subsequent child
    # creation in that directory, even for the creating process.  Use a
    # unique ordinary directory instead so the inherited workspace ACL remains
    # usable while each test still gets isolated process state.
    state_root = tmp_path.parent / f".process-state-{uuid.uuid4().hex}"
    state_root.mkdir(parents=True, exist_ok=False)
    session_dir = state_root / "session"
    session_dir.mkdir()
    monkeypatch.setenv("PYRUNS_UI_SESSION_STATE_DIR", str(session_dir))
    try:
        yield
    finally:
        shutil.rmtree(state_root, ignore_errors=True)


@pytest.fixture()
def tmp_path():
    """Workspace-local replacement for pytest's default tmp_path fixture."""
    shared_root = _isolated_tmp_root(_LOCAL_TMP_ROOT)
    root = shared_root
    path = root / uuid.uuid4().hex
    remove_tree = shutil.rmtree
    try:
        root.mkdir(parents=True, exist_ok=True)
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(
            "cannot create an isolated test directory; set PYRUNS_TEST_TMP_ROOT "
            "to a writable path outside every Pyruns project"
        ) from exc
    try:
        yield path
    finally:
        remove_tree(path, ignore_errors=True)


@pytest.fixture()
def isolated_tmp_root_resolver():
    """Expose the test-root invariant for its focused regression test."""

    return _isolated_tmp_root


@pytest.fixture()
def sample_config():
    """A minimal config dict with no pipe syntax."""
    return {
        "lr": 0.001,
        "batch_size": 32,
        "optimizer": "adam",
        "model": {
            "name": "resnet",
            "layers": 50,
        },
    }


@pytest.fixture()
def simulate_reparse(monkeypatch):
    """Mark selected paths as Windows reparse points without symlink privileges."""
    original_lstat = os.lstat
    targets = set()

    def lstat(path, *args, **kwargs):
        info = original_lstat(path, *args, **kwargs)
        if os.path.normcase(os.path.abspath(path)) not in targets:
            return info
        attributes = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
        attributes["st_file_attributes"] = (
            int(attributes.get("st_file_attributes", 0)) | stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
        return SimpleNamespace(**attributes)

    def mark(*paths):
        targets.update(os.path.normcase(os.path.abspath(path)) for path in paths)
        monkeypatch.setattr(os, "lstat", lstat)

    return mark


@pytest.fixture()
def freeze_file_attributes(monkeypatch):
    """Keep attributes fixed, with distinct path/handle ctime as seen on Windows."""
    original_stat, original_fstat = os.stat, os.fstat

    def freeze(path):
        target = str(path)
        before = original_stat(target)
        path_attributes = SimpleNamespace(**{
            name: getattr(before, name) for name in dir(before) if name.startswith("st_")
        })
        path_attributes.st_ctime_ns += 1

        def stat(candidate, *args, **kwargs):
            if isinstance(candidate, (str, os.PathLike)) and os.fspath(candidate) == target:
                return path_attributes
            return original_stat(candidate, *args, **kwargs)

        def fstat(fd):
            current = original_fstat(fd)
            if (current.st_dev, current.st_ino) == (before.st_dev, before.st_ino):
                return before
            return current

        monkeypatch.setattr(os, "stat", stat)
        monkeypatch.setattr(os, "fstat", fstat)

    return freeze


@pytest.fixture(params=["python", "libyaml"])
def pyruns_yaml_backend(request, monkeypatch):
    """Exercise YAML parsing and serialization with either backend and reset caches."""
    import yaml
    from pyruns.utils import config_utils

    with monkeypatch.context() as patch:
        if request.param == "python":
            patch.delattr(yaml, "CSafeLoader", raising=False)
            patch.delattr(yaml, "CDumper", raising=False)
        elif not hasattr(yaml, "CSafeLoader"):
            pytest.skip("PyYAML was installed without libyaml")
        config_utils._get_pyruns_yaml_loader.cache_clear()
        config_utils._get_pyruns_yaml_dumper.cache_clear()
        try:
            yield
        finally:
            config_utils._get_pyruns_yaml_loader.cache_clear()
            config_utils._get_pyruns_yaml_dumper.cache_clear()


@pytest.fixture()
def sample_config_with_pipes():
    """Config with product pipe syntax."""
    return {
        "lr": "0.001 | 0.01 | 0.1",
        "batch_size": "32 | 64",
        "optimizer": "adam",
        "model": {
            "name": "resnet",
            "layers": 50,
        },
    }


@pytest.fixture()
def sample_config_mixed():
    """Config with both product and zip pipe syntax."""
    return {
        "lr": "0.001 | 0.01 | 0.1",     # product: 3
        "batch_size": "32 | 64",          # product: 2
        "seed": "(1 | 2 | 3)",            # zip: 3
        "tag": "(a | b | c)",             # zip: 3
        "optimizer": "adam",               # fixed
    }

