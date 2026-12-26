"""Shared restricted IO, safe walking, exclusive creation, and B05 atomic write (P4a).

Contract rules (Codex P0 Contract 2):
- All vault-internal targets MUST be safe relative paths checked lexically BEFORE IO,
  then validated component-by-component with lstat (no symlinks, junctions, reparse
  points, non-regular files, or hardlinks with st_nlink > 1), then re-checked after
  resolve(strict=True) for root containment and privacy zone ownership.
- Restricted zones (personal/USER, restricted history/archive, candidates/pending,
  hidden/device state) are denied for general reads and safe-write.
- `safe-write` defaults to dry-run precheck; `--apply` requires an explicit matching
  64-hex `--expected-sha256`. Self-declared approvals inside file content are ignored.
- Rollback on post-replace readback failure executes ONLY if the target still holds
  the exact bytes written by this call; third-party edits are preserved intact.
- Output payloads never echo host absolute paths or file body snippets.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import uuid
from pathlib import Path
from typing import Callable

from . import (
    DEFAULT_GENERAL_READ_ZONES,
    FAIL,
    PASS,
    RESTRICTED_ZONES,
    check_no_links_up_to,
    classify_vault_zone,
    exit_code_for,
    has_control_chars,
    is_reparse_or_link,
    is_unc_or_device_path,
    is_unsupported_windows_path_form,
    is_within_root,
    validate_safe_dir,
    validate_safe_file,
    validate_vault_relative_path,
)

_SHA256_RE = re.compile(r"^[0-9A-F]{64}$")
_G1_VERSION_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])V\d+(?:\.\d+){1,5}(?!\d|\.\d)", re.IGNORECASE)
_SINGLE_VERSION_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])V\d+(?![A-Za-z0-9])", re.IGNORECASE)
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DEFAULT_MAX_READ_BYTES = 5_000_000
_DEFAULT_MAX_WALK_FILES = 10_000

# Optional module-level hooks used exclusively for B05 fault-injection tests.
_backup_name_hook: Callable[[], str] | None = None
_fsync_hook: Callable[[str], None] | None = None
_before_replace_hook: Callable[[], None] | None = None
_after_replace_before_readback_hook: Callable[[], None] | None = None


def _is_formal_version_filename(filename: str) -> bool:
    """Reject formal versioned Markdown names aligned with G1 (`VERS`) plus single-number Vn."""
    stem = Path(filename).stem
    return bool(_G1_VERSION_TOKEN_RE.search(stem) or _SINGLE_VERSION_TOKEN_RE.search(stem))


def sha256_bytes(data: bytes) -> str:
    """Return uppercase 64-character SHA-256 hex digest."""
    return hashlib.sha256(data).hexdigest().upper()


def _zone_error(zone: str) -> str:
    return f"RESTRICTED_ZONE_{zone.upper()}"


def _lexical_external_error(path_str: str) -> str | None:
    if not isinstance(path_str, str) or not path_str.strip() or has_control_chars(path_str):
        return "INVALID_PATH"
    if is_unc_or_device_path(path_str):
        return "UNC_PATH_REJECTED"
    if is_unsupported_windows_path_form(path_str):
        return "UNSUPPORTED_PATH_FORM"
    return None


def _fail(reason: str, *, state: str | None = None, **extra: object) -> tuple[dict[str, object], int]:
    payload: dict[str, object] = {"schema": 1, "status": FAIL, "reason": reason}
    if state is not None:
        payload["state"] = state
    payload.update(extra)
    return payload, exit_code_for(FAIL)


def _stat_regular_single(path: Path, *, reject_hardlinks: bool = True) -> tuple[os.stat_result | None, str | None]:
    if is_reparse_or_link(path):
        return None, "UNSAFE_LINK_DETECTED"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, "FILE_MISSING"
    except OSError:
        return None, "UNREADABLE_FILE"
    if stat.S_ISLNK(st.st_mode):
        return None, "UNSAFE_LINK_DETECTED"
    if not stat.S_ISREG(st.st_mode):
        return None, "UNSAFE_FILE_TYPE"
    if reject_hardlinks and st.st_nlink > 1:
        return None, "HARDLINK_DETECTED"
    return st, None


def _file_identity(st: os.stat_result) -> tuple[int, int] | None:
    """Return (st_dev, st_ino) when both are non-zero ints, else None."""
    dev = getattr(st, "st_dev", 0)
    ino = getattr(st, "st_ino", 0)
    if isinstance(dev, int) and isinstance(ino, int) and dev != 0 and ino != 0:
        return (dev, ino)
    return None


def _read_checked_regular_with_id(
    path: Path,
    *,
    reject_hardlinks: bool = True,
    max_bytes: int = _DEFAULT_MAX_READ_BYTES,
) -> tuple[bytes | None, tuple[int, int] | None, str | None]:
    st, err = _stat_regular_single(path, reject_hardlinks=reject_hardlinks)
    if err is not None or st is None:
        return None, None, err or "UNREADABLE_FILE"
    if st.st_size > max_bytes:
        return None, None, "FILE_TOO_LARGE"
    try:
        data = path.read_bytes()
    except OSError:
        return None, None, "UNREADABLE_FILE"
    return data, _file_identity(st), None


def _read_checked_regular(
    path: Path,
    *,
    reject_hardlinks: bool = True,
    max_bytes: int = _DEFAULT_MAX_READ_BYTES,
) -> tuple[bytes | None, str | None]:
    data, _fid, err = _read_checked_regular_with_id(
        path,
        reject_hardlinks=reject_hardlinks,
        max_bytes=max_bytes,
    )
    return data, err


def resolve_vault_target(
    root_resolved: Path,
    rel_str: str,
    *,
    allowed_zones: frozenset[str] = DEFAULT_GENERAL_READ_ZONES,
    expect_dir: bool = False,
    reject_hardlinks: bool = True,
    allow_missing: bool = False,
) -> tuple[Path | None, str | None, str | None]:
    """Validate and resolve a vault-relative target with pre- and post-resolve checks.

    Returns (resolved_path_or_None, normalized_rel_posix_or_None, reason_or_None).
    """
    rel_path, rel_err = validate_vault_relative_path(rel_str)
    if rel_err is not None or rel_path is None:
        return None, None, rel_err or "PATH_ESCAPE"

    raw_rel_posix = rel_path.as_posix()
    raw_zone = classify_vault_zone(raw_rel_posix)
    if raw_zone not in allowed_zones:
        return None, None, _zone_error(raw_zone)

    cursor = root_resolved
    last_st: os.stat_result | None = None
    for idx, seg in enumerate(rel_path.parts):
        cursor = cursor / seg
        is_last = idx == len(rel_path.parts) - 1
        if is_reparse_or_link(cursor):
            return None, None, "UNSAFE_LINK_DETECTED"
        try:
            st = os.lstat(cursor)
        except FileNotFoundError:
            if is_last and allow_missing:
                last_st = None
                break
            return None, None, "FILE_MISSING"
        except OSError:
            return None, None, "UNREADABLE_FILE"
        if stat.S_ISLNK(st.st_mode):
            return None, None, "UNSAFE_LINK_DETECTED"
        if not is_last:
            if not stat.S_ISDIR(st.st_mode):
                return None, None, "NOT_A_DIRECTORY"
        else:
            last_st = st

    if last_st is None and allow_missing:
        if not is_within_root(root_resolved, cursor):
            return None, None, "PATH_ESCAPE"
        try:
            resolved_parent = cursor.parent.resolve(strict=True)
        except OSError:
            return None, None, "UNREADABLE_FILE"
        if not is_within_root(root_resolved, resolved_parent):
            return None, None, "PATH_ESCAPE"
        parent_link_err = check_no_links_up_to(root_resolved, resolved_parent)
        if parent_link_err is not None:
            return None, None, parent_link_err
        candidate = resolved_parent / cursor.name
        cand_rel = candidate.relative_to(root_resolved).as_posix()
        cand_zone = classify_vault_zone(cand_rel)
        if cand_zone not in allowed_zones:
            return None, None, _zone_error(cand_zone)
        return candidate, cand_rel, None

    if last_st is None:
        return None, None, "FILE_MISSING"
    if expect_dir:
        if not stat.S_ISDIR(last_st.st_mode):
            return None, None, "NOT_A_DIRECTORY"
    else:
        if not stat.S_ISREG(last_st.st_mode):
            return None, None, "UNSAFE_FILE_TYPE"
        if reject_hardlinks and last_st.st_nlink > 1:
            return None, None, "HARDLINK_DETECTED"

    try:
        resolved = cursor.resolve(strict=True)
    except OSError:
        return None, None, "UNREADABLE_FILE"

    if not is_within_root(root_resolved, resolved):
        return None, None, "PATH_ESCAPE"

    resolved_rel = resolved.relative_to(root_resolved).as_posix()
    resolved_zone = classify_vault_zone(resolved_rel)
    if resolved_zone not in allowed_zones:
        return None, None, _zone_error(resolved_zone)

    link_err = check_no_links_up_to(root_resolved, resolved)
    if link_err is not None:
        return None, None, link_err

    st_final, final_err = _stat_regular_single(resolved, reject_hardlinks=reject_hardlinks) if not expect_dir else (last_st, None)
    if not expect_dir and (final_err is not None or st_final is None):
        return None, None, final_err or "UNREADABLE_FILE"

    return resolved, resolved_rel, None


def read_restricted_bytes(
    root_resolved: Path,
    rel_str: str,
    *,
    allowed_zones: frozenset[str] = DEFAULT_GENERAL_READ_ZONES,
    max_bytes: int = _DEFAULT_MAX_READ_BYTES,
) -> tuple[bytes | None, str | None, str | None]:
    """Read raw bytes of a verified vault file within allowed_zones."""
    resolved, norm_rel, err = resolve_vault_target(
        root_resolved,
        rel_str,
        allowed_zones=allowed_zones,
        expect_dir=False,
        reject_hardlinks=True,
    )
    if err is not None or resolved is None or norm_rel is None:
        return None, None, err or "UNREADABLE_FILE"
    raw, read_err = _read_checked_regular(resolved, reject_hardlinks=True, max_bytes=max_bytes)
    if read_err is not None or raw is None:
        return None, None, read_err or "UNREADABLE_FILE"
    return raw, norm_rel, None


def safe_walk_files(
    root_resolved: Path,
    start_rel: str = "",
    *,
    allowed_zones: frozenset[str] = DEFAULT_GENERAL_READ_ZONES,
    max_files: int = _DEFAULT_MAX_WALK_FILES,
) -> tuple[list[tuple[Path, str]] | None, str | None]:
    """Walk vault files safely without following links, pruning disallowed zones."""
    if start_rel:
        start_dir, _norm_start, err = resolve_vault_target(
            root_resolved,
            start_rel,
            allowed_zones=allowed_zones,
            expect_dir=True,
            reject_hardlinks=False,
        )
        if err is not None or start_dir is None:
            return None, err or "INVALID_DIRECTORY"
    else:
        start_dir = root_resolved

    results: list[tuple[Path, str]] = []
    stack: list[Path] = [start_dir]

    while stack:
        current_dir = stack.pop()
        if is_reparse_or_link(current_dir):
            return None, "UNSAFE_LINK_DETECTED"
        try:
            with os.scandir(current_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return None, "UNREADABLE_DIR"

        for entry in entries:
            ep = Path(entry.path)
            if not is_within_root(root_resolved, ep):
                return None, "PATH_ESCAPE"
            rel_posix = ep.relative_to(root_resolved).as_posix()
            zone = classify_vault_zone(rel_posix)
            # Prune disallowed zones BEFORE inspecting contents or descending.
            if zone not in allowed_zones:
                continue

            if is_reparse_or_link(ep):
                return None, "UNSAFE_LINK_DETECTED"
            try:
                st = os.lstat(ep)
            except OSError:
                return None, "UNREADABLE_FILE"
            if stat.S_ISLNK(st.st_mode):
                return None, "UNSAFE_LINK_DETECTED"
            if stat.S_ISDIR(st.st_mode):
                stack.append(ep)
                continue
            if not stat.S_ISREG(st.st_mode):
                return None, "UNSAFE_FILE_TYPE"
            if st.st_nlink > 1:
                return None, "HARDLINK_DETECTED"

            try:
                resolved = ep.resolve(strict=True)
            except OSError:
                return None, "UNREADABLE_FILE"
            if not is_within_root(root_resolved, resolved):
                return None, "PATH_ESCAPE"
            resolved_rel = resolved.relative_to(root_resolved).as_posix()
            if classify_vault_zone(resolved_rel) not in allowed_zones:
                continue
            if len(results) >= max_files:
                return None, "WALK_LIMIT_EXCEEDED"
            results.append((resolved, resolved_rel))

    results.sort(key=lambda item: item[1])
    return results, None


def _remove_quiet(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists() or is_reparse_or_link(path):
            path.unlink()
    except OSError:
        pass


def _write_temp_synced(directory: Path, prefix: str, data: bytes, stage: str) -> tuple[Path | None, str | None]:
    tmp = directory / f".tmp-{prefix}-{uuid.uuid4().hex}.part"
    created = False
    try:
        with tmp.open("xb") as handle:
            created = True
            handle.write(data)
            handle.flush()
            if _fsync_hook is not None:
                _fsync_hook(stage)
            os.fsync(handle.fileno())
        if tmp.read_bytes() != data:
            _remove_quiet(tmp)
            return None, "STAGING_READBACK_MISMATCH"
        return tmp, None
    except FileExistsError:
        return None, "TEMP_FILE_CONFLICT"
    except OSError:
        if created:
            _remove_quiet(tmp)
        return None, "STAGING_FSYNC_FAILED"


def write_new_exclusive(
    target_path: Path,
    data: bytes,
    *,
    temp_prefix: str = "safe",
) -> tuple[bool, str | None]:
    """Create a new regular file exclusively without ever overwriting an existing target."""
    if is_reparse_or_link(target_path):
        return False, "UNSAFE_LINK_DETECTED"
    if target_path.exists():
        return False, "TARGET_ALREADY_EXISTS"
    tmp, err = _write_temp_synced(target_path.parent, temp_prefix, data, "exclusive")
    if err is not None or tmp is None:
        return False, err or "WRITE_FAILED"
    try:
        os.link(tmp, target_path)
    except FileExistsError:
        return False, "TARGET_ALREADY_EXISTS"
    except OSError:
        return False, "EXCLUSIVE_PUBLISH_UNSUPPORTED"
    finally:
        _remove_quiet(tmp)

    st, st_err = _stat_regular_single(target_path, reject_hardlinks=True)
    if st_err is not None or st is None:
        return False, st_err or "PUBLISHED_READBACK_UNVERIFIED"
    try:
        if target_path.read_bytes() != data:
            return False, "PUBLISHED_READBACK_UNVERIFIED"
    except OSError:
        return False, "PUBLISHED_READBACK_UNVERIFIED"
    return True, None


def _is_isolated_external(root_resolved: Path, ext_path: Path) -> bool:
    return not (
        ext_path == root_resolved
        or is_within_root(root_resolved, ext_path)
        or is_within_root(ext_path, root_resolved)
    )


def run_safe_write(
    root_str: str,
    target_rel: str,
    source_str: str,
    backup_dir_str: str,
    *,
    expected_sha256: str | None = None,
    expected_source_sha256: str | None = None,
    apply: bool = False,
) -> tuple[dict[str, object], int]:
    """Safely overwrite one existing non-restricted, non-formal vault file (B05)."""
    for ext_arg in (root_str, source_str, backup_dir_str):
        lex_err = _lexical_external_error(ext_arg)
        if lex_err is not None:
            return _fail(lex_err, state="NOT_WRITTEN")

    rel_path, rel_err = validate_vault_relative_path(target_rel)
    if rel_err is not None or rel_path is None:
        return _fail(rel_err or "PATH_ESCAPE", state="NOT_WRITTEN")

    raw_rel_posix = rel_path.as_posix()
    raw_zone = classify_vault_zone(raw_rel_posix)
    if raw_zone in RESTRICTED_ZONES:
        return _fail(_zone_error(raw_zone), state="NOT_WRITTEN")

    if _is_formal_version_filename(rel_path.name):
        return _fail("FORMAL_VERSION_TARGET_REJECTED", state="NOT_WRITTEN")

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        return _fail(root_err or "INVALID_DIRECTORY", state="NOT_WRITTEN")

    backup_dir, b_err = validate_safe_dir(backup_dir_str)
    if b_err is not None or backup_dir is None:
        return _fail(b_err or "INVALID_BACKUP_DIR", state="NOT_WRITTEN")
    if not _is_isolated_external(root, backup_dir):
        return _fail("UNSAFE_BACKUP_DIR", state="NOT_WRITTEN")

    source_path, s_err = validate_safe_file(source_str, reject_hardlinks=True)
    if s_err is not None or source_path is None:
        return _fail(s_err or "INVALID_SOURCE_FILE", state="NOT_WRITTEN")
    if not _is_isolated_external(root, source_path):
        return _fail("UNSAFE_SOURCE_FILE", state="NOT_WRITTEN")

    target_path, norm_rel, t_err = resolve_vault_target(
        root,
        target_rel,
        allowed_zones=DEFAULT_GENERAL_READ_ZONES,
        expect_dir=False,
        reject_hardlinks=True,
    )
    if t_err is not None or target_path is None or norm_rel is None:
        return _fail(t_err or "INVALID_TARGET", state="NOT_WRITTEN")
    if _is_formal_version_filename(norm_rel.rsplit("/", 1)[-1]):
        return _fail("FORMAL_VERSION_TARGET_REJECTED", state="NOT_WRITTEN")

    original_bytes, orig_read_err = _read_checked_regular(target_path, reject_hardlinks=True)
    if orig_read_err is not None or original_bytes is None:
        return _fail(orig_read_err or "UNREADABLE_FILE", state="NOT_WRITTEN")
    source_bytes, src_read_err = _read_checked_regular(source_path, reject_hardlinks=True)
    if src_read_err is not None or source_bytes is None:
        return _fail(src_read_err or "UNREADABLE_FILE", state="NOT_WRITTEN")

    original_sha = sha256_bytes(original_bytes)
    source_sha = sha256_bytes(source_bytes)

    if not apply:
        return {
            "schema": 1,
            "status": PASS,
            "reason": "PRECHECK_OK",
            "state": "NOT_WRITTEN",
            "target_rel": norm_rel,
            "original_sha256": original_sha,
            "source_sha256": source_sha,
        }, exit_code_for(PASS)

    if expected_sha256 is None:
        return _fail("EXPECTED_SHA256_REQUIRED", state="NOT_WRITTEN")
    norm_expected = expected_sha256.strip().upper()
    if not _SHA256_RE.fullmatch(norm_expected):
        return _fail("INVALID_EXPECTED_SHA256", state="NOT_WRITTEN")
    if norm_expected != original_sha:
        return _fail("EXPECTED_SHA256_MISMATCH", state="NOT_WRITTEN")

    if expected_source_sha256 is None:
        return _fail("EXPECTED_SOURCE_SHA256_REQUIRED", state="NOT_WRITTEN")
    norm_expected_src = expected_source_sha256.strip().upper()
    if not _SHA256_RE.fullmatch(norm_expected_src):
        return _fail("INVALID_EXPECTED_SOURCE_SHA256", state="NOT_WRITTEN")
    if norm_expected_src != source_sha:
        return _fail("EXPECTED_SOURCE_SHA256_MISMATCH", state="NOT_WRITTEN")

    # Step A: Exclusive external backup + readback hash verification.
    backup_name = _backup_name_hook() if _backup_name_hook is not None else f"safe-backup-{uuid.uuid4().hex[:16]}.bak"
    if not _SAFE_FILENAME_RE.fullmatch(backup_name):
        return _fail("INVALID_BACKUP_NAME", state="NOT_WRITTEN")
    backup_path = backup_dir / backup_name
    bak_ok, bak_err = write_new_exclusive(backup_path, original_bytes, temp_prefix="bak")
    if not bak_ok:
        if bak_err == "TARGET_ALREADY_EXISTS":
            return _fail("BACKUP_CONFLICT", state="NOT_WRITTEN")
        return _fail(bak_err or "BACKUP_FAILED", state="NOT_WRITTEN")

    # Step B: Same-directory staging, fsync, and readback verification.
    tmp_stage, stg_err = _write_temp_synced(target_path.parent, "stage", source_bytes, "staging")
    if stg_err is not None or tmp_stage is None:
        return _fail(stg_err or "STAGING_FSYNC_FAILED", state="NOT_WRITTEN", backup_name=backup_name)

    stage_st, stage_st_err = _stat_regular_single(tmp_stage, reject_hardlinks=True)
    if stage_st_err is not None or stage_st is None:
        _remove_quiet(tmp_stage)
        return _fail("STAGING_FSYNC_FAILED", state="NOT_WRITTEN", backup_name=backup_name)
    published_identity = _file_identity(stage_st)

    # Step C: Pre-commit verification of both source and target.
    try:
        if _before_replace_hook is not None:
            _before_replace_hook()
        latest_src, latest_src_err = _read_checked_regular(source_path, reject_hardlinks=True)
        if latest_src_err is not None or latest_src is None or sha256_bytes(latest_src) != source_sha:
            _remove_quiet(tmp_stage)
            return _fail("SOURCE_CHANGED_BEFORE_COMMIT", state="NOT_WRITTEN", backup_name=backup_name)
        latest_tgt, latest_tgt_err = _read_checked_regular(target_path, reject_hardlinks=True)
        if latest_tgt_err is not None or latest_tgt is None or sha256_bytes(latest_tgt) != original_sha:
            _remove_quiet(tmp_stage)
            return _fail("TARGET_CHANGED_BEFORE_COMMIT", state="NOT_WRITTEN", backup_name=backup_name)

        # Step D: Atomic same-directory replacement.
        os.replace(tmp_stage, target_path)
    except OSError:
        _remove_quiet(tmp_stage)
        return _fail("ATOMIC_REPLACE_FAILED", state="NOT_WRITTEN", backup_name=backup_name)

    # Step E: Post-replace first verification read, independent reread, and identity-guarded rollback.
    if _after_replace_before_readback_hook is not None:
        _after_replace_before_readback_hook()

    first_bytes, first_id, first_err = _read_checked_regular_with_id(target_path, reject_hardlinks=True)
    if (
        first_err is None
        and first_bytes == source_bytes
        and published_identity is not None
        and first_id is not None
        and first_id == published_identity
    ):
        return {
            "schema": 1,
            "status": PASS,
            "reason": "APPLIED",
            "state": "WRITTEN_VERIFIED",
            "target_rel": norm_rel,
            "original_sha256": original_sha,
            "new_sha256": source_sha,
            "backup_name": backup_name,
        }, exit_code_for(PASS)

    if first_err is None and first_bytes == source_bytes and (published_identity is None or first_id is None):
        return _fail(
            "POST_WRITE_UNVERIFIED_MANUAL_REQUIRED",
            state="WRITTEN_UNVERIFIED",
            backup_name=backup_name,
        )

    # First verification failed; perform an independent reread to classify ownership before rollback.
    recheck_bytes, recheck_id, recheck_err = _read_checked_regular_with_id(target_path, reject_hardlinks=True)
    if recheck_err is not None or recheck_bytes is None:
        return _fail(
            "POST_WRITE_UNVERIFIED_MANUAL_REQUIRED",
            state="WRITTEN_UNVERIFIED",
            backup_name=backup_name,
        )
    if published_identity is None or recheck_id is None:
        return _fail(
            "POST_WRITE_UNVERIFIED_MANUAL_REQUIRED",
            state="WRITTEN_UNVERIFIED",
            backup_name=backup_name,
        )
    if recheck_id != published_identity or recheck_bytes != source_bytes:
        return _fail(
            "THIRD_PARTY_MODIFIED_CONFLICT",
            state="CONFLICT_PRESERVED",
            backup_name=backup_name,
        )

    # Confirm exclusive backup still holds original bytes before staging rollback.
    bak_bytes, bak_read_err = _read_checked_regular(backup_path, reject_hardlinks=True)
    if bak_read_err is not None or bak_bytes != original_bytes:
        return _fail(
            "ROLLBACK_FAILED_MANUAL_REQUIRED",
            state="WRITTEN_UNVERIFIED",
            backup_name=backup_name,
        )

    tmp_rb, rb_stg_err = _write_temp_synced(target_path.parent, "rollback", original_bytes, "rollback")
    if rb_stg_err is not None or tmp_rb is None:
        return _fail(
            "ROLLBACK_FAILED_MANUAL_REQUIRED",
            state="WRITTEN_UNVERIFIED",
            backup_name=backup_name,
        )

    # Final identity and byte check immediately before rollback os.replace().
    pre_rb_target, _pre_rb_rel, pre_rb_res_err = resolve_vault_target(
        root,
        norm_rel,
        allowed_zones=DEFAULT_GENERAL_READ_ZONES,
        expect_dir=False,
        reject_hardlinks=True,
    )
    if pre_rb_res_err is not None or pre_rb_target is None:
        _remove_quiet(tmp_rb)
        return _fail(
            "ROLLBACK_FAILED_MANUAL_REQUIRED",
            state="WRITTEN_UNVERIFIED",
            backup_name=backup_name,
        )
    pre_rb_bytes, pre_rb_id, pre_rb_read_err = _read_checked_regular_with_id(pre_rb_target, reject_hardlinks=True)
    if pre_rb_read_err is not None or pre_rb_bytes is None:
        _remove_quiet(tmp_rb)
        return _fail(
            "ROLLBACK_FAILED_MANUAL_REQUIRED",
            state="WRITTEN_UNVERIFIED",
            backup_name=backup_name,
        )
    if published_identity is None or pre_rb_id is None:
        _remove_quiet(tmp_rb)
        return _fail(
            "ROLLBACK_FAILED_MANUAL_REQUIRED",
            state="WRITTEN_UNVERIFIED",
            backup_name=backup_name,
        )
    if pre_rb_id != published_identity or pre_rb_bytes != source_bytes:
        _remove_quiet(tmp_rb)
        return _fail(
            "THIRD_PARTY_MODIFIED_CONFLICT",
            state="CONFLICT_PRESERVED",
            backup_name=backup_name,
        )

    try:
        os.replace(tmp_rb, pre_rb_target)
    except OSError:
        _remove_quiet(tmp_rb)
        return _fail(
            "ROLLBACK_FAILED_MANUAL_REQUIRED",
            state="WRITTEN_UNVERIFIED",
            backup_name=backup_name,
        )

    rb_bytes, rb_err = _read_checked_regular(pre_rb_target, reject_hardlinks=True)
    if rb_err is not None or rb_bytes != original_bytes:
        return _fail(
            "ROLLBACK_FAILED_MANUAL_REQUIRED",
            state="WRITTEN_UNVERIFIED",
            backup_name=backup_name,
        )
    return _fail(
        "READBACK_FAILED_ROLLED_BACK",
        state="ROLLED_BACK",
        backup_name=backup_name,
    )
