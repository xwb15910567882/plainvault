"""Explicit path and boundary enforcement for offline closeout processing.


Guarantees:
- Never discovers paths from user profile or environment defaults.
- Rejects UNC paths, parent traversal ('..'), symlink escapes, and forbidden
  client/profile directory names.
"""
from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath

FORBIDDEN_SEGMENTS = frozenset(
    {
        ".codex",
        ".gemini",
        ".dsh",
        ".obsidian",
        ".ssh",
        ".gnupg",
        ".git",
        "appdata",
        "localappdata",
        "strata",
    }
)


class BoundaryError(ValueError):
    """Raised when an input, database, or export path violates sandbox bounds."""


def _validate_raw_path(value: str | os.PathLike[str], code: str = "INVALID_PATH") -> Path:
    if not isinstance(value, (str, os.PathLike)):
        raise BoundaryError(code)
    raw = os.fspath(value)
    if not isinstance(raw, str) or not raw.strip():
        raise BoundaryError(code)
    if any(ord(ch) < 32 or ch == "\x7f" for ch in raw):
        raise BoundaryError("CONTROL_CHAR_IN_PATH")
    if raw.startswith("\\\\") or raw.startswith("//"):
        raise BoundaryError("UNC_PATH_REJECTED")
    win_view = PureWindowsPath(raw)
    if str(win_view.drive).startswith("\\\\"):
        raise BoundaryError("UNC_PATH_REJECTED")
    if ".." in Path(raw).parts or ".." in win_view.parts:
        raise BoundaryError("PATH_TRAVERSAL_REJECTED")
    return Path(raw)


def _check_no_symlinks(root: Path, target: Path) -> None:
    """Reject symlinks/junctions on root or any intermediate path component."""
    if root.is_symlink():
        raise BoundaryError("SYMLINK_REJECTED")
    try:
        rel = target.relative_to(root)
    except ValueError:
        return
    current = root
    for part in rel.parts:
        current = current / part
        if os.path.lexists(current):
            if current.is_symlink():
                raise BoundaryError("SYMLINK_REJECTED")
            if hasattr(os.path, "isjunction") and os.path.isjunction(current):
                raise BoundaryError("SYMLINK_REJECTED")


def _check_forbidden_segments(parts: tuple[str, ...]) -> None:
    for part in parts:
        if part.casefold() in FORBIDDEN_SEGMENTS:
            raise BoundaryError("FORBIDDEN_CLIENT_OR_PROFILE_PATH")


def validate_allowed_root(allowed_root: str | os.PathLike[str]) -> Path:
    """Validate an explicitly supplied working/sandbox root directory."""
    raw = _validate_raw_path(allowed_root, "INVALID_ALLOWED_ROOT")
    if raw.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(raw)):
        raise BoundaryError("SYMLINK_REJECTED")
    try:
        resolved = raw.resolve(strict=True)
    except OSError as exc:
        raise BoundaryError("ALLOWED_ROOT_UNAVAILABLE") from exc
    if not resolved.is_dir():
        raise BoundaryError("ALLOWED_ROOT_NOT_DIR")
    _check_forbidden_segments(resolved.parts)
    if resolved == resolved.parent:
        raise BoundaryError("FILESYSTEM_ROOT_REJECTED")
    return resolved


def ensure_within_root(
    allowed_root: str | os.PathLike[str],
    target: str | os.PathLike[str],
    *,
    must_exist: bool = True,
    allow_dir: bool = False,
) -> Path:
    """Ensure target is strictly contained inside allowed_root without escape."""
    root = validate_allowed_root(allowed_root)
    candidate_raw = _validate_raw_path(target, "INVALID_TARGET_PATH")
    candidate = candidate_raw if candidate_raw.is_absolute() else (root / candidate_raw)
    _check_no_symlinks(root, candidate)

    try:
        resolved = candidate.resolve(strict=must_exist)
    except OSError as exc:
        raise BoundaryError("TARGET_UNAVAILABLE") from exc

    if not resolved.is_relative_to(root):
        raise BoundaryError("OUTSIDE_ALLOWED_ROOT")

    rel = resolved.relative_to(root)
    _check_forbidden_segments(rel.parts)

    if resolved == root and not allow_dir:
        raise BoundaryError("TARGET_MUST_BE_FILE")
    if must_exist:
        if allow_dir:
            if not resolved.is_dir():
                raise BoundaryError("TARGET_NOT_DIR")
        elif not resolved.is_file():
            raise BoundaryError("TARGET_NOT_FILE")
    return resolved


def ensure_safe_db_path(
    allowed_root: str | os.PathLike[str],
    db_path: str | os.PathLike[str],
    *,
    must_exist: bool = False,
) -> Path:
    """Ensure SQLite database path is contained inside allowed_root."""
    resolved = ensure_within_root(allowed_root, db_path, must_exist=must_exist, allow_dir=False)
    if resolved.suffix.casefold() not in (".sqlite", ".db"):
        raise BoundaryError("INVALID_DB_EXTENSION")
    parent = resolved.parent
    if not parent.is_dir() or not parent.is_relative_to(validate_allowed_root(allowed_root)):
        raise BoundaryError("OUTSIDE_ALLOWED_ROOT")
    return resolved
