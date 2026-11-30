"""Windows file moves that consume a source name exactly once."""

from functools import lru_cache

from pyruns.utils.file_boundary import extended_io_path


@lru_cache(maxsize=1)
def _rename_api():
    import ctypes
    from ctypes import wintypes

    class FileRenameInfo(ctypes.Structure):
        _fields_ = [
            ("replace", wintypes.DWORD),
            ("root", wintypes.HANDLE),
            ("name_length", wintypes.DWORD),
            ("name", wintypes.WCHAR),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    rename = kernel.SetFileInformationByHandle
    rename.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    rename.restype = wintypes.BOOL
    open_file = kernel.CreateFileW
    open_file.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    open_file.restype = wintypes.HANDLE
    return rename, FileRenameInfo, open_file


def rename_once(source: str, target: str, *, replace: bool) -> None:
    import _winapi
    import ctypes

    delete = 0x00010000
    share_read_write = 0x00000003
    open_reparse_point = 0x00200000
    file_rename_info = 3
    rename, record_type, open_file = _rename_api()
    name = extended_io_path(target).encode("utf-16-le", errors="surrogatepass")
    offset = record_type.name.offset
    buffer = ctypes.create_string_buffer(offset + len(name) + 2)
    record = record_type.from_buffer(buffer)
    record.replace = replace
    record.name_length = len(name)
    ctypes.memmove(ctypes.addressof(buffer) + offset, name, len(name))

    # MoveFileEx can open one source twice before either caller moves it.
    # Opening with DELETE access and without FILE_SHARE_DELETE makes the
    # source lookup and move exclusive to this single, short-lived handle.
    # Use the Unicode entry point on Python versions whose _winapi wrapper
    # opens file names with the ANSI code page.
    handle = open_file(extended_io_path(source), delete, share_read_write, None,
                       _winapi.OPEN_EXISTING, open_reparse_point, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not rename(handle, file_rename_info, buffer, len(buffer)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _winapi.CloseHandle(handle)
