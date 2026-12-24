"""Read-only restore byte-integrity verification (`python -B -m ops verify-restore`)."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from . import (
    FAIL,
    PASS,
    UNKNOWN,
    exit_code_for,
    is_reparse_or_link,
    is_unc_or_device_path,
    is_unsupported_windows_path_form,
    validate_safe_dir,
)

_CHUNK_SIZE = 65536


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _scan_tree(root: Path) -> tuple[dict[str, Path], int, str | None]:
    """Iteratively enumerate regular files beneath root without following links.

    Returns (rel_posix -> path, unreadable_dir_count, fatal_reason_code).
    """
    files: dict[str, Path] = {}
    unreadable = 0
    stack: list[Path] = [root]

    while stack:
        current = stack.pop()
        if is_reparse_or_link(current):
            return {}, unreadable, "UNSAFE_LINK_DETECTED"
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    entry_path = Path(entry.path)
                    if is_reparse_or_link(entry_path):
                        return {}, unreadable, "UNSAFE_LINK_DETECTED"
                    try:
                        st = os.lstat(entry_path)
                    except OSError:
                        unreadable += 1
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry_path)
                    elif stat.S_ISREG(st.st_mode):
                        rel = entry_path.relative_to(root).as_posix()
                        files[rel] = entry_path
                    else:
                        return {}, unreadable, "UNSAFE_FILE_TYPE"
        except OSError:
            unreadable += 1

    return files, unreadable, None


def _empty_counts() -> dict[str, int]:
    return {
        "total": 0,
        "matched": 0,
        "missing": 0,
        "extra": 0,
        "different": 0,
        "unreadable": 0,
    }


def run_verify_restore(source_str: str, restored_str: str) -> tuple[dict, int]:
    """Compare a frozen source directory against an independent restored directory.

    Only reports aggregate integer counts and status/reason codes — never file
    names, absolute paths, or file contents.
    """
    if is_unc_or_device_path(source_str) or is_unc_or_device_path(restored_str):
        return {"schema": 1, "status": FAIL, "reason": "UNC_PATH_REJECTED", "counts": _empty_counts()}, exit_code_for(FAIL)
    if is_unsupported_windows_path_form(source_str) or is_unsupported_windows_path_form(restored_str):
        return {"schema": 1, "status": FAIL, "reason": "UNSUPPORTED_PATH_FORM", "counts": _empty_counts()}, exit_code_for(FAIL)

    src, src_err = validate_safe_dir(source_str)
    if src_err is not None or src is None:
        reason = src_err if src_err in ("UNSAFE_LINK_DETECTED", "UNC_PATH_REJECTED", "UNSUPPORTED_PATH_FORM") else "INVALID_SOURCE"
        return {"schema": 1, "status": FAIL, "reason": reason, "counts": _empty_counts()}, exit_code_for(FAIL)

    dst, dst_err = validate_safe_dir(restored_str)
    if dst_err is not None or dst is None:
        reason = dst_err if dst_err in ("UNSAFE_LINK_DETECTED", "UNC_PATH_REJECTED", "UNSUPPORTED_PATH_FORM") else "INVALID_RESTORED"
        return {"schema": 1, "status": FAIL, "reason": reason, "counts": _empty_counts()}, exit_code_for(FAIL)

    if src == dst:
        return {"schema": 1, "status": FAIL, "reason": "SAME_DIRECTORY", "counts": _empty_counts()}, exit_code_for(FAIL)

    if src.is_relative_to(dst) or dst.is_relative_to(src):
        return {"schema": 1, "status": FAIL, "reason": "NESTED_DIRECTORY", "counts": _empty_counts()}, exit_code_for(FAIL)

    src_files, src_unreadable, src_fatal = _scan_tree(src)
    if src_fatal is not None:
        return {"schema": 1, "status": FAIL, "reason": src_fatal, "counts": _empty_counts()}, exit_code_for(FAIL)

    dst_files, dst_unreadable, dst_fatal = _scan_tree(dst)
    if dst_fatal is not None:
        return {"schema": 1, "status": FAIL, "reason": dst_fatal, "counts": _empty_counts()}, exit_code_for(FAIL)

    unreadable = src_unreadable + dst_unreadable
    if (len(src_files) == 0 and src_unreadable == 0) or (len(dst_files) == 0 and dst_unreadable == 0):
        return {"schema": 1, "status": FAIL, "reason": "EMPTY_SAMPLE", "counts": _empty_counts()}, exit_code_for(FAIL)

    src_keys = set(src_files.keys())
    dst_keys = set(dst_files.keys())
    missing = len(src_keys - dst_keys)
    extra = len(dst_keys - src_keys)
    matched = 0
    different = 0

    for rel in sorted(src_keys & dst_keys):
        try:
            src_hash = _sha256_file(src_files[rel])
            dst_hash = _sha256_file(dst_files[rel])
        except OSError:
            unreadable += 1
            continue
        if src_hash == dst_hash:
            matched += 1
        else:
            different += 1

    counts = {
        "total": len(src_files),
        "matched": matched,
        "missing": missing,
        "extra": extra,
        "different": different,
        "unreadable": unreadable,
    }
    if missing + extra + different > 0:
        return {"schema": 1, "status": FAIL, "reason": "RESTORE_MISMATCH", "counts": counts}, exit_code_for(FAIL)
    if unreadable > 0:
        return {"schema": 1, "status": UNKNOWN, "reason": "UNREADABLE_FILES", "counts": counts}, exit_code_for(UNKNOWN)
    return {"schema": 1, "status": PASS, "reason": "OK", "counts": counts}, exit_code_for(PASS)
