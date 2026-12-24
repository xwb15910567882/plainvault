"""Unified read-only operations and integrity checks (Python 3.12+ stdlib)."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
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
            if getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR:
                return True
        except FileNotFoundError:
            return False
        except OSError:
            return True
    return False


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
    """Validate an explicit directory path (non-empty, no control chars, no link)."""
    if not isinstance(path_str, str) or not path_str.strip() or has_control_chars(path_str):
        return None, "INVALID_DIRECTORY"
    candidate = Path(path_str)
    if not candidate.exists() and not is_reparse_or_link(candidate):
        return None, "DIRECTORY_NOT_FOUND"
    if is_reparse_or_link(candidate):
        return None, "UNSAFE_LINK_DETECTED"
    try:
        if not candidate.is_dir():
            return None, "NOT_A_DIRECTORY"
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None, "DIRECTORY_UNREADABLE"
    if is_reparse_or_link(resolved):
        return None, "UNSAFE_LINK_DETECTED"
    return resolved, None


def strip_link_target(raw_target: str) -> str:
    """Extract the path portion of a Markdown link destination."""
    target = raw_target.strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1].strip()
    # Drop optional Markdown title separated by whitespace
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
    parts = decoded.split("/")
    if any(p == "" for p in parts if p != ""):
        parts = [p for p in parts if p != ""]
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
