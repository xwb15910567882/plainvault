"""Read-only Windows process presence precheck (`python -B -m ops check-locks`, C08/R10).

Safety boundary:
- Counts ONLY exact basename matches for `Obsidian.exe`, `syncthing.exe`, and `codex.exe`.
- Uses read-only Win32 Toolhelp snapshot via ctypes (no child commands, no PIDs,
  no command lines, no accounts, no file paths, never stops any process).
- Checks `GetLastError() == ERROR_NO_MORE_FILES (18)` when enumeration ends; mid-loop
  failures return `UNKNOWN` (never misreported as zero watched processes).
- Non-Windows platforms or snapshot failures return `UNKNOWN` (never fake `PASS`).
- Always returns `directory_lock_verified: false` and `manual_confirmation_required: true`.
  Zero counts do NOT prove the directory is unlocked.
"""

from __future__ import annotations

import os

from . import PASS, UNKNOWN, WARN, exit_code_for

WATCHED_PROCESSES: tuple[str, ...] = ("Obsidian.exe", "syncthing.exe", "codex.exe")
_TH32CS_SNAPPROCESS = 0x00000002
_ERROR_NO_MORE_FILES = 18


def _snapshot_process_counts_windows() -> dict[str, int]:
    """Enumerate process executable basenames on Windows using read-only Toolhelp API."""
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    invalid_handle = ctypes.c_void_p(-1).value
    snap = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == invalid_handle:
        raise OSError("SNAPSHOT_HANDLE_INVALID")

    watched_map = {name.casefold(): name for name in WATCHED_PROCESSES}
    counts = {name: 0 for name in WATCHED_PROCESSES}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ctypes.set_last_error(0)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        if not ok:
            raise OSError("SNAPSHOT_ENUM_FAILED")
        while ok:
            canonical = watched_map.get(entry.szExeFile.casefold())
            if canonical is not None:
                counts[canonical] += 1
            ctypes.set_last_error(0)
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
            if not ok:
                last_err = ctypes.get_last_error()
                if last_err != _ERROR_NO_MORE_FILES:
                    raise OSError(f"SNAPSHOT_ENUM_INTERRUPTED:{last_err}")
    finally:
        kernel32.CloseHandle(snap)
    return counts


def run_check_locks() -> tuple[dict[str, object], int]:
    """Return read-only watched process counts without claiming directory lock verification."""
    if os.name != "nt":
        return {
            "schema": 1,
            "status": UNKNOWN,
            "reason": "UNSUPPORTED_PLATFORM",
            "directory_lock_verified": False,
            "manual_confirmation_required": True,
            "counts": None,
        }, exit_code_for(UNKNOWN)

    try:
        counts = _snapshot_process_counts_windows()
    except Exception:
        return {
            "schema": 1,
            "status": UNKNOWN,
            "reason": "SNAPSHOT_FAILED",
            "directory_lock_verified": False,
            "manual_confirmation_required": True,
            "counts": None,
        }, exit_code_for(UNKNOWN)

    any_active = any(v > 0 for v in counts.values())
    status = WARN if any_active else PASS
    reason = "POTENTIAL_PROCESS_ACTIVE" if any_active else "NO_WATCHED_PROCESS_COUNTED"
    return {
        "schema": 1,
        "status": status,
        "reason": reason,
        "directory_lock_verified": False,
        "manual_confirmation_required": True,
        "counts": counts,
    }, exit_code_for(status)
