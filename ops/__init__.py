"""Unified read-only operations and integrity checks (Python 3.12+ stdlib)."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote

__version__ = "0.1.0"

PASS = "PASS"
WARN = "WARN"
FAIL = "FAIL"
UNKNOWN = "UNKNOWN"
NOT_CONFIGURED = "NOT_CONFIGURED"

_SEVERITY_ORDER = (FAIL, UNKNOWN, WARN, PASS)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WINDOWS_DEVICE_SEG_RE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$", re.IGNORECASE)
_PROJECT_ID_BAD_CHARS = ("/", "\\", ":", "%")

DEFAULT_GENERAL_READ_ZONES = frozenset({"root_general", "projects", "inbox", "templates", "system"})
RESTRICTED_ZONES = frozenset({"personal", "restricted_history", "candidates", "device_state"})


def aggregate_status(checks: list[dict]) -> str:
    """Aggregate check statuses with FAIL > UNKNOWN > WARN > PASS.

    NOT_CONFIGURED entries are listed separately and excluded from aggregation.
    If no effective check remains, return UNKNOWN rather than PASS.
    """
    effective = [c["status"] for c in checks if c.get("status") != NOT_CONFIGURED]
    if not effective:
        return UNKNOWN
    for level in _SEVERITY_ORDER:
        if level in effective:
            return level
    return UNKNOWN


def exit_code_for(status: str) -> int:
    """Return CLI exit code: 0 for PASS/WARN, 1 for FAIL/UNKNOWN/other."""
    if status in (PASS, WARN):
        return 0
    return 1


def has_control_chars(value: str) -> bool:
    return bool(_CONTROL_CHAR_RE.search(value))


def is_unc_or_device_path(path_str: str) -> bool:
    """Lexically detect Windows UNC, network share, or device paths before any IO."""
    if not isinstance(path_str, str):
        return False
    if len(path_str) >= 2 and path_str[0] in ("\\", "/") and path_str[1] in ("\\", "/"):
        return True
    try:
        if PureWindowsPath(path_str).drive.startswith("\\\\"):
            return True
    except ValueError:
        return True
    for seg in re.split(r"[\\/]+", path_str):
        if seg and _WINDOWS_DEVICE_SEG_RE.match(seg):
            return True
    return False


def is_unsupported_windows_path_form(path_str: str) -> bool:
    """Lexically detect Windows drive-relative or root-relative paths (e.g. \\dir, /dir, C:dir)."""
    if os.name != "nt" or not isinstance(path_str, str):
        return False
    if is_unc_or_device_path(path_str):
        return False
    try:
        pw = PureWindowsPath(path_str)
    except ValueError:
        return True
    return bool(pw.drive) != bool(pw.root)


def is_reparse_or_link(path: Path) -> bool:
    """Return True if path is a symlink, Windows junction, or reparse point."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    if hasattr(path, "is_junction"):
        try:
            if path.is_junction():
                return True
        except OSError:
            return True
    if _REPARSE_ATTR:
        try:
            st = os.lstat(path)
            if (getattr(st, "st_file_attributes", 0) or 0) & _REPARSE_ATTR:
                return True
        except FileNotFoundError:
            return False
        except OSError:
            return True
    return False


def _check_single_component(path: Path) -> tuple[os.stat_result | None, str | None]:
    """Inspect a single path component with lstat without following links."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, "PATH_NOT_FOUND"
    except OSError:
        return None, "PATH_UNREADABLE"
    if stat.S_ISLNK(st.st_mode):
        return None, "UNSAFE_LINK_DETECTED"
    if _REPARSE_ATTR and ((getattr(st, "st_file_attributes", 0) or 0) & _REPARSE_ATTR):
        return None, "UNSAFE_LINK_DETECTED"
    if is_reparse_or_link(path):
        return None, "UNSAFE_LINK_DETECTED"
    return st, None


def _split_raw_components(path_str: str) -> tuple[Path | None, list[str]]:
    """Split a raw path string into an optional anchor and raw path segments."""
    raw_path = Path(path_str)
    if raw_path.is_absolute():
        anchor = Path(raw_path.anchor)
        parts = list(raw_path.parts[1:])
        return anchor, parts
    return None, [p for p in re.split(r"[\\/]+", path_str) if p]


def validate_explicit_path(
    path_str: str,
    *,
    expect_dir: bool,
    reject_hardlinks: bool = True,
) -> tuple[Path | None, str | None]:
    """Validate an explicit path component-by-component BEFORE calling resolve().

    Lexically rejects UNC/network/device paths before any filesystem access.
    Rejects symlinks, Windows junctions, and reparse points anywhere along
    the raw path, including intermediate parent directories.
    Regular files with st_nlink > 1 are rejected when reject_hardlinks is True.
    Directories are never subjected to file hardlink counts.
    """
    if not isinstance(path_str, str) or not path_str.strip() or has_control_chars(path_str):
        return None, "INVALID_DIRECTORY" if expect_dir else "INVALID_FILE"
    if is_unc_or_device_path(path_str):
        return None, "UNC_PATH_REJECTED"
    if is_unsupported_windows_path_form(path_str):
        return None, "UNSUPPORTED_PATH_FORM"

    anchor, raw_parts = _split_raw_components(path_str)
    if anchor is not None:
        cursor = anchor
        st, err = _check_single_component(cursor)
        if err is not None:
            return None, err
    else:
        try:
            cwd = Path(os.getcwd())
        except OSError:
            return None, "PATH_UNREADABLE"
        if is_unc_or_device_path(str(cwd)):
            return None, "UNC_PATH_REJECTED"
        cwd_anchor = Path(cwd.anchor)
        cursor = cwd_anchor
        st, err = _check_single_component(cursor)
        if err is not None:
            return None, err
        for seg in cwd.parts[1:]:
            cursor = cursor / seg
            st, err = _check_single_component(cursor)
            if err is not None:
                return None, err

    for seg in raw_parts:
        if seg == ".":
            continue
        if seg == "..":
            # Verify current cursor is not a link before stepping up.
            st, err = _check_single_component(cursor)
            if err is not None:
                return None, err
            cursor = cursor.parent
            st, err = _check_single_component(cursor)
            if err is not None:
                return None, err
            continue
        cursor = cursor / seg
        st, err = _check_single_component(cursor)
        if err is not None:
            return None, err

    if st is None:
        return None, "PATH_NOT_FOUND"
    if expect_dir:
        if not stat.S_ISDIR(st.st_mode):
            return None, "NOT_A_DIRECTORY"
    else:
        if not stat.S_ISREG(st.st_mode):
            return None, "UNSAFE_FILE_TYPE"
        if reject_hardlinks and st.st_nlink > 1:
            return None, "HARDLINK_DETECTED"

    try:
        resolved = cursor.resolve(strict=True)
    except OSError:
        return None, "PATH_UNREADABLE"
    return resolved, None


def check_no_links_up_to(root_resolved: Path, target_candidate: Path) -> str | None:
    """Verify every path component strictly beneath root_resolved is not a link."""
    try:
        rel = target_candidate.relative_to(root_resolved)
    except ValueError:
        return "PATH_ESCAPE"
    cursor = root_resolved
    for part in rel.parts:
        cursor = cursor / part
        if is_reparse_or_link(cursor):
            return "UNSAFE_LINK_DETECTED"
    return None


def validate_safe_dir(path_str: str) -> tuple[Path | None, str | None]:
    """Validate an explicit directory path component-by-component."""
    return validate_explicit_path(path_str, expect_dir=True)


def validate_safe_file(path_str: str, *, reject_hardlinks: bool = True) -> tuple[Path | None, str | None]:
    """Validate an explicit regular file path component-by-component."""
    return validate_explicit_path(path_str, expect_dir=False, reject_hardlinks=reject_hardlinks)


def is_within_root(root_resolved: Path, candidate_resolved: Path) -> bool:
    """Return True iff candidate_resolved is strictly equal to or beneath root_resolved."""
    try:
        candidate_resolved.relative_to(root_resolved)
        return True
    except ValueError:
        return False


def validate_project_id(project_id: str) -> str | None:
    """Validate a single-segment project identifier. Returns None if valid."""
    if not isinstance(project_id, str) or not project_id or project_id.strip() != project_id:
        return "INVALID_PROJECT_ID"
    if has_control_chars(project_id) or project_id in (".", ".."):
        return "INVALID_PROJECT_ID"
    if any(ch in project_id for ch in _PROJECT_ID_BAD_CHARS):
        return "INVALID_PROJECT_ID"
    if _WINDOWS_DEVICE_SEG_RE.match(project_id):
        return "INVALID_PROJECT_ID"
    return None


def validate_vault_relative_path(rel_str: str) -> tuple[Path | None, str | None]:
    """Lexically validate a vault-relative POSIX path before any filesystem access."""
    if not isinstance(rel_str, str) or not rel_str.strip() or has_control_chars(rel_str):
        return None, "PATH_ESCAPE"
    if is_unc_or_device_path(rel_str):
        return None, "UNC_PATH_REJECTED"
    if is_unsupported_windows_path_form(rel_str):
        return None, "UNSUPPORTED_PATH_FORM"
    if _WINDOWS_DRIVE_RE.match(rel_str) or PureWindowsPath(rel_str).is_absolute() or rel_str.startswith("/"):
        return None, "ABSOLUTE_PATH_REJECTED"
    if "\\" in rel_str or ":" in rel_str:
        return None, "PATH_ESCAPE"
    decoded = unquote(rel_str)
    if not decoded or has_control_chars(decoded) or "\\" in decoded or ":" in decoded:
        return None, "PATH_ESCAPE"
    if is_unc_or_device_path(decoded):
        return None, "UNC_PATH_REJECTED"
    if is_unsupported_windows_path_form(decoded):
        return None, "UNSUPPORTED_PATH_FORM"
    if _WINDOWS_DRIVE_RE.match(decoded) or decoded.startswith("/"):
        return None, "ABSOLUTE_PATH_REJECTED"
    raw_parts = decoded.split("/")
    if any(seg in ("", "..") for seg in raw_parts):
        return None, "PATH_ESCAPE"
    parts = [seg for seg in raw_parts if seg != "."]
    if not parts:
        return None, "PATH_ESCAPE"
    for seg in parts:
        if _WINDOWS_DEVICE_SEG_RE.match(seg):
            return None, "UNC_PATH_REJECTED"
    return Path(*parts), None


def classify_vault_zone(rel_posix: str) -> str:
    """Classify a normalized vault-relative POSIX path into a security zone."""
    parts = [p for p in rel_posix.split("/") if p and p != "."]
    if not parts:
        return "root_general"
    low_parts = [p.casefold() for p in parts]
    first = low_parts[0]
    last = low_parts[-1]

    if any(p.startswith(".") for p in low_parts):
        return "device_state"
    if first == "05-system-系统" and any(p in ("state-状态", "sync") for p in low_parts[1:]):
        return "device_state"
    if first in ("personal", "01-profile-个人档案") or last == "user.md":
        return "personal"
    if any(p in ("受限历史", "restricted-history", "history-历史版本") for p in low_parts):
        return "restricted_history"
    if first in ("04-archive-归档", "archive"):
        return "restricted_history"
    if any(p in ("candidates-候选", "pending-待确认", "candidates") for p in low_parts):
        return "candidates"
    if first in ("projects", "02-projects-项目", "10-项目"):
        return "projects"
    if first in ("inbox", "03-inbox-收件箱"):
        return "inbox"
    if first == "templates" or (first == "05-system-系统" and len(low_parts) > 1 and low_parts[1] == "templates-模板"):
        return "templates"
    if first == "05-system-系统":
        return "system"
    return "root_general"


def strip_link_target(raw_target: str) -> str:
    """Extract the path portion of a Markdown link destination."""
    target = raw_target.strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1].strip()
    parts = target.split(maxsplit=1)
    if len(parts) == 2 and (parts[1].startswith('"') or parts[1].startswith("'") or parts[1].startswith("(")):
        target = parts[0]
    for sep in ("#", "?"):
        idx = target.find(sep)
        if idx != -1:
            target = target[:idx]
    return target.strip()


def resolve_under_root(
    root_resolved: Path,
    base_file_rel: Path,
    raw_target: str,
) -> tuple[Path | None, str | None]:
    """Resolve a local relative Markdown link strictly inside root_resolved.

    Returns (resolved_candidate, None) on success or (None, reason_code) on error.
    """
    cleaned = strip_link_target(raw_target)
    if not cleaned:
        return None, "EMPTY_LINK"
    if has_control_chars(cleaned):
        return None, "PATH_ESCAPE"
    if cleaned.startswith("/") or cleaned.startswith("\\") or "\\" in cleaned:
        return None, "PATH_ESCAPE"
    if _WINDOWS_DRIVE_RE.match(cleaned) or ":" in cleaned:
        return None, "PATH_ESCAPE"
    decoded = unquote(cleaned)
    if has_control_chars(decoded) or "\\" in decoded or ":" in decoded or decoded.startswith("/"):
        return None, "PATH_ESCAPE"
    parts = [p for p in decoded.split("/") if p]
    base_dir = (root_resolved / base_file_rel).parent
    normalized = Path(os.path.normpath(str(base_dir.joinpath(*parts))))
    try:
        normalized.relative_to(root_resolved)
    except ValueError:
        return None, "PATH_ESCAPE"
    link_err = check_no_links_up_to(root_resolved, normalized)
    if link_err is not None:
        return None, link_err
    return normalized, None
