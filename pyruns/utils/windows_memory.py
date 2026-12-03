"""Read Windows working sets without psutil's system-wide fallback for protected PIDs."""

from ctypes import POINTER, Structure, WinDLL, WinError, byref, c_size_t, get_last_error, sizeof
from ctypes.wintypes import BOOL, DWORD, FILETIME, HANDLE, LONG, LPCWSTR, UINT, WCHAR
from typing import Iterable, Iterator


class _ProcessMemoryCounters(Structure):
    _fields_ = [
        ("cb", DWORD), ("PageFaultCount", DWORD),
        ("PeakWorkingSetSize", c_size_t), ("WorkingSetSize", c_size_t),
        ("QuotaPeakPagedPoolUsage", c_size_t), ("QuotaPagedPoolUsage", c_size_t),
        ("QuotaPeakNonPagedPoolUsage", c_size_t), ("QuotaNonPagedPoolUsage", c_size_t),
        ("PagefileUsage", c_size_t), ("PeakPagefileUsage", c_size_t),
    ]


_kernel = WinDLL("kernel32", use_last_error=True)
_open = _kernel.OpenProcess
_open.argtypes = (DWORD, BOOL, DWORD)
_open.restype = HANDLE
_read = _kernel.K32GetProcessMemoryInfo
_read.argtypes = (HANDLE, POINTER(_ProcessMemoryCounters), DWORD)
_read.restype = BOOL
_times = _kernel.GetProcessTimes
_times.argtypes = (HANDLE, POINTER(FILETIME), POINTER(FILETIME), POINTER(FILETIME), POINTER(FILETIME))
_times.restype = BOOL
_close = _kernel.CloseHandle
_close.argtypes = (HANDLE,)
_close.restype = BOOL
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class _ProcessEntry(Structure):
    _fields_ = [
        ("dwSize", DWORD), ("cntUsage", DWORD), ("pid", DWORD), ("heap", c_size_t),
        ("module", DWORD), ("threads", DWORD), ("ppid", DWORD), ("priority", LONG),
        ("flags", DWORD), ("name", WCHAR * 260),
    ]


def process_names_and_parents() -> Iterator[tuple[int, int, str]]:
    """One Toolhelp snapshot, including processes we cannot open for metrics."""
    snapshot = _kernel.CreateToolhelp32Snapshot
    snapshot.argtypes, snapshot.restype = (DWORD, DWORD), HANDLE
    first, following = _kernel.Process32FirstW, _kernel.Process32NextW
    for function in (first, following):
        function.argtypes, function.restype = (HANDLE, POINTER(_ProcessEntry)), BOOL
    handle = snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if handle == HANDLE(-1).value:
        raise WinError(get_last_error())
    entry = _ProcessEntry()
    entry.dwSize = sizeof(entry)
    try:
        ok = first(handle, byref(entry))
        while ok:
            if entry.pid:
                yield entry.pid, entry.ppid, entry.name
            ok = following(handle, byref(entry))
        if get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise WinError(get_last_error())
    finally:
        _close(handle)


def fixed_drives() -> Iterator[str]:
    """Filter drive types before asking for capacity on a drive root."""
    get_drives = _kernel.GetLogicalDrives
    get_drives.argtypes, get_drives.restype = (), DWORD
    get_type = _kernel.GetDriveTypeW
    get_type.argtypes, get_type.restype = (LPCWSTR,), UINT
    mask = get_drives()
    for bit in range(26):
        if mask & (1 << bit):
            root = chr(ord("A") + bit) + ":\\"
            if get_type(root) == 3:  # DRIVE_FIXED
                yield root


def working_sets(pids: Iterable[int]) -> Iterator[tuple[int, int]]:
    counters = _ProcessMemoryCounters()
    counters.cb = sizeof(counters)
    for pid in pids:
        handle = _open(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            continue
        try:
            ok = _read(handle, byref(counters), counters.cb)
        finally:
            _close(handle)
        if ok and counters.WorkingSetSize:
            yield pid, counters.WorkingSetSize


def _ticks(value: FILETIME) -> int:
    return (value.dwHighDateTime << 32) | value.dwLowDateTime


def process_cpu_times(pids: Iterable[int]) -> dict[tuple[int, float], float]:
    created, exited, kernel, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
    result = {}
    for pid in pids:
        handle = _open(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            continue
        try:
            if _times(handle, byref(created), byref(exited), byref(kernel), byref(user)):
                # Convert FILETIME to the Unix seconds returned by psutil.Process.create_time().
                birth = (_ticks(created) - 116444736000000000) / 10_000_000
                result[pid, birth] = (_ticks(kernel) + _ticks(user)) / 10_000_000
        finally:
            _close(handle)
    return result
