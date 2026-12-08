"""Cross-platform filesystem, link-safety, locking, and executable helpers."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import time

from .protocol import Rejected

IS_WINDOWS = os.name == "nt"

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


def is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symlink or (on Windows) a reparse point/junction."""
    try:
        if path.is_symlink():
            return True
        if IS_WINDOWS:
            info = os.lstat(path)
            return bool(getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)
    except FileNotFoundError:
        return False
    return False


def verify_regular_stat(info: os.stat_result) -> None:
    """Reject non-regular or multi-linked task/lock files."""
    if not stat.S_ISREG(info.st_mode):
        raise Rejected("expected a regular, singly linked task or lock file")
    if info.st_nlink != 1 and not (IS_WINDOWS and info.st_nlink == 0):
        raise Rejected("expected a regular, singly linked task or lock file")


def verify_root_identity(info: os.stat_result, expected: tuple[int, int]) -> None:
    """Verify repository root device/inode identity when supported by the filesystem."""
    if expected[1] != 0 and (info.st_dev, info.st_ino) != expected:
        raise Rejected("configured project root has changed")


if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    _LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
    _ERROR_LOCK_VIOLATION = 33
    _ERROR_IO_PENDING = 997

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.LockFileEx.restype = wintypes.BOOL

    _kernel32.UnlockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL

    def lock_file(fd: int, *, nonblocking: bool = False) -> None:
        handle = msvcrt.get_osfhandle(fd)
        flags = _LOCKFILE_EXCLUSIVE_LOCK | (_LOCKFILE_FAIL_IMMEDIATELY if nonblocking else 0)
        overlapped = _OVERLAPPED()
        ok = _kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(overlapped))
        if not ok:
            err = ctypes.get_last_error()
            if nonblocking and err in (_ERROR_LOCK_VIOLATION, _ERROR_IO_PENDING):
                raise BlockingIOError("file lock is held by another process")
            raise ctypes.WinError(err)

    def unlock_file(fd: int) -> None:
        handle = msvcrt.get_osfhandle(fd)
        overlapped = _OVERLAPPED()
        _kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlapped))

else:
    import fcntl

    def lock_file(fd: int, *, nonblocking: bool = False) -> None:
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
        fcntl.flock(fd, flags)

    def unlock_file(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def replace_file(
    src,
    dst,
    *,
    src_dir_fd: int | None = None,
    dst_dir_fd: int | None = None,
    max_attempts: int = 8,
) -> None:
    """Atomically replace dst with src, retrying transient Windows sharing violations."""
    if not IS_WINDOWS:
        os.replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        return

    for attempt in range(max_attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt + 1 >= max_attempts:
                raise
            time.sleep(0.005 * (attempt + 1))


def is_executable_file(
    path: Path,
    *,
    windows: bool | None = None,
    pathext: str | None = None,
) -> bool:
    """Return True if path is a regular executable file on the target platform."""
    if not path.is_file():
        return False
    is_win = IS_WINDOWS if windows is None else windows
    if not is_win:
        return os.access(path, os.X_OK)
    raw_exts = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD") if pathext is None else pathext
    exts = {ext.strip().lower() for ext in raw_exts.split(";") if ext.strip()}
    if not exts:
        exts = {".com", ".exe", ".bat", ".cmd"}
    return path.suffix.lower() in exts
