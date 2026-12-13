"""Install and select app releases without replacing a live runner's files."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from importlib.metadata import distributions
from pathlib import Path

from packaging.version import InvalidVersion, Version


_RELEASES_DIR = ".pyruns-releases"
_MAX_MARKER_BYTES = 64 * 1024
_RELEASE_NAME = re.compile(r"release-[a-z0-9_]{8,32}")
_RUNTIME_TAG = f"{sys.implementation.cache_tag}-{sysconfig.get_platform()}"
_PUBLISHED_PREFIX = f"published-{_RUNTIME_TAG}-"
_MODULE_BOOTSTRAP = (
    "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
    "runpy.run_module(sys.argv.pop(1), run_name='__main__', alter_sys=True)"
)


def _published_version(name: str) -> Version | None:
    if name.startswith(_PUBLISHED_PREFIX):
        try:
            return Version(name.removeprefix(_PUBLISHED_PREFIX))
        except InvalidVersion:
            pass
    return None


def current_release_root() -> Path | None:
    root = Path(__file__).resolve().parent.parent
    if root.parent.name == _RELEASES_DIR and (
        _RELEASE_NAME.fullmatch(root.name) or _published_version(root.name) is not None
    ):
        return root
    return None


def installation_root() -> Path:
    release = current_release_root()
    return release.parent.parent if release is not None else Path(__file__).resolve().parent.parent


def _releases_root() -> Path:
    return installation_root() / _RELEASES_DIR


def _installed_release_marker(path: str) -> tuple[Version, str] | None:
    """Keep an already installed release selectable across a launcher upgrade."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(_MAX_MARKER_BYTES + 1)
        if len(raw) <= _MAX_MARKER_BYTES:
            record = json.loads(raw)
            if isinstance(record, dict) and _RELEASE_NAME.fullmatch(record.get("directory", "")):
                return Version(record["version"]), record["directory"]
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        pass
    return None


def _distribution_version(root: Path) -> str:
    try:
        package = next(iter(distributions(name="pyruns", path=[str(root)])), None)
        return str(Version(package.version)) if package is not None else ""
    except (OSError, TypeError, ValueError):
        return ""


def _verified_release(name: str, expected_version: Version) -> Path | None:
    if not _RELEASE_NAME.fullmatch(name) and _published_version(name) != expected_version:
        return None
    candidate = _releases_root() / name
    try:
        if (
            candidate.resolve(strict=True) == candidate
            and (candidate / "pyruns" / "__init__.py").is_file()
            and _distribution_version(candidate) == str(expected_version)
        ):
            return candidate
    except (OSError, RuntimeError):
        pass
    return None


def selected_release(fallback: str) -> tuple[str, Path | None]:
    """Read the version for new app processes, including later manual pip installs."""
    installed = _distribution_version(installation_root())
    running_release = current_release_root()
    running_version = _distribution_version(running_release) if running_release is not None else ""
    selected_root = None
    if running_version and (not installed or Version(running_version) > Version(installed)):
        installed, selected_root = running_version, running_release
    candidates: list[tuple[Version, str]] = []
    try:
        with os.scandir(_releases_root()) as entries:
            for entry in entries:
                version = _published_version(entry.name)
                if version is not None:
                    candidates.append((version, entry.name))
                elif entry.name == f"active-{_RUNTIME_TAG}.json" and entry.is_file(follow_symlinks=False):
                    candidate = _installed_release_marker(entry.path)
                    if candidate is not None:
                        candidates.append(candidate)
    except OSError:
        pass
    for version, name in sorted(candidates, reverse=True):
        if installed and version <= Version(installed):
            break
        root = _verified_release(name, version)
        if root is not None:
            return str(version), root
    return installed or fallback, selected_root


def create_release_directory() -> Path:
    root = _releases_root()
    root.mkdir(exist_ok=True)
    if root.resolve() != root:
        raise OSError("The Pyruns release directory cannot redirect outside this installation.")
    return Path(tempfile.mkdtemp(prefix="release-", dir=root))


def discard_unpublished_release(root: Path) -> None:
    """Remove an install that never became active."""
    if root.parent == _releases_root() and _RELEASE_NAME.fullmatch(root.name) and root.resolve() == root:
        shutil.rmtree(root, ignore_errors=True)


def publish_isolated_release(root: Path, version: str) -> Path:
    """Make a verified, complete install visible at its versioned path."""
    expected = Version(version)
    if not _RELEASE_NAME.fullmatch(root.name) or _verified_release(root.name, expected) != root:
        raise ValueError("The staged Pyruns release is unavailable.")
    if os.name != "nt":
        root.chmod(root.parent.stat().st_mode & 0o755)
    name = f"{_PUBLISHED_PREFIX}{expected}"
    target = root.with_name(name)
    try:
        root.rename(target)
    except OSError:
        # A concurrent publisher of this version may already have committed,
        # and NFS can report an error after the server executed the rename.
        if _verified_release(name, expected) != target:
            raise
    return target


def module_command(module: str, *args: str, release: Path | None = None) -> list[str]:
    if release is None:
        return [sys.executable, "-m", module, *args]
    return [sys.executable, "-I", "-c", _MODULE_BOOTSTRAP, str(release), module, *args]


def launch_cli_release(release: Path, program: str, args: list[str]) -> int:
    command = [
        sys.executable, "-I", "-c",
        "import sys; sys.path.insert(0, sys.argv.pop(1)); "
        "from pyruns.cli.app import main; "
        "raise SystemExit(main(sys.argv[2:], prog=sys.argv[1]))",
        str(release), program, *args,
    ]
    if os.name == "nt":
        from pyruns.utils.process_utils import hidden_subprocess_kwargs
        from pyruns.utils.terminal_capture import _windows_console_available

        process = subprocess.Popen(
            command,
            stdin=sys.stdin,
            stdout=sys.stdout,
            stderr=sys.stderr,
            **({} if _windows_console_available() else hidden_subprocess_kwargs()),
        )
        try:
            return process.wait()
        except KeyboardInterrupt:
            # The selected CLI also receives Ctrl+C on the shared console.
            # Give it time to cancel the exact foreground run it submitted.
            try:
                return process.wait(timeout=30)
            except (KeyboardInterrupt, subprocess.TimeoutExpired):
                return 130
    os.execv(sys.executable, command)
    raise RuntimeError("Could not launch the selected Pyruns release.")
