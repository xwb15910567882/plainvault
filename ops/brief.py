"""Cross-platform `current-brief` mirror management (`python -B -m ops brief`).

Protection boundary:
- Metadata `source_path` uses a normalized in-vault POSIX relative path so the
  tool itself does not inject host drive letters or absolute root paths.
- Deterministic guards reject obvious host paths, UNC prefixes, home paths, and
  private config directory segments in `source_path` and brief body without
  rewriting source files or changing the legacy SHA-256 algorithm.
- Rule-based checks are NOT an automatic redaction guarantee. Operators must
  still review relative project names and brief contents manually before sharing.
- Never uploads to cloud services or automatically archives/moves old mirrors.
"""

from __future__ import annotations

import json
import os
import re
import stat
import uuid
from pathlib import Path
from typing import Callable

from offline.offline import parse_current_brief

from . import (
    FAIL,
    PASS,
    WARN,
    check_no_links_up_to,
    exit_code_for,
    has_control_chars,
    is_reparse_or_link,
    is_unc_or_device_path,
    is_unsupported_windows_path_form,
    validate_safe_dir,
    validate_safe_file,
)

_REV64_RE = re.compile(r"^[0-9A-F]{64}$")
_MAX_READ_BYTES = 2 * 1024 * 1024

# Only exempt explicit http/https web URLs, stopping at whitespace, ASCII delimiters,
# and CJK/fullwidth punctuation so trailing local paths are still inspected.
_WEB_URL_RE = re.compile(r"\bhttps?://[^\s)\]>\"'<\u3000-\u303f\uff00-\uffef]+", re.I)

# Deterministic private-path guards (aid only; NOT an automatic redaction guarantee).
_WIN_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]")
_UNC_IN_TEXT_RE = re.compile(r"(?<!:)(?:\\\\|//|\\/|/\\)[^\s\\/'\"`<>()\[\]{}]+[\\/][^\s\\/'\"`<>()\[\]{}]+")
_POSIX_HOME_RE = re.compile(r"(?<![A-Za-z0-9_])(?:/Users/|/home/|/root/|~/)[^\s\\/'\"`<>()\[\]{}]+")
_PRIVATE_SEGMENTS = frozenset({
    "users",
    "appdata",
    "localappdata",
    "roaming",
    "documents and settings",
    ".codex",
    ".gemini",
    ".dsh",
    ".obsidian",
    ".ssh",
    ".aws",
})
_PRIVATE_SEG_IN_TEXT_RE = re.compile(
    r"(?:^|[\\/\s\"'`(])(users|appdata|localappdata|roaming|documents and settings|\.codex|\.gemini|\.dsh|\.obsidian|\.ssh|\.aws)(?:[\\/]|$)",
    re.I,
)

# Optional test hooks invoked right before final publish after temp fsync/readback.
_before_publish_hook: Callable[[], None] | None = None
_before_confirm_publish_hook: Callable[[], None] | None = None


def _lexical_path_error(path_str: str) -> str | None:
    if is_unc_or_device_path(path_str):
        return "UNC_PATH_REJECTED"
    if is_unsupported_windows_path_form(path_str):
        return "UNSUPPORTED_PATH_FORM"
    return None


def _preflight_paths(paths: list[str]) -> str | None:
    for path_str in paths:
        err = _lexical_path_error(path_str)
        if err is not None:
            return err
    return None


def _fail(reason: str, **extra: object) -> tuple[dict, int]:
    payload: dict[str, object] = {"schema": 1, "status": FAIL, "reason": reason}
    payload.update(extra)
    return payload, exit_code_for(FAIL)


def _normalize_text(raw: bytes) -> str:
    return raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")


def _validate_current_rel(current_rel: str) -> tuple[Path | None, str | None]:
    """Lexically validate --current BEFORE any filesystem IO."""
    if not isinstance(current_rel, str) or not current_rel.strip():
        return None, "INVALID_CURRENT_PATH"
    if is_unc_or_device_path(current_rel):
        return None, "UNC_PATH_REJECTED"
    if has_control_chars(current_rel):
        return None, "INVALID_CURRENT_PATH"
    if any(ch in current_rel for ch in ("\\", ":", "%", "#", "?")):
        return None, "INVALID_CURRENT_PATH"
    if current_rel.startswith("/"):
        return None, "INVALID_CURRENT_PATH"
    parts = current_rel.split("/")
    if any(seg in ("", ".", "..") for seg in parts):
        return None, "INVALID_CURRENT_PATH"
    if parts[-1] != "CURRENT.md":
        return None, "INVALID_CURRENT_PATH"
    rel_path = Path(*parts)
    label = rel_path.as_posix()
    if label.startswith("/") or ":" in label or "\\" in label or ".." in label.split("/"):
        return None, "INVALID_CURRENT_PATH"
    return rel_path, None


def _has_private_path_in_source(source_rel: str) -> bool:
    for seg in source_rel.split("/"):
        if seg.lower() in _PRIVATE_SEGMENTS:
            return True
    return False


def _has_private_path_in_body(body: str) -> bool:
    # Exempt only explicit http/https web URLs; keep file:// and trailing prose intact.
    without_web_urls = _WEB_URL_RE.sub(" ", body)
    if _WIN_DRIVE_PATH_RE.search(without_web_urls):
        return True
    if _POSIX_HOME_RE.search(without_web_urls):
        return True
    if _UNC_IN_TEXT_RE.search(without_web_urls):
        return True
    if _PRIVATE_SEG_IN_TEXT_RE.search(without_web_urls):
        return True
    return False


def _read_regular_bytes(path: Path) -> tuple[bytes | None, str | None]:
    if is_reparse_or_link(path):
        return None, "UNSAFE_LINK_DETECTED"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, "FILE_MISSING"
    except OSError:
        return None, "UNREADABLE_FILE"
    if not stat.S_ISREG(st.st_mode):
        return None, "UNSAFE_FILE_TYPE"
    if st.st_size > _MAX_READ_BYTES:
        return None, "FILE_TOO_LARGE"
    try:
        return path.read_bytes(), None
    except OSError:
        return None, "UNREADABLE_FILE"


def _load_source_brief(root_resolved: Path, rel_path: Path) -> tuple[dict | None, Path | None, str | None]:
    target = root_resolved / rel_path
    link_err = check_no_links_up_to(root_resolved, target)
    if link_err is not None:
        return None, None, link_err
    raw, read_err = _read_regular_bytes(target)
    if read_err is not None or raw is None:
        return None, None, "CURRENT_UNVERIFIED" if read_err == "FILE_MISSING" else read_err
    source_label = rel_path.as_posix()
    if _has_private_path_in_source(source_label):
        return None, None, "PRIVATE_PATH_DETECTED"
    try:
        parsed = parse_current_brief(raw, source_label)
    except (ValueError, UnicodeDecodeError):
        return None, None, "INVALID_CURRENT_MARKERS"
    if _has_private_path_in_body(parsed["body"]):
        return None, None, "PRIVATE_PATH_DETECTED"
    return parsed, target, None


def _validate_out_dir_isolated(root_resolved: Path, out_dir_str: str) -> tuple[Path | None, str | None]:
    out_dir, err = validate_safe_dir(out_dir_str)
    if err is not None or out_dir is None:
        return None, err or "INVALID_OUTPUT_DIR"
    if out_dir == root_resolved or out_dir.is_relative_to(root_resolved) or root_resolved.is_relative_to(out_dir):
        return None, "UNSAFE_OUTPUT_DIR"
    return out_dir, None


def _validate_record_target(root_resolved: Path, record_str: str) -> tuple[Path | None, str | None]:
    if not isinstance(record_str, str) or not record_str.strip() or has_control_chars(record_str):
        return None, "INVALID_RECORD_PATH"
    raw_path = Path(record_str)
    parent_str = str(raw_path.parent)
    if not raw_path.name or raw_path.name in (".", ".."):
        return None, "INVALID_RECORD_PATH"
    parent_dir, parent_err = validate_safe_dir(parent_str)
    if parent_err is not None or parent_dir is None:
        return None, parent_err or "INVALID_RECORD_PATH"
    target = parent_dir / raw_path.name
    if target == root_resolved or target.is_relative_to(root_resolved):
        return None, "UNSAFE_RECORD_PATH"
    if is_reparse_or_link(target):
        return None, "UNSAFE_LINK_DETECTED"
    if target.exists():
        _resolved_file, file_err = validate_safe_file(str(target))
        if file_err is not None:
            return None, file_err
    return target, None


def _mirror_path(out_dir: Path, short_rev: str) -> Path:
    return out_dir / f"current-brief_{short_rev}.md"


def _write_temp_and_verify(directory: Path, prefix: str, data: bytes) -> tuple[Path | None, str | None]:
    tmp = directory / f".tmp-{prefix}-{uuid.uuid4().hex}.part"
    try:
        with tmp.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        readback = tmp.read_bytes()
        if readback != data:
            raise OSError("TEMP_READBACK_MISMATCH")
        return tmp, None
    except OSError:
        try:
            if tmp.exists() or is_reparse_or_link(tmp):
                tmp.unlink()
        except OSError:
            pass
        return None, "WRITE_FAILED"


def _remove_temp(tmp: Path | None) -> None:
    if tmp is None:
        return
    try:
        if tmp.exists() or is_reparse_or_link(tmp):
            tmp.unlink()
    except OSError:
        pass


def _publish_exclusive(tmp: Path, target: Path, conflict_reason: str) -> tuple[bool, str | None]:
    """Atomically publish tmp -> target ONLY if target does not exist.

    Never falls back to overwriting os.replace(). Returns (published, err_reason).
    """
    try:
        os.link(tmp, target)
        return True, None
    except FileExistsError:
        return False, conflict_reason
    except OSError:
        return False, "EXCLUSIVE_PUBLISH_UNSUPPORTED"


def run_brief_show(root_str: str, current_rel: str) -> tuple[str | None, dict | None, int]:
    """Render `current-brief` using an in-vault relative source_path (stdout-only).

    Returns (mirror_document_or_None, error_or_warn_json_or_None, exit_code).
    """
    lex_err = _preflight_paths([root_str])
    if lex_err is not None:
        err_payload, code = _fail(lex_err)
        return None, err_payload, code
    rel_path, rel_err = _validate_current_rel(current_rel)
    if rel_err is not None or rel_path is None:
        err_payload, code = _fail(rel_err or "INVALID_CURRENT_PATH")
        return None, err_payload, code

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        err_payload, code = _fail(root_err or "INVALID_DIRECTORY")
        return None, err_payload, code
    parsed, _target, err = _load_source_brief(root, rel_path)
    if err is not None or parsed is None:
        err_payload, code = _fail(err or "CURRENT_UNVERIFIED")
        return None, err_payload, code
    warn = {"schema": 1, "status": WARN, "reason": "LONG_CURRENT"} if parsed["is_long"] else None
    return parsed["document"], warn, 0


def run_brief_compare(root_str: str, current_rel: str, out_dir_str: str) -> tuple[dict, int]:
    """Read-only comparison between CURRENT.md and its mirror in --out-dir."""
    lex_err = _preflight_paths([root_str, out_dir_str])
    if lex_err is not None:
        return _fail(lex_err, match=False)
    rel_path, rel_err = _validate_current_rel(current_rel)
    if rel_err is not None or rel_path is None:
        return _fail(rel_err or "INVALID_CURRENT_PATH", match=False)

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        return _fail(root_err or "INVALID_DIRECTORY", match=False)
    out_dir, out_err = _validate_out_dir_isolated(root, out_dir_str)
    if out_err is not None or out_dir is None:
        return _fail(out_err or "INVALID_OUTPUT_DIR", match=False)
    parsed, _src_path, err = _load_source_brief(root, rel_path)
    if err is not None or parsed is None:
        return _fail(err or "CURRENT_UNVERIFIED", match=False)

    target = _mirror_path(out_dir, parsed["short_revision_id"])
    raw, read_err = _read_regular_bytes(target)
    if read_err == "FILE_MISSING":
        return _fail("MIRROR_MISSING", match=False, short_revision_id=parsed["short_revision_id"])
    if read_err is not None or raw is None:
        return _fail(read_err or "UNREADABLE_FILE", match=False)
    try:
        existing_norm = _normalize_text(raw)
    except UnicodeDecodeError:
        return _fail("POINTER_MISMATCH", match=False)
    if existing_norm != parsed["document"]:
        return _fail("POINTER_MISMATCH", match=False, short_revision_id=parsed["short_revision_id"])
    status = WARN if parsed["is_long"] else PASS
    reason = "LONG_CURRENT" if parsed["is_long"] else "MATCH"
    return {
        "schema": 1,
        "status": status,
        "reason": reason,
        "match": True,
        "short_revision_id": parsed["short_revision_id"],
        "source_revision_id": parsed["source_revision_id"],
        "long_current": parsed["is_long"],
    }, exit_code_for(status)


def run_brief_sync(root_str: str, current_rel: str, out_dir_str: str) -> tuple[dict, int]:
    """Generate a new local mirror file in --out-dir without overwriting conflicts."""
    lex_err = _preflight_paths([root_str, out_dir_str])
    if lex_err is not None:
        return _fail(lex_err, written=False, published=False, readback_verified=False)
    rel_path, rel_err = _validate_current_rel(current_rel)
    if rel_err is not None or rel_path is None:
        return _fail(rel_err or "INVALID_CURRENT_PATH", written=False, published=False, readback_verified=False)

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        return _fail(root_err or "INVALID_DIRECTORY", written=False, published=False, readback_verified=False)
    out_dir, out_err = _validate_out_dir_isolated(root, out_dir_str)
    if out_err is not None or out_dir is None:
        return _fail(out_err or "INVALID_OUTPUT_DIR", written=False, published=False, readback_verified=False)
    parsed, _src_path, err = _load_source_brief(root, rel_path)
    if err is not None or parsed is None:
        return _fail(err or "CURRENT_UNVERIFIED", written=False, published=False, readback_verified=False)

    short_rev = parsed["short_revision_id"]
    full_rev = parsed["source_revision_id"]
    doc_bytes = parsed["document"].encode("utf-8")
    target = _mirror_path(out_dir, short_rev)

    if is_reparse_or_link(target):
        return _fail("UNSAFE_LINK_DETECTED", written=False, published=False, readback_verified=False)
    if target.exists():
        raw_existing, read_err = _read_regular_bytes(target)
        if read_err is not None or raw_existing is None:
            return _fail(read_err or "UNREADABLE_FILE", written=False, published=False, readback_verified=False)
        try:
            existing_norm = _normalize_text(raw_existing)
        except UnicodeDecodeError:
            return _fail("POINTER_MISMATCH", written=False, published=False, readback_verified=False, short_revision_id=short_rev)
        if existing_norm == parsed["document"]:
            status = WARN if parsed["is_long"] else PASS
            reason = "LONG_CURRENT" if parsed["is_long"] else "ALREADY_SYNCED"
            return {
                "schema": 1,
                "status": status,
                "reason": reason,
                "written": False,
                "published": False,
                "readback_verified": True,
                "short_revision_id": short_rev,
                "source_revision_id": full_rev,
                "long_current": parsed["is_long"],
            }, exit_code_for(status)
        return _fail("POINTER_MISMATCH", written=False, published=False, readback_verified=False, short_revision_id=short_rev)

    tmp, write_err = _write_temp_and_verify(out_dir, "brief", doc_bytes)
    if write_err is not None or tmp is None:
        return _fail(write_err or "WRITE_FAILED", written=False, published=False, readback_verified=False)

    published = False
    try:
        if _before_publish_hook is not None:
            _before_publish_hook()
        latest, _latest_path, latest_err = _load_source_brief(root, rel_path)
        if latest_err is not None or latest is None or latest["source_revision_id"] != full_rev or latest["document"] != parsed["document"]:
            return _fail("SOURCE_CHANGED_DURING_SYNC", written=False, published=False, readback_verified=False)
        if is_reparse_or_link(target):
            return _fail("UNSAFE_LINK_DETECTED", written=False, published=False, readback_verified=False)
        published, pub_err = _publish_exclusive(tmp, target, "POINTER_MISMATCH")
        if not published:
            return _fail(pub_err or "WRITE_FAILED", written=False, published=False, readback_verified=False, short_revision_id=short_rev)
    finally:
        _remove_temp(tmp)

    readback, rb_err = _read_regular_bytes(target)
    if rb_err is not None or readback != doc_bytes:
        return _fail(
            "PUBLISHED_READBACK_UNVERIFIED",
            written=True,
            published=True,
            readback_verified=False,
            short_revision_id=short_rev,
        )

    status = WARN if parsed["is_long"] else PASS
    reason = "LONG_CURRENT" if parsed["is_long"] else "SYNCED"
    return {
        "schema": 1,
        "status": status,
        "reason": reason,
        "written": True,
        "published": True,
        "readback_verified": True,
        "short_revision_id": short_rev,
        "source_revision_id": full_rev,
        "long_current": parsed["is_long"],
    }, exit_code_for(status)


def run_brief_confirm(
    root_str: str,
    current_rel: str,
    out_dir_str: str,
    revision: str,
    record_str: str,
) -> tuple[dict, int]:
    """Create a local manual confirmation declaration without overwriting existing files."""
    lex_err = _preflight_paths([root_str, out_dir_str, record_str])
    if lex_err is not None:
        return _fail(lex_err, recorded=False, published=False, readback_verified=False)
    rel_path, rel_err = _validate_current_rel(current_rel)
    if rel_err is not None or rel_path is None:
        return _fail(rel_err or "INVALID_CURRENT_PATH", recorded=False, published=False, readback_verified=False)
    if not isinstance(revision, str) or not _REV64_RE.fullmatch(revision):
        return _fail("INVALID_REVISION", recorded=False, published=False, readback_verified=False)

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        return _fail(root_err or "INVALID_DIRECTORY", recorded=False, published=False, readback_verified=False)
    out_dir, out_err = _validate_out_dir_isolated(root, out_dir_str)
    if out_err is not None or out_dir is None:
        return _fail(out_err or "INVALID_OUTPUT_DIR", recorded=False, published=False, readback_verified=False)
    record_path, rec_err = _validate_record_target(root, record_str)
    if rec_err is not None or record_path is None:
        return _fail(rec_err or "INVALID_RECORD_PATH", recorded=False, published=False, readback_verified=False)

    parsed, _src_path, err = _load_source_brief(root, rel_path)
    if err is not None or parsed is None:
        return _fail(err or "CURRENT_UNVERIFIED", recorded=False, published=False, readback_verified=False)
    if parsed["source_revision_id"] != revision:
        return _fail("REVISION_MISMATCH", recorded=False, published=False, readback_verified=False)

    short_rev = parsed["short_revision_id"]
    mirror_file = _mirror_path(out_dir, short_rev)
    if record_path.resolve(strict=False) == mirror_file.resolve(strict=False):
        return _fail("RECORD_CONFLICTS_WITH_MIRROR", recorded=False, published=False, readback_verified=False)

    raw_mirror, m_err = _read_regular_bytes(mirror_file)
    if m_err == "FILE_MISSING":
        return _fail("MIRROR_MISSING", recorded=False, published=False, readback_verified=False, short_revision_id=short_rev)
    if m_err is not None or raw_mirror is None:
        return _fail(m_err or "UNREADABLE_FILE", recorded=False, published=False, readback_verified=False)
    try:
        mirror_norm = _normalize_text(raw_mirror)
    except UnicodeDecodeError:
        return _fail("POINTER_MISMATCH", recorded=False, published=False, readback_verified=False, short_revision_id=short_rev)
    if mirror_norm != parsed["document"]:
        return _fail("POINTER_MISMATCH", recorded=False, published=False, readback_verified=False, short_revision_id=short_rev)

    record_obj = {
        "schema": 1,
        "declaration": "LOCAL_MANUAL_CONFIRMATION",
        "source_path": parsed["source_path"],
        "source_revision_id": revision,
        "short_revision_id": short_rev,
        "note": "Local manual declaration only; does not access network or verify remote/cloud state.",
    }
    record_bytes = (json.dumps(record_obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")

    if record_path.exists():
        existing_rec, rec_read_err = _read_regular_bytes(record_path)
        if rec_read_err is not None or existing_rec is None:
            return _fail(rec_read_err or "UNREADABLE_FILE", recorded=False, published=False, readback_verified=False)
        if existing_rec == record_bytes:
            status = WARN if parsed["is_long"] else PASS
            reason = "LONG_CURRENT" if parsed["is_long"] else "ALREADY_CONFIRMED"
            return {
                "schema": 1,
                "status": status,
                "reason": reason,
                "recorded": False,
                "published": False,
                "readback_verified": True,
                "short_revision_id": short_rev,
                "source_revision_id": revision,
                "long_current": parsed["is_long"],
            }, exit_code_for(status)
        return _fail("RECORD_CONFLICT", recorded=False, published=False, readback_verified=False, short_revision_id=short_rev)

    tmp, write_err = _write_temp_and_verify(record_path.parent, "confirm", record_bytes)
    if write_err is not None or tmp is None:
        return _fail(write_err or "WRITE_FAILED", recorded=False, published=False, readback_verified=False)

    published = False
    try:
        if _before_confirm_publish_hook is not None:
            _before_confirm_publish_hook()
        latest, _latest_path, latest_err = _load_source_brief(root, rel_path)
        if latest_err is not None or latest is None or latest["source_revision_id"] != revision or latest["document"] != parsed["document"]:
            return _fail("SOURCE_CHANGED_DURING_CONFIRM", recorded=False, published=False, readback_verified=False)
        if is_reparse_or_link(record_path):
            return _fail("UNSAFE_LINK_DETECTED", recorded=False, published=False, readback_verified=False)
        published, pub_err = _publish_exclusive(tmp, record_path, "RECORD_CONFLICT")
        if not published:
            return _fail(pub_err or "WRITE_FAILED", recorded=False, published=False, readback_verified=False, short_revision_id=short_rev)
    finally:
        _remove_temp(tmp)

    readback, rb_err = _read_regular_bytes(record_path)
    if rb_err is not None or readback != record_bytes:
        return _fail(
            "PUBLISHED_READBACK_UNVERIFIED",
            recorded=True,
            published=True,
            readback_verified=False,
            short_revision_id=short_rev,
        )

    status = WARN if parsed["is_long"] else PASS
    reason = "LONG_CURRENT" if parsed["is_long"] else "CONFIRMED"
    return {
        "schema": 1,
        "status": status,
        "reason": reason,
        "recorded": True,
        "published": True,
        "readback_verified": True,
        "short_revision_id": short_rev,
        "source_revision_id": revision,
        "long_current": parsed["is_long"],
    }, exit_code_for(status)
