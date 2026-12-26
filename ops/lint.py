"""Unified read-only daily vault lint with atomic verified JSON reports (P3).

Implements Codex P0 Contract 3 (`ops lint`) plus:
- B02: Zero whole-vault hashing; report_sha256 covers ONLY the canonical report JSON.
- B03: Pure metadata release-chain validator for G1通用发布, 正式发布, and FORMAL_RELEASE
  without reading historical archived file bodies.
- B07: Exact baseline exemption for approved historical link issues; never mutates baseline.
- B08: Temp-card receipt due checker (<=12 receipts/project, zero card body reads).
- B09: Dynamic project registry checks for unregistered entries and equivalent version dupes.
- A08: Frozen project metadata-only checks (zero body reads).
- C02: Multi-layout validation (legacy-public, classic, v2) and ambiguous wikilink WARNs.
- C03: Atomic temp+fsync+readback report verification and wrapper promotion helper.
- C04: Candidate JSON queue state/age checks, Pending metadata aging, V2 inbox stray files.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

from . import (
    DEFAULT_GENERAL_READ_ZONES,
    FAIL,
    NOT_CONFIGURED,
    PASS,
    UNKNOWN,
    WARN,
    __version__,
    aggregate_status,
    classify_vault_zone,
    has_control_chars,
    is_reparse_or_link,
    is_unc_or_device_path,
    is_unsupported_windows_path_form,
    is_within_root,
    strip_link_target,
    validate_safe_dir,
    validate_vault_relative_path,
)
from .doctor import ALLOWED_PACKAGE_SIBLING_LINKS
from .layout import (
    HIDDEN_DIRS,
    LAYOUT_CLASSIC,
    LAYOUT_LEGACY,
    LAYOUT_V2,
    V2_SUBDIRS,
    detect_layout,
)
from .safe_io import read_restricted_bytes

LINT_SCHEMA_VERSION = 1
HELPER_VERSION = __version__

POLICY_WARN_BYTES = 20000
POLICY_FAIL_BYTES = 23500
AGENTS_WARN_LINES = 30
AGENTS_WARN_BYTES = 4096
CURRENT_WARN_LINES = 120
CURRENT_WARN_BYTES = 16384

TEMP_CARD_MAX_RECEIPTS = 12
TEMP_CARD_DUE_DAYS = 30
CANDIDATE_STALE_DAYS = 30
MAX_READ_BYTES = 2 * 1024 * 1024
MAX_RECEIPT_BYTES = 1024 * 1024
MAX_CANDIDATE_JSON_BYTES = 256 * 1024
MAX_BASELINE_BYTES = 2 * 1024 * 1024
MAX_REPORT_BYTES = 8 * 1024 * 1024

_BEIJING_TZ = timezone(timedelta(hours=8))
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]\r\n]*\]\((?:<([^<>\r\n]+)>|([^)\r\n]+))\)")
_WIKILINK_RE = re.compile(r"\[\[([^\]\r\n]+)\]\]")
_EXTERNAL_SCHEME_RE = re.compile(r"^(?:https?|mailto):", re.IGNORECASE)
_VERS_RE = re.compile(r"(?<![A-Za-z0-9])V\d+(?:\.\d+){1,5}(?!\d|\.\d)", re.IGNORECASE)
_ACTIVE_HEAD_RE = re.compile(r"^(?:\*\*现行(?:接力|依据)(?:（[^*\r\n]{1,40}）)?｜|- \*\*现行依据\*\*[：:])")
_BAD_REL_CHARS = re.compile(r"[:*?<>|\\\x00-\x1f\x7f]")

_CANDIDATE_ALLOWED_STATUSES = frozenset({
    "pending",
    "approved",
    "rejected",
    "merged",
    "needs_source",
    "duplicate",
    "archived",
})
_CANDIDATE_NOMINATION_STATUSES = frozenset({"merged", "rejected", "archived"})
_CANDIDATE_COMPAT_STATUSES = frozenset({"approved", "needs_source", "duplicate"})
_BASELINE_ALLOWED_ISSUES = frozenset({"BROKEN_LINK", "AMBIGUOUS_WIKILINK"})

_TEMP_CARD_RECEIPT_TAG = "临时卡回执"
_TEMP_CARD_TAG = "临时卡接替"
_TEMP_CARD_NOTICE_TAG = "临时卡通知"
_TEMP_CARD_KINDS = frozenset({"接替日", "首次核实日"})
_TEMP_CARD_NOTICE_STATES = frozenset({"已送达", "待核", "已失败"})
_TEMP_CARD_DELIVERED = "已送达"
_TEMP_CARD_FAILED = "已失败"


def lint_exit_code(status: str) -> int:
    """Contract 3 lint exit codes: PASS=0, WARN/UNKNOWN=1, FAIL/other=2."""
    if status == PASS:
        return 0
    if status in (WARN, UNKNOWN):
        return 1
    return 2


def compute_report_sha256(payload: dict[str, object]) -> str:
    """Compute SHA-256 over canonical report JSON excluding `report_sha256` (never hashes vault files)."""
    without_sig = {k: v for k, v in payload.items() if k != "report_sha256"}
    canonical = json.dumps(
        without_sig,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest().upper()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_aware_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _parse_iso_date(value: str) -> date | None:
    if not isinstance(value, str) or not _ISO_DATE_RE.fullmatch(value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _version_tuple(token: str) -> tuple[int, ...]:
    return tuple(int(p) for p in token[1:].split("."))


def _is_isolated_external(root_resolved: Path, ext_path: Path) -> bool:
    return not (
        ext_path == root_resolved
        or is_within_root(root_resolved, ext_path)
        or is_within_root(ext_path, root_resolved)
    )


def _lexical_path_error(path_str: str) -> str | None:
    if is_unc_or_device_path(path_str):
        return "UNC_PATH_REJECTED"
    if is_unsupported_windows_path_form(path_str):
        return "UNSUPPORTED_PATH_FORM"
    return None


def _strip_inline_code(text: str) -> str:
    out: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] != "`":
            out.append(text[i])
            i += 1
            continue
        j = i
        while j < n and text[j] == "`":
            j += 1
        tick_len = j - i
        k = j
        found_end: int | None = None
        while k < n:
            if text[k] != "`":
                k += 1
                continue
            m = k
            while m < n and text[m] == "`":
                m += 1
            if m - k == tick_len:
                found_end = m
                break
            k = m
        if found_end is not None:
            out.append(" ")
            i = found_end
        else:
            out.append(text[i:j])
            i = j
    return "".join(out)


def _iter_non_fence_lines(text: str):
    """Yield `(line_no_1based, raw_line)` skipping CommonMark §4.5 fenced code blocks."""
    active_fence: tuple[str, int] | None = None
    for idx, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.strip()
        if active_fence is not None:
            fc, fl = active_fence
            if re.match(rf"^{re.escape(fc)}{{{fl},}}\s*$", stripped):
                active_fence = None
            continue
        m_fence = _FENCE_OPEN_RE.match(stripped)
        if m_fence:
            marker, info = m_fence.group(1), m_fence.group(2)
            if marker[0] != "`" or "`" not in info:
                active_fence = (marker[0], len(marker))
                continue
        yield idx, raw_line


def _stat_meta(path: Path) -> tuple[os.stat_result | None, str | None]:
    """Check link/reparse status and lstat WITHOUT opening or reading file bytes."""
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
    return st, None


def _check_chain_links_and_stat(root_resolved: Path, rel_posix: str) -> tuple[os.stat_result | None, str | None]:
    parts = [p for p in rel_posix.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None, "PATH_ESCAPE"
    cursor = root_resolved
    st: os.stat_result | None = None
    for part in parts:
        cursor = cursor / part
        st, err = _stat_meta(cursor)
        if err is not None:
            return None, err
    if st is None:
        return None, "FILE_MISSING"
    return st, None


FULL_LINT_CHECK_IDS: tuple[str, ...] = (
    "core.entries",
    "inbox.candidates",
    "layout.structure",
    "projects.current",
    "projects.links",
    "projects.registry",
    "releases.chain",
    "temp_cards.due",
)
EARLY_STOP_CHECK_ID_SETS: tuple[tuple[str, ...], ...] = (
    ("layout.structure",),
    ("core.entries", "layout.structure"),
)
_VALID_CHECK_STATUSES = frozenset({PASS, WARN, FAIL, UNKNOWN, NOT_CONFIGURED})
_VALID_REPORT_LAYOUTS = frozenset({LAYOUT_LEGACY, LAYOUT_CLASSIC, LAYOUT_V2})


def _reject_non_finite(_token: str) -> None:
    raise ValueError("NON_FINITE_JSON")


def _file_identity(st: os.stat_result | None) -> tuple[int, int] | None:
    if st is None:
        return None
    dev = getattr(st, "st_dev", None)
    ino = getattr(st, "st_ino", None)
    if dev is None or ino is None or (dev == 0 and ino == 0):
        return None
    return (int(dev), int(ino))


def _paths_collide(a: Path, b: Path) -> bool:
    if os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(os.path.normpath(str(b))):
        return True
    try:
        if a.exists() and b.exists():
            return os.path.samefile(a, b)
    except OSError:
        return True
    return False


def _matches_written(
    target_path: Path,
    written_bytes: bytes,
    written_fid: tuple[int, int] | None,
) -> bool:
    try:
        cur_st = os.lstat(target_path)
    except OSError:
        return False
    if written_fid is None or _file_identity(cur_st) != written_fid:
        return False
    try:
        return target_path.read_bytes() == written_bytes
    except OSError:
        return False


def _conditional_rollback_file(
    target_path: Path,
    *,
    written_bytes: bytes,
    written_fid: tuple[int, int] | None,
    prev_bytes: bytes | None,
    prev_sha: str | None,
) -> tuple[bool, bool, bool]:
    """Roll back `target_path` ONLY if it still matches what we wrote before AND after staging.

    Returns `(previous_preserved, rolled_back, third_party_modified)`.
    """
    if not _matches_written(target_path, written_bytes, written_fid):
        return False, False, True

    if prev_bytes is None:
        if not _matches_written(target_path, written_bytes, written_fid):
            return False, False, True
        try:
            target_path.unlink()
            return (not target_path.exists()), True, False
        except OSError:
            return False, False, False

    tmp_rb = target_path.parent / f".tmp-rollback-{uuid.uuid4().hex}.part"
    try:
        with tmp_rb.open("xb") as handle:
            handle.write(prev_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        if tmp_rb.read_bytes() != prev_bytes:
            _unlink_quiet(tmp_rb)
            return False, False, False
        # Re-verify target identity & bytes RIGHT BEFORE replacing so late third-party edits survive.
        if not _matches_written(target_path, written_bytes, written_fid):
            _unlink_quiet(tmp_rb)
            return False, False, True
        os.replace(tmp_rb, target_path)
        rb_bytes = target_path.read_bytes()
        rb_sha = hashlib.sha256(rb_bytes).hexdigest().upper()
        ok = rb_bytes == prev_bytes and (prev_sha is None or rb_sha == prev_sha)
        return ok, ok, False
    except OSError:
        _unlink_quiet(tmp_rb)
        return False, False, False


def _validate_external_file_target(root_resolved: Path | None, out_str: str) -> tuple[Path | None, str | None]:
    if root_resolved is None:
        return None, "INVALID_DIRECTORY"
    if not isinstance(out_str, str) or not out_str.strip() or has_control_chars(out_str):
        return None, "INVALID_OUTPUT_PATH"
    lex = _lexical_path_error(out_str)
    if lex is not None:
        return None, lex
    raw = Path(out_str)
    if not raw.name or raw.name in (".", ".."):
        return None, "INVALID_OUTPUT_PATH"
    parent, p_err = validate_safe_dir(str(raw.parent))
    if p_err is not None or parent is None:
        return None, p_err or "INVALID_OUTPUT_PATH"
    target = parent / raw.name
    if not _is_isolated_external(root_resolved, target):
        return None, "UNSAFE_OUTPUT_PATH"
    if is_reparse_or_link(target):
        return None, "UNSAFE_LINK_DETECTED"
    if target.exists():
        try:
            st = os.lstat(target)
        except OSError:
            return None, "UNREADABLE_OUTPUT_PATH"
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            return None, "UNSAFE_OUTPUT_TARGET"
    return target, None


def _count_statuses(checks: list[dict[str, object]]) -> dict[str, int]:
    counts = {"warn_count": 0, "fail_count": 0, "unknown_count": 0, "not_configured_count": 0}
    for chk in checks:
        st = chk.get("status")
        if st == WARN:
            counts["warn_count"] += 1
        elif st == FAIL:
            counts["fail_count"] += 1
        elif st == UNKNOWN:
            counts["unknown_count"] += 1
        elif st == NOT_CONFIGURED:
            counts["not_configured_count"] += 1
    return counts


def verify_lint_report(
    report_path: Path,
    *,
    expected_run_id: str,
    expected_helper_version: str = HELPER_VERSION,
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
    expected_exit_code: int | None = None,
    expected_sha256: str | None = None,
) -> tuple[dict[str, object] | None, str | None]:
    """Read back and strictly verify a lint JSON report (C03/R3)."""
    st, err = _stat_meta(report_path)
    if err is not None or st is None:
        return None, err or "REPORT_MISSING"
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None, "UNSAFE_REPORT_FILE"
    if st.st_size <= 0 or st.st_size > MAX_REPORT_BYTES:
        return None, "REPORT_SIZE_INVALID"
    try:
        raw = report_path.read_bytes()
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_non_finite)
    except (OSError, ValueError, UnicodeDecodeError):
        return None, "REPORT_CORRUPT"
    if not isinstance(data, dict):
        return None, "REPORT_SCHEMA_INVALID"

    required_keys = {
        "schema_version",
        "run_id",
        "helper_version",
        "checked_at",
        "layout",
        "status",
        "exit_code",
        "warn_count",
        "fail_count",
        "unknown_count",
        "checks",
        "report_sha256",
    }
    if not required_keys.issubset(data.keys()):
        return None, "REPORT_SCHEMA_INVALID"
    if type(data["schema_version"]) is not int or data["schema_version"] != LINT_SCHEMA_VERSION:
        return None, "REPORT_SCHEMA_VERSION_MISMATCH"
    if not isinstance(data["helper_version"], str) or data["helper_version"] != expected_helper_version:
        return None, "REPORT_HELPER_VERSION_DRIFT"
    if not isinstance(data["run_id"], str) or data["run_id"] != expected_run_id:
        return None, "REPORT_RUN_ID_MISMATCH"

    checked_dt = _parse_aware_utc(data["checked_at"])
    if checked_dt is None:
        return None, "REPORT_TIMESTAMP_INVALID"
    if started_at is not None and checked_dt < started_at.astimezone(timezone.utc):
        return None, "REPORT_TIMESTAMP_STALE"
    if completed_at is not None and checked_dt > completed_at.astimezone(timezone.utc):
        return None, "REPORT_TIMESTAMP_FUTURE"

    checks = data["checks"]
    if not isinstance(checks, list) or not checks:
        return None, "REPORT_CHECKS_INVALID"
    ids: list[str] = []
    for c in checks:
        if not isinstance(c, dict):
            return None, "REPORT_CHECKS_INVALID"
        cid = c.get("id")
        cst = c.get("status")
        creason = c.get("reason")
        ccounts = c.get("counts")
        if (
            not isinstance(cid, str)
            or not cid
            or not isinstance(cst, str)
            or cst not in _VALID_CHECK_STATUSES
            or not isinstance(creason, str)
            or not creason
            or not isinstance(ccounts, dict)
        ):
            return None, "REPORT_CHECKS_INVALID"
        if cid not in FULL_LINT_CHECK_IDS:
            return None, "REPORT_CHECKS_UNKNOWN_ID"
        ids.append(cid)
    if len(ids) != len(set(ids)):
        return None, "REPORT_CHECKS_DUPLICATE_ID"
    if ids != sorted(ids):
        return None, "REPORT_CHECKS_OUT_OF_ORDER"

    expected_counts = _count_statuses(checks)
    for k in ("warn_count", "fail_count", "unknown_count"):
        if type(data[k]) is not int or data[k] != expected_counts[k]:
            return None, "REPORT_COUNT_MISMATCH"
    if "not_configured_count" in data:
        if type(data["not_configured_count"]) is not int or data["not_configured_count"] != expected_counts["not_configured_count"]:
            return None, "REPORT_COUNT_MISMATCH"

    exp_status = aggregate_status(checks)
    if not isinstance(data["status"], str) or data["status"] != exp_status:
        return None, "REPORT_STATUS_MISMATCH"

    id_tuple = tuple(ids)
    is_full = id_tuple == FULL_LINT_CHECK_IDS
    is_early_stop = id_tuple in EARLY_STOP_CHECK_ID_SETS and exp_status in (FAIL, UNKNOWN)
    if not is_full and not is_early_stop:
        return None, "REPORT_CHECKS_INCOMPLETE_OR_UNKNOWN"

    rep_layout = data["layout"]
    if exp_status in (PASS, WARN):
        if not isinstance(rep_layout, str) or rep_layout not in _VALID_REPORT_LAYOUTS:
            return None, "REPORT_LAYOUT_INVALID"
    elif rep_layout is not None and (not isinstance(rep_layout, str) or rep_layout not in _VALID_REPORT_LAYOUTS):
        return None, "REPORT_LAYOUT_INVALID"

    exp_code = lint_exit_code(exp_status)
    if type(data["exit_code"]) is not int or data["exit_code"] != exp_code:
        return None, "REPORT_EXIT_CODE_MISMATCH"
    if expected_exit_code is not None and (type(expected_exit_code) is not int or expected_exit_code != exp_code):
        return None, "REPORT_EXIT_CODE_MISMATCH"

    sig = data.get("report_sha256")
    if not isinstance(sig, str) or not re.fullmatch(r"[0-9A-F]{64}", sig):
        return None, "REPORT_SHA256_INVALID"
    recomputed = compute_report_sha256(data)
    if sig != recomputed:
        return None, "REPORT_SHA256_MISMATCH"
    if expected_sha256 is not None and sig != expected_sha256.upper():
        return None, "REPORT_SHA256_MISMATCH"
    return data, None


def _unlink_quiet(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists() or is_reparse_or_link(path):
            path.unlink()
    except OSError:
        pass


def _publish_verified_report(
    out_path: Path,
    payload: dict[str, object],
    *,
    started_at: datetime,
) -> tuple[bool, str | None, dict[str, bool]]:
    """Write report to temp file, fsync, verify readback, atomically replace, re-verify, and conditionally roll back."""
    raw = (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    if len(raw) > MAX_REPORT_BYTES:
        return False, "REPORT_TOO_LARGE", {"previous_preserved": True, "rolled_back": False, "third_party_modified": False}

    prev_bytes: bytes | None = None
    prev_sha: str | None = None
    if out_path.exists():
        st_prev, err_prev = _stat_meta(out_path)
        if err_prev is not None or st_prev is None or not stat.S_ISREG(st_prev.st_mode) or st_prev.st_nlink != 1:
            return False, "UNSAFE_OUTPUT_TARGET", {"previous_preserved": True, "rolled_back": False, "third_party_modified": False}
        try:
            prev_bytes = out_path.read_bytes()
            prev_sha = hashlib.sha256(prev_bytes).hexdigest().upper()
        except OSError:
            return False, "UNREADABLE_OUTPUT_PATH", {"previous_preserved": True, "rolled_back": False, "third_party_modified": False}

    tmp_path = out_path.parent / f".tmp-lint-{uuid.uuid4().hex}.part"
    try:
        with tmp_path.open("xb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError:
        return False, "TEMP_FILE_CONFLICT", {"previous_preserved": True, "rolled_back": False, "third_party_modified": False}
    except OSError:
        _unlink_quiet(tmp_path)
        return False, "REPORT_WRITE_FAILED", {"previous_preserved": True, "rolled_back": False, "third_party_modified": False}

    completed_at = _utc_now()
    if completed_at < started_at:
        completed_at = started_at
    _ver, v_err = verify_lint_report(
        tmp_path,
        expected_run_id=str(payload["run_id"]),
        expected_helper_version=str(payload["helper_version"]),
        started_at=started_at,
        completed_at=completed_at,
        expected_exit_code=int(payload["exit_code"]),  # type: ignore[arg-type]
        expected_sha256=str(payload["report_sha256"]),
    )
    if v_err is not None:
        _unlink_quiet(tmp_path)
        return False, v_err, {"previous_preserved": True, "rolled_back": False, "third_party_modified": False}

    try:
        tmp_st = os.lstat(tmp_path)
        written_fid = _file_identity(tmp_st)
        os.replace(tmp_path, out_path)
    except OSError:
        _unlink_quiet(tmp_path)
        return False, "REPORT_REPLACE_FAILED", {"previous_preserved": True, "rolled_back": False, "third_party_modified": False}

    _rb, rb_err = verify_lint_report(
        out_path,
        expected_run_id=str(payload["run_id"]),
        expected_helper_version=str(payload["helper_version"]),
        started_at=started_at,
        completed_at=_utc_now(),
        expected_exit_code=int(payload["exit_code"]),  # type: ignore[arg-type]
        expected_sha256=str(payload["report_sha256"]),
    )
    if rb_err is not None:
        prev_pres, rolled, tp_mod = _conditional_rollback_file(
            out_path,
            written_bytes=raw,
            written_fid=written_fid,
            prev_bytes=prev_bytes,
            prev_sha=prev_sha,
        )
        return (
            False,
            "PUBLISHED_READBACK_UNVERIFIED",
            {"previous_preserved": prev_pres, "rolled_back": rolled, "third_party_modified": tp_mod},
        )
    return True, None, {"previous_preserved": False, "rolled_back": False, "third_party_modified": False}


def _atomic_write_json(
    path: Path,
    data_obj: dict[str, object],
) -> tuple[bool, str | None, bool, bytes, tuple[int, int] | None]:
    """Atomically write JSON with fsync and readback verification.

    Returns `(ok, err_code, replaced, written_bytes, written_fid)`.
    """
    raw = (json.dumps(data_obj, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    tmp_path = path.parent / f".tmp-receipt-{uuid.uuid4().hex}.part"
    replaced = False
    written_fid: tuple[int, int] | None = None
    try:
        with tmp_path.open("xb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        if tmp_path.read_bytes() != raw:
            _unlink_quiet(tmp_path)
            return False, "RECEIPT_TEMP_READBACK_FAILED", False, raw, None
        written_fid = _file_identity(os.lstat(tmp_path))
        os.replace(tmp_path, path)
        replaced = True
        if path.read_bytes() != raw:
            return False, "RECEIPT_POST_REPLACE_READBACK_FAILED", True, raw, written_fid
        return True, None, True, raw, written_fid
    except OSError:
        if not replaced:
            _unlink_quiet(tmp_path)
            return False, "RECEIPT_WRITE_FAILED", False, raw, None
        return False, "RECEIPT_POST_REPLACE_READBACK_FAILED", True, raw, written_fid


def _load_existing_receipt(receipt_path: Path) -> tuple[dict[str, object] | None, str | None]:
    st, err = _stat_meta(receipt_path)
    if err == "FILE_MISSING":
        return None, None
    if err is not None or st is None or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None, "EXISTING_RECEIPT_INVALID"
    if st.st_size <= 0 or st.st_size > MAX_REPORT_BYTES:
        return None, "EXISTING_RECEIPT_INVALID"
    try:
        parsed = json.loads(receipt_path.read_bytes().decode("utf-8"), parse_constant=_reject_non_finite)
    except (OSError, ValueError, UnicodeDecodeError):
        return None, "EXISTING_RECEIPT_INVALID"
    if not isinstance(parsed, dict) or not isinstance(parsed.get("latest"), dict):
        return None, "EXISTING_RECEIPT_INVALID"
    last_pass = parsed.get("last_pass")
    if last_pass is not None and not isinstance(last_pass, dict):
        return None, "EXISTING_RECEIPT_INVALID"
    return parsed, None


def promote_lint_report(
    staged_report_path: Path,
    active_report_path: Path,
    receipt_path: Path,
    *,
    expected_run_id: str,
    expected_exit_code: int,
    started_at: datetime,
    completed_at: datetime,
    expected_helper_version: str = HELPER_VERSION,
    previous_receipt: dict[str, object] | None = None,
) -> tuple[dict[str, object], int]:
    """Verify a staged lint report after exit, promote it atomically with rollback, and bind main receipt (R3)."""
    if not isinstance(expected_run_id, str) or not _RUN_ID_RE.fullmatch(expected_run_id):
        return {"schema": 1, "status": FAIL, "reason": "INVALID_RUN_ID", "promoted": False, "previous_preserved": True}, 2

    if (
        _paths_collide(staged_report_path, active_report_path)
        or _paths_collide(staged_report_path, receipt_path)
        or _paths_collide(active_report_path, receipt_path)
    ):
        return {
            "schema": 1,
            "status": FAIL,
            "reason": "PROMOTE_PATH_CONFLICT",
            "promoted": False,
            "previous_preserved": True,
        }, 2

    for p in (staged_report_path, active_report_path, receipt_path):
        parent_ok, p_err = validate_safe_dir(str(p.parent))
        if p_err is not None or parent_ok is None or is_reparse_or_link(p):
            return {
                "schema": 1,
                "status": FAIL,
                "reason": p_err or "UNSAFE_LINK_DETECTED",
                "promoted": False,
                "previous_preserved": True,
            }, 2

    # Half-pair prior state cannot prove same-run identity/digest; refuse cleanly without touching disk.
    active_exists = active_report_path.exists()
    receipt_exists = receipt_path.exists()
    if active_exists != receipt_exists:
        return {
            "schema": 1,
            "status": UNKNOWN,
            "reason": "INCOMPLETE_PREVIOUS_PAIR",
            "promoted": False,
            "previous_preserved": False,
            "previous_pair_complete": False,
            "files_unchanged": True,
            "rolled_back": False,
        }, 1

    effective_prev = previous_receipt
    if effective_prev is None:
        disk_prev, dp_err = _load_existing_receipt(receipt_path)
        if dp_err is not None:
            return {
                "schema": 1,
                "status": UNKNOWN,
                "reason": dp_err,
                "promoted": False,
                "previous_preserved": True,
            }, 1
        effective_prev = disk_prev

    if isinstance(effective_prev, dict):
        prev_latest = effective_prev.get("latest")
        if isinstance(prev_latest, dict) and prev_latest.get("run_id") == expected_run_id:
            return {
                "schema": 1,
                "status": FAIL,
                "reason": "DUPLICATE_RUN_ID",
                "promoted": False,
                "previous_preserved": True,
            }, 2

    verified, v_err = verify_lint_report(
        staged_report_path,
        expected_run_id=expected_run_id,
        expected_helper_version=expected_helper_version,
        started_at=started_at,
        completed_at=completed_at,
        expected_exit_code=expected_exit_code,
    )
    if v_err is not None or verified is None:
        return {
            "schema": 1,
            "status": UNKNOWN,
            "reason": v_err or "REPORT_INVALID",
            "promoted": False,
            "previous_preserved": True,
        }, 1

    prev_receipt_bytes: bytes | None = None
    prev_receipt_sha: str | None = None
    if receipt_path.exists():
        pr_st, pr_err = _stat_meta(receipt_path)
        if pr_err is not None or pr_st is None or not stat.S_ISREG(pr_st.st_mode) or pr_st.st_nlink != 1:
            return {
                "schema": 1,
                "status": UNKNOWN,
                "reason": "EXISTING_RECEIPT_INVALID",
                "promoted": False,
                "previous_preserved": True,
            }, 1
        try:
            prev_receipt_bytes = receipt_path.read_bytes()
            prev_receipt_sha = hashlib.sha256(prev_receipt_bytes).hexdigest().upper()
        except OSError:
            return {
                "schema": 1,
                "status": UNKNOWN,
                "reason": "EXISTING_RECEIPT_INVALID",
                "promoted": False,
                "previous_preserved": True,
            }, 1

    prev_active_bytes: bytes | None = None
    prev_active_sha: str | None = None
    if active_report_path.exists():
        pa_st, pa_err = _stat_meta(active_report_path)
        if pa_err is not None or pa_st is None or not stat.S_ISREG(pa_st.st_mode) or pa_st.st_nlink != 1:
            return {
                "schema": 1,
                "status": UNKNOWN,
                "reason": "UNSAFE_ACTIVE_REPORT",
                "promoted": False,
                "previous_preserved": True,
            }, 1
        try:
            prev_active_bytes = active_report_path.read_bytes()
            prev_active_sha = hashlib.sha256(prev_active_bytes).hexdigest().upper()
        except OSError:
            return {
                "schema": 1,
                "status": UNKNOWN,
                "reason": "ACTIVE_REPORT_UNREADABLE",
                "promoted": False,
                "previous_preserved": True,
            }, 1

    try:
        raw = staged_report_path.read_bytes()
    except OSError:
        return {
            "schema": 1,
            "status": UNKNOWN,
            "reason": "STAGED_REPORT_UNREADABLE",
            "promoted": False,
            "previous_preserved": True,
        }, 1

    tmp_active = active_report_path.parent / f".tmp-promote-{uuid.uuid4().hex}.part"
    try:
        with tmp_active.open("xb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        if tmp_active.read_bytes() != raw:
            _unlink_quiet(tmp_active)
            return {
                "schema": 1,
                "status": UNKNOWN,
                "reason": "PROMOTE_READBACK_MISMATCH",
                "promoted": False,
                "previous_preserved": True,
            }, 1
        written_fid = _file_identity(os.lstat(tmp_active))
        os.replace(tmp_active, active_report_path)
    except OSError:
        _unlink_quiet(tmp_active)
        return {
            "schema": 1,
            "status": UNKNOWN,
            "reason": "PROMOTE_FAILED",
            "promoted": False,
            "previous_preserved": True,
        }, 1

    rb, rb_err = verify_lint_report(
        active_report_path,
        expected_run_id=expected_run_id,
        expected_helper_version=expected_helper_version,
        started_at=started_at,
        completed_at=completed_at,
        expected_exit_code=expected_exit_code,
        expected_sha256=str(verified["report_sha256"]),
    )
    if rb_err is not None or rb is None:
        prev_pres, rolled, tp_mod = _conditional_rollback_file(
            active_report_path,
            written_bytes=raw,
            written_fid=written_fid,
            prev_bytes=prev_active_bytes,
            prev_sha=prev_active_sha,
        )
        return {
            "schema": 1,
            "status": UNKNOWN,
            "reason": "PROMOTED_READBACK_UNVERIFIED",
            "promoted": False,
            "previous_preserved": prev_pres,
            "rolled_back": rolled,
            "third_party_modified": tp_mod,
        }, 1

    prev_last_pass = None
    if isinstance(effective_prev, dict) and isinstance(effective_prev.get("last_pass"), dict):
        prev_last_pass = dict(effective_prev["last_pass"])

    entry = {
        "run_id": rb["run_id"],
        "status": rb["status"],
        "exit_code": rb["exit_code"],
        "checked_at": rb["checked_at"],
        "report_sha256": rb["report_sha256"],
        "helper_version": rb["helper_version"],
    }
    receipt: dict[str, object] = {
        "schema_version": 1,
        "runId": rb["run_id"],
        "lintRunId": rb["run_id"],
        "report_sha256": rb["report_sha256"],
        "latest": entry,
        "last_pass": entry if rb["status"] == PASS else prev_last_pass,
    }
    r_ok, r_err, rec_replaced, rec_raw, rec_fid = _atomic_write_json(receipt_path, receipt)
    if not r_ok:
        rec_tp = False
        if rec_replaced:
            _rec_pres, _rec_rb, rec_tp = _conditional_rollback_file(
                receipt_path,
                written_bytes=rec_raw,
                written_fid=rec_fid,
                prev_bytes=prev_receipt_bytes,
                prev_sha=prev_receipt_sha,
            )
        _act_pres, _act_rb, act_tp = _conditional_rollback_file(
            active_report_path,
            written_bytes=raw,
            written_fid=written_fid,
            prev_bytes=prev_active_bytes,
            prev_sha=prev_active_sha,
        )
        # Verify BOTH files on disk match prior COMPLETE paired state before claiming previous_preserved=True.
        pair_preserved = False
        try:
            if prev_active_bytes is None and prev_receipt_bytes is None:
                pair_preserved = (not active_report_path.exists()) and (not receipt_path.exists())
            elif prev_active_bytes is not None and prev_receipt_bytes is not None:
                cur_a = active_report_path.read_bytes()
                cur_r = receipt_path.read_bytes()
                if cur_a == prev_active_bytes and cur_r == prev_receipt_bytes:
                    a_obj = json.loads(cur_a.decode("utf-8"))
                    r_obj = json.loads(cur_r.decode("utf-8"))
                    pair_preserved = (
                        isinstance(a_obj, dict)
                        and isinstance(r_obj, dict)
                        and r_obj.get("runId") == a_obj.get("run_id")
                        and r_obj.get("report_sha256") == a_obj.get("report_sha256")
                    )
        except (OSError, ValueError, UnicodeDecodeError):
            pair_preserved = False
        return {
            "schema": 1,
            "status": UNKNOWN,
            "reason": r_err or "RECEIPT_WRITE_FAILED",
            "promoted": False,
            "previous_preserved": pair_preserved,
            "rolled_back": pair_preserved,
            "third_party_modified": bool(act_tp or rec_tp),
        }, 1
    return receipt, lint_exit_code(str(rb["status"]))


def _load_baseline(
    baseline_str: str | None,
    root_resolved: Path | None = None,
) -> tuple[dict[tuple[str, str, str], dict[str, object]] | None, str | None, str | None]:
    """Load optional external B07 baseline JSON. Never opens files inside the vault."""
    if baseline_str is None:
        return None, None, None
    b_path = Path(baseline_str)
    if not b_path.name or b_path.name in (".", "..") or has_control_chars(baseline_str):
        return None, FAIL, "INVALID_BASELINE_FILE"
    lex = _lexical_path_error(baseline_str)
    if lex is not None:
        return None, FAIL, lex
    parent, p_err = validate_safe_dir(str(b_path.parent))
    if p_err == "PATH_NOT_FOUND":
        if root_resolved is not None and not _is_isolated_external(root_resolved, Path(os.path.normpath(str(b_path)))):
            return None, FAIL, "UNSAFE_BASELINE_PATH"
        return None, WARN, "BASELINE_FILE_MISSING"
    if p_err is not None or parent is None:
        return None, FAIL if p_err in ("UNSAFE_LINK_DETECTED", "UNC_PATH_REJECTED", "UNSUPPORTED_PATH_FORM") else UNKNOWN, p_err or "BASELINE_UNREADABLE"
    target = parent / b_path.name
    if root_resolved is not None and not _is_isolated_external(root_resolved, target):
        return None, FAIL, "UNSAFE_BASELINE_PATH"
    st, st_err = _stat_meta(target)
    if st_err == "FILE_MISSING":
        return None, WARN, "BASELINE_FILE_MISSING"
    if st_err == "UNSAFE_LINK_DETECTED":
        return None, FAIL, "UNSAFE_LINK_DETECTED"
    if st_err is not None or st is None:
        return None, UNKNOWN, "BASELINE_UNREADABLE"
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > MAX_BASELINE_BYTES:
        return None, FAIL, "INVALID_BASELINE_FILE"
    try:
        parsed = json.loads(target.read_bytes().decode("utf-8-sig"), parse_constant=_reject_non_finite)
    except (OSError, UnicodeDecodeError):
        return None, UNKNOWN, "BASELINE_UNREADABLE"
    except ValueError:
        return None, FAIL, "INVALID_BASELINE_FILE"
    if not isinstance(parsed, dict) or not isinstance(parsed.get("entries"), list):
        return None, FAIL, "INVALID_BASELINE_FILE"

    entries: dict[tuple[str, str, str], dict[str, object]] = {}
    for item in parsed["entries"]:
        if not isinstance(item, dict):
            return None, FAIL, "INVALID_BASELINE_FILE"
        src = item.get("source")
        tgt = item.get("target")
        issue_type = item.get("issue_type")
        approved_by = item.get("approved_by")
        if (
            not isinstance(src, str)
            or not src.strip()
            or not isinstance(tgt, str)
            or not tgt.strip()
            or not isinstance(issue_type, str)
            or issue_type not in _BASELINE_ALLOWED_ISSUES
            or not isinstance(approved_by, str)
            or not approved_by.strip()
        ):
            return None, FAIL, "INVALID_BASELINE_FILE"
        _, s_err = validate_vault_relative_path(src)
        if s_err is not None:
            return None, FAIL, "INVALID_BASELINE_FILE"
        if has_control_chars(tgt) or "\\" in tgt or ":" in tgt or ".." in tgt.split("/") or tgt.startswith("/"):
            return None, FAIL, "INVALID_BASELINE_FILE"
        key = (src, tgt, issue_type)
        if key in entries:
            return None, FAIL, "INVALID_BASELINE_FILE"
        entries[key] = item
    return entries, None, None


def _is_external_or_anchor(raw_target: str) -> bool:
    t = raw_target.strip()
    if t.startswith("<") and t.endswith(">"):
        t = t[1:-1].strip()
    if not t or t.startswith("#"):
        return True
    return bool(_EXTERNAL_SCHEME_RE.match(t))


def _extract_links_and_wikilinks(text: str) -> tuple[list[str], list[str]]:
    md_links: list[str] = []
    wikilinks: list[str] = []
    for _ln, raw_line in _iter_non_fence_lines(text):
        clean = _strip_inline_code(raw_line)
        for angle, plain in _MD_LINK_RE.findall(clean):
            raw = (angle if angle else plain).strip()
            if raw:
                md_links.append(raw)
        for raw_w in _WIKILINK_RE.findall(clean):
            cleaned = raw_w.strip()
            if cleaned:
                wikilinks.append(cleaned)
    return md_links, wikilinks


def _normalize_rel_posix(raw_rel: str) -> str:
    return "/".join(p for p in raw_rel.split("/") if p and p != ".")


def _has_decisions_exception(exceptions: list[object]) -> bool:
    for exc in exceptions:
        low = str(exc).casefold()
        if "decisions" in low or "决策" in str(exc):
            return True
    return False


def _scan_dir_for_equiv_versions(
    root_resolved: Path,
    dir_rel: str,
) -> tuple[list[dict[str, object]], int, int]:
    """Metadata-only scan for duplicate equivalent version filenames; reports unsafe/unreadable branches."""
    dupes: list[dict[str, object]] = []
    unsafe_count = 0
    unreadable_count = 0
    dir_st, dir_err = _check_chain_links_and_stat(root_resolved, dir_rel)
    if dir_err == "UNSAFE_LINK_DETECTED":
        return dupes, 1, 0
    if dir_err is not None or dir_st is None or not stat.S_ISDIR(dir_st.st_mode):
        return dupes, 0, 1
    dir_abs = root_resolved.joinpath(*dir_rel.split("/"))
    try:
        entries = list(os.scandir(dir_abs))
    except OSError:
        return dupes, 0, 1
    fam_counts: dict[tuple[str, tuple[int, ...]], list[str]] = defaultdict(list)
    for entry in entries:
        if entry.name in HIDDEN_DIRS:
            continue
        ep = Path(entry.path)
        st, err = _stat_meta(ep)
        if err == "UNSAFE_LINK_DETECTED":
            unsafe_count += 1
            continue
        if err is not None or st is None:
            unreadable_count += 1
            continue
        if stat.S_ISDIR(st.st_mode):
            sub_d, sub_u, sub_unr = _scan_dir_for_equiv_versions(root_resolved, f"{dir_rel}/{entry.name}")
            dupes.extend(sub_d)
            unsafe_count += sub_u
            unreadable_count += sub_unr
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size <= 0:
            continue
        matches = list(_VERS_RE.finditer(entry.name))
        if len(matches) != 1:
            continue
        fam = _VERS_RE.sub("{version}", entry.name).casefold()
        ver = _version_tuple(matches[0].group(0))
        fam_counts[(fam, ver)].append(entry.name)
    for (fam, ver), names in sorted(fam_counts.items()):
        if len(names) > 1:
            dupes.append({"family": fam, "version": ".".join(map(str, ver)), "count": len(names)})
    return dupes, unsafe_count, unreadable_count


def _build_active_wiki_index(
    root_resolved: Path,
    active_projects: list[dict[str, object]],
) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, str], set[str], int, int]:
    """Metadata-only filename index across active projects; tracks unsafe hardlinks/links and unreadable dirs."""
    by_stem: dict[str, list[str]] = defaultdict(list)
    by_name: dict[str, list[str]] = defaultdict(list)
    by_rel: dict[str, str] = {}
    unsafe_keys: set[str] = set()
    unsafe_dirs = 0
    unreadable_dirs = 0

    def _register(rel_posix: str) -> None:
        norm = _normalize_rel_posix(rel_posix)
        low = norm.casefold()
        if low in by_rel:
            return
        by_rel[low] = norm
        name = norm.rsplit("/", 1)[-1]
        by_name[name.casefold()].append(norm)
        stem = name[:-3] if name.casefold().endswith(".md") else Path(name).stem
        by_stem[stem.casefold()].append(norm)

    def _walk_meta(dir_rel: str) -> None:
        nonlocal unsafe_dirs, unreadable_dirs
        st, err = _check_chain_links_and_stat(root_resolved, dir_rel)
        if err == "UNSAFE_LINK_DETECTED":
            unsafe_dirs += 1
            return
        if err is not None or st is None or not stat.S_ISDIR(st.st_mode):
            unreadable_dirs += 1
            return
        dir_abs = root_resolved.joinpath(*dir_rel.split("/"))
        try:
            items = sorted(os.scandir(dir_abs), key=lambda e: e.name)
        except OSError:
            unreadable_dirs += 1
            return
        for entry in items:
            if entry.name in HIDDEN_DIRS:
                continue
            ep = Path(entry.path)
            est, eerr = _stat_meta(ep)
            child_rel = f"{dir_rel}/{entry.name}"
            if eerr == "UNSAFE_LINK_DETECTED":
                unsafe_dirs += 1
                unsafe_keys.add(entry.name.casefold())
                if entry.name.casefold().endswith(".md"):
                    unsafe_keys.add(entry.name[:-3].casefold())
                continue
            if eerr is not None or est is None:
                unreadable_dirs += 1
                continue
            if stat.S_ISDIR(est.st_mode):
                _walk_meta(child_rel)
            elif stat.S_ISREG(est.st_mode):
                if est.st_nlink != 1:
                    unsafe_keys.add(child_rel.casefold())
                    unsafe_keys.add(entry.name.casefold())
                    if entry.name.casefold().endswith(".md"):
                        unsafe_keys.add(entry.name[:-3].casefold())
                    continue
                _register(child_rel)

    for proj in active_projects:
        entry = str(proj["entry"])
        if proj.get("kind") == "single":
            st, err = _check_chain_links_and_stat(root_resolved, entry)
            if err == "UNSAFE_LINK_DETECTED":
                unsafe_dirs += 1
                continue
            if err is None and st is not None and stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                _register(entry)
            elif err is None and st is not None and stat.S_ISREG(st.st_mode) and st.st_nlink != 1:
                unsafe_keys.add(entry.casefold())
        else:
            _walk_meta(entry.rsplit("/", 1)[0])
    return by_stem, by_name, by_rel, unsafe_keys, unsafe_dirs, unreadable_dirs


def _parse_release_receipt_line(line: str) -> tuple[str, str, str, str, str, bool] | None:
    """Parse one release receipt line in any of the 3 supported formats (B03)."""
    s = line.strip()
    if s.startswith("- G1通用发布｜") or s.startswith("- 正式发布｜"):
        parts = [p.strip() for p in s[2:].split("｜")]
        fmt = parts[0]
        if len(parts) < 5:
            return (fmt, "", "", "", "", False)
        complete = len(parts) >= 6 and parts[5] == "完整接替"
        return (fmt, parts[1], parts[2], parts[3], parts[4], complete)
    if s.startswith("- FORMAL_RELEASE") and (len(s) == len("- FORMAL_RELEASE") or s[len("- FORMAL_RELEASE")] in (" ", "|", "｜")):
        sep = "｜" if "｜" in s else "|"
        parts = [p.strip() for p in s[2:].split(sep)]
        if parts[0] != "FORMAL_RELEASE":
            return None
        if len(parts) < 5:
            return ("FORMAL_RELEASE", "", "", "", "", False)
        complete = len(parts) >= 6 and parts[5] in ("FULL_REPLACEMENT", "完整接替")
        return ("FORMAL_RELEASE", parts[1], parts[2], parts[3], parts[4], complete)
    return None


def _is_safe_project_rel_md(rel_str: str) -> bool:
    if not isinstance(rel_str, str) or not rel_str.strip():
        return False
    if rel_str.startswith("/") or _BAD_REL_CHARS.search(rel_str) or "%" in rel_str or "#" in rel_str or "?" in rel_str:
        return False
    parts = rel_str.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    return rel_str.casefold().endswith(".md")


def _extract_active_version_pointers(current_text: str) -> tuple[dict[str, str], list[str]]:
    """Extract `{family_key: rel_path}` from the active version pointer line in CURRENT.md."""
    pointers: dict[str, str] = {}
    issues: list[str] = []
    rows = [ln for _no, ln in _iter_non_fence_lines(current_text) if _ACTIVE_HEAD_RE.match(ln.strip())]
    if len(rows) > 1:
        return {}, ["MULTIPLE_ACTIVE_POINTER_ROWS"]
    if not rows:
        return {}, []
    row = _strip_inline_code(rows[0])
    for angle, plain in _MD_LINK_RE.findall(row):
        raw_t = (angle if angle else plain).strip()
        cleaned = strip_link_target(raw_t)
        if not cleaned or _EXTERNAL_SCHEME_RE.match(cleaned) or cleaned.startswith("#"):
            continue
        if not cleaned.casefold().endswith(".md"):
            continue
        name = cleaned.rsplit("/", 1)[-1]
        matches = list(_VERS_RE.finditer(name))
        if len(matches) != 1:
            continue
        if not _is_safe_project_rel_md(cleaned):
            issues.append("UNSAFE_ACTIVE_POINTER_PATH")
            continue
        parent_part = cleaned.rsplit("/", 1)[0] if "/" in cleaned else ""
        fam = (parent_part + "/" if parent_part else "") + _VERS_RE.sub("{version}", name).casefold()
        if fam in pointers and pointers[fam] != cleaned:
            issues.append("CONFLICTING_ACTIVE_POINTER")
        pointers[fam] = cleaned
    return pointers, issues


def _check_releases_chain(
    root_resolved: Path,
    active_projects: list[dict[str, object]],
    doc_texts: dict[str, str],
    today: date,
) -> dict[str, object]:
    """Pure metadata release-chain validator (B03, ZERO historical file reads)."""
    total_receipts = 0
    family_results: list[dict[str, object]] = []
    failed_families = 0
    passed_families = 0

    for proj in sorted(active_projects, key=lambda p: str(p["id"])):
        if proj.get("kind") != "split":
            continue
        proj_id = str(proj["id"])
        proj_dir = str(proj["entry"]).rsplit("/", 1)[0]
        dec_rel = f"{proj_dir}/DECISIONS.md"
        cur_rel = str(proj["current"])
        dec_text = doc_texts.get(dec_rel)
        cur_text = doc_texts.get(cur_rel)
        if dec_text is None or cur_text is None:
            continue

        parsed_rows: list[tuple[int, str, str, str, str, str, bool]] = []
        for line_no, raw_line in _iter_non_fence_lines(dec_text):
            rec = _parse_release_receipt_line(raw_line)
            if rec is not None:
                parsed_rows.append((line_no, *rec))

        if not parsed_rows:
            continue
        total_receipts += len(parsed_rows)

        active_pointers, ptr_issues = _extract_active_version_pointers(cur_text)
        proj_ptr_failed = bool(ptr_issues)
        if proj_ptr_failed:
            failed_families += 1
            family_results.append({
                "project": proj_id,
                "family": "*",
                "status": FAIL,
                "reasons": sorted(set(ptr_issues)),
            })

        by_family: dict[str, list[tuple[int, str, str, str, str, str, bool, tuple[int, ...], tuple[int, ...]]]] = defaultdict(list)
        for line_no, fmt, batch, dt_str, target, source, complete in parsed_rows:
            row_reasons: list[str] = []
            if not complete:
                row_reasons.append("INCOMPLETE_RECEIPT")
            if not batch:
                row_reasons.append("MISSING_BATCH_ID")
            if not _is_safe_project_rel_md(source) or not _is_safe_project_rel_md(target):
                row_reasons.append("UNSAFE_RECEIPT_PATH")
                failed_families += 1
                family_results.append({
                    "project": proj_id,
                    "family": f"line:{line_no}",
                    "status": FAIL,
                    "reasons": row_reasons,
                })
                continue
            dt_val = _parse_iso_date(dt_str)
            if dt_val is None or dt_val > today:
                row_reasons.append("INVALID_OR_FUTURE_DATE")
            src_name = source.rsplit("/", 1)[-1]
            tgt_name = target.rsplit("/", 1)[-1]
            sm = list(_VERS_RE.finditer(src_name))
            tm = list(_VERS_RE.finditer(tgt_name))
            if len(sm) != 1 or len(tm) != 1:
                row_reasons.append("AMBIGUOUS_VERSION_PATH")
                failed_families += 1
                family_results.append({
                    "project": proj_id,
                    "family": f"line:{line_no}",
                    "status": FAIL,
                    "reasons": row_reasons,
                })
                continue
            src_parent = source.rsplit("/", 1)[0] if "/" in source else ""
            tgt_parent = target.rsplit("/", 1)[0] if "/" in target else ""
            src_fam = (src_parent + "/" if src_parent else "") + _VERS_RE.sub("{version}", src_name).casefold()
            tgt_fam = (tgt_parent + "/" if tgt_parent else "") + _VERS_RE.sub("{version}", tgt_name).casefold()
            if src_fam != tgt_fam:
                row_reasons.append("CROSS_FAMILY_RECEIPT")
                failed_families += 1
                family_results.append({
                    "project": proj_id,
                    "family": src_fam,
                    "status": FAIL,
                    "reasons": row_reasons,
                })
                continue
            sv = _version_tuple(sm[0].group(0))
            tv = _version_tuple(tm[0].group(0))
            if tv <= sv:
                row_reasons.append("VERSION_ORDER_INVALID")
            if row_reasons:
                failed_families += 1
                family_results.append({
                    "project": proj_id,
                    "family": src_fam,
                    "status": FAIL,
                    "reasons": sorted(set(row_reasons)),
                })
                continue
            by_family[src_fam].append((line_no, fmt, batch, dt_str, target, source, complete, sv, tv))

        for fam, edges in sorted(by_family.items()):
            reasons: list[str] = []
            prior_fail = any(r["project"] == proj_id and r["family"] == fam and r["status"] == FAIL for r in family_results)
            if prior_fail:
                continue
            if proj_ptr_failed:
                failed_families += 1
                family_results.append({
                    "project": proj_id,
                    "family": fam,
                    "status": FAIL,
                    "reasons": sorted(set(ptr_issues)),
                })
                continue

            outgoing: dict[str, list[tuple[int, str, str, str, str, str, bool, tuple[int, ...], tuple[int, ...]]]] = defaultdict(list)
            incoming: dict[str, int] = defaultdict(int)
            batch_counts: dict[str, int] = defaultdict(int)
            nodes: set[str] = set()
            for edge in edges:
                _ln, _fmt, batch, _dt, target, source, _comp, _sv, _tv = edge
                outgoing[source].append(edge)
                incoming[target] += 1
                batch_counts[batch] += 1
                nodes.add(source)
                nodes.add(target)

            if any(c > 1 for c in batch_counts.values()):
                reasons.append("BATCH_REUSE_CONFLICT")
            if any(len(v) > 1 for v in outgoing.values()):
                reasons.append("RECEIPT_FORK")
            if any(c > 1 for c in incoming.values()):
                reasons.append("MULTIPLE_PREDECESSORS")

            starts = sorted(n for n in nodes if incoming[n] == 0)
            cur = ""
            if len(starts) == 0:
                reasons.append("RECEIPT_CYCLE")
            elif len(starts) > 1:
                reasons.append("RECEIPT_CHAIN_GAP")
            elif not reasons:
                cur = starts[0]
                visited: set[str] = set()
                prev_pos = -1
                prev_date: date | None = None
                walked_edges = 0
                while cur in outgoing:
                    if cur in visited:
                        reasons.append("RECEIPT_CYCLE")
                        break
                    visited.add(cur)
                    edge = outgoing[cur][0]
                    ln, _fmt, _batch, dt_str, target, _source, _comp, _sv, _tv = edge
                    dt_val = _parse_iso_date(dt_str)
                    if ln <= prev_pos:
                        reasons.append("RECEIPT_POSITION_REVERSED")
                    if prev_date is not None and dt_val is not None and dt_val < prev_date:
                        reasons.append("RECEIPT_DATE_REVERSED")
                    prev_pos = ln
                    prev_date = dt_val
                    walked_edges += 1
                    cur = target
                if walked_edges != len(edges):
                    reasons.append("RECEIPT_CYCLE_OR_GAP")

            active_ptr = active_pointers.get(fam)
            if active_ptr is None:
                reasons.append("ACTIVE_POINTER_MISSING")
            else:
                if active_ptr in outgoing:
                    reasons.append("HISTORICAL_STALE_POINTER")
                elif cur and cur != active_ptr:
                    reasons.append("ACTIVE_POINTER_MISMATCH")
                act_st, act_err = _check_chain_links_and_stat(root_resolved, f"{proj_dir}/{active_ptr}")
                if act_err is not None or act_st is None or not stat.S_ISREG(act_st.st_mode) or act_st.st_nlink != 1:
                    reasons.append("ACTIVE_TARGET_MISSING_OR_UNSAFE")

            if reasons:
                failed_families += 1
                family_results.append({
                    "project": proj_id,
                    "family": fam,
                    "status": FAIL,
                    "reasons": sorted(set(reasons)),
                })
            else:
                passed_families += 1
                family_results.append({
                    "project": proj_id,
                    "family": fam,
                    "status": PASS,
                    "reasons": [],
                })

    if total_receipts == 0:
        return {
            "id": "releases.chain",
            "status": NOT_CONFIGURED,
            "reason": "NO_RELEASE_RECEIPTS",
            "counts": {
                "receipts": 0,
                "families_passed": 0,
                "families_failed": 0,
                "body_audit": "DEFERRED_TO_EXPLICIT_G1_INSPECT",
            },
            "families": [],
        }

    status = FAIL if failed_families > 0 else PASS
    return {
        "id": "releases.chain",
        "status": status,
        "reason": "RELEASE_CHAIN_INVALID" if failed_families > 0 else "OK",
        "counts": {
            "receipts": total_receipts,
            "families_passed": passed_families,
            "families_failed": failed_families,
            "body_audit": "DEFERRED_TO_EXPLICIT_G1_INSPECT",
        },
        "families": family_results,
    }


def _iter_visible_temp_card_lines(text: str):
    """Yield `(line_no, fields)` for `- 临时卡接替｜...` and `- 临时卡通知｜...` skipping fences/comments."""
    fence = ""
    in_comment = False
    for line_no, raw_line in enumerate(text.splitlines(), 1):
        if fence:
            if re.fullmatch(rf"[ ]{{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*", raw_line):
                fence = ""
            continue
        if in_comment or "<!--" in raw_line:
            if "-->" not in raw_line:
                in_comment = True
            else:
                in_comment = False
            continue
        m_fence = re.match(r"^ {0,3}([~]{3,}|[`]{3,})(.*)$", raw_line)
        if m_fence:
            marker, info = m_fence.group(1), m_fence.group(2)
            if marker[0] != "`" or "`" not in info:
                fence = marker
                continue
        if raw_line.startswith(("- " + _TEMP_CARD_TAG, "* " + _TEMP_CARD_TAG, "- " + _TEMP_CARD_NOTICE_TAG, "* " + _TEMP_CARD_NOTICE_TAG)):
            yield line_no, [item.strip() for item in raw_line[2:].split("｜")]


_TEMP_CARD_RECEIPT_ROOT_FILES = frozenset({"decisions.md", "temp-card-receipts.md"})
_TEMP_CARD_RECEIPT_DIRS = frozenset({"receipts", "回执"})


def _is_allowed_temp_card_receipt_path(r_rel: str) -> bool:
    """Allow ONLY fixed authorized receipt files or dedicated receipt subdirs (never keyword matching)."""
    if not _is_safe_project_rel_md(r_rel):
        return False
    parts = r_rel.split("/")
    if len(parts) == 1:
        return parts[0].casefold() in _TEMP_CARD_RECEIPT_ROOT_FILES
    return parts[0].casefold() in _TEMP_CARD_RECEIPT_DIRS


def _check_temp_cards(
    root_resolved: Path,
    active_projects: list[dict[str, object]],
    doc_texts: dict[str, str],
    today: date,
) -> dict[str, object]:
    """Read-only temp-card due checker (B08, ZERO temp-card body reads, never sends notices)."""
    declared_total = 0
    invalid_count = 0
    due_count = 0
    suppressed_count = 0
    issues: list[dict[str, str]] = []

    for proj in sorted(active_projects, key=lambda p: str(p["id"])):
        if proj.get("kind") != "split":
            continue
        proj_id = str(proj["id"])
        proj_dir = str(proj["entry"]).rsplit("/", 1)[0]
        readme_rel = str(proj["entry"])
        readme_text = doc_texts.get(readme_rel)
        if readme_text is None:
            continue

        receipt_rels: list[str] = []
        for _ln, raw_line in _iter_non_fence_lines(readme_text):
            s = raw_line.strip()
            if s.startswith(("- " + _TEMP_CARD_RECEIPT_TAG + "｜", "* " + _TEMP_CARD_RECEIPT_TAG + "｜")):
                rel_part = s.split("｜", 1)[1].strip()
                receipt_rels.append(rel_part)

        if not receipt_rels:
            continue
        if len(receipt_rels) > TEMP_CARD_MAX_RECEIPTS:
            invalid_count += 1
            issues.append({"project": proj_id, "reason": "TEMP_CARD_RECEIPT_LIMIT_EXCEEDED"})
            continue

        declared_total += len(receipt_rels)
        declared_receipt_keys: set[str] = {r.replace("\\", "/").casefold() for r in receipt_rels}
        groups: dict[str, list[tuple[str, str, date, str]]] = defaultdict(list)
        notices: dict[str, set[str]] = defaultdict(set)
        bad_keys: set[str] = set()
        seen_receipts: set[str] = set()
        notice_error = False
        valid_records_proj = 0

        for r_rel in receipt_rels:
            if not _is_allowed_temp_card_receipt_path(r_rel):
                invalid_count += 1
                issues.append({"project": proj_id, "reason": "INVALID_RECEIPT_PATH"})
                continue
            full_rel = f"{proj_dir}/{r_rel}"
            r_key = full_rel.casefold()
            if r_key in seen_receipts:
                continue
            seen_receipts.add(r_key)
            raw, _norm, r_err = read_restricted_bytes(
                root_resolved,
                full_rel,
                allowed_zones=DEFAULT_GENERAL_READ_ZONES,
                max_bytes=MAX_RECEIPT_BYTES,
            )
            if r_err is not None or raw is None:
                invalid_count += 1
                issues.append({"project": proj_id, "reason": r_err or "RECEIPT_UNREADABLE"})
                continue
            try:
                r_text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                invalid_count += 1
                issues.append({"project": proj_id, "reason": "RECEIPT_UNDECODABLE"})
                continue

            receipt_rows_seen = 0
            for _ln, fields in _iter_visible_temp_card_lines(r_text):
                if not fields:
                    continue
                receipt_rows_seen += 1
                if fields[0].startswith(_TEMP_CARD_NOTICE_TAG):
                    if len(fields) != 3 or fields[0] != _TEMP_CARD_NOTICE_TAG or fields[1] not in _TEMP_CARD_NOTICE_STATES:
                        notice_error = True
                        invalid_count += 1
                        issues.append({"project": proj_id, "reason": "MALFORMED_NOTIFICATION_ROW"})
                        continue
                    target_norm = fields[2].replace("\\", "/")
                    if not _is_safe_project_rel_md(target_norm):
                        notice_error = True
                        invalid_count += 1
                        issues.append({"project": proj_id, "reason": "INVALID_NOTIFICATION_PATH"})
                        continue
                    notices[target_norm.casefold()].add(fields[1])
                    continue

                if len(fields) != 5 or fields[0] != _TEMP_CARD_TAG or fields[1] not in _TEMP_CARD_KINDS:
                    invalid_count += 1
                    issues.append({"project": proj_id, "reason": "MALFORMED_RECEIPT_ROW"})
                    if len(fields) > 3:
                        bad_keys.add(fields[3].replace("\\", "/").casefold())
                    continue
                dt_val = _parse_iso_date(fields[2])
                if dt_val is None or dt_val > today:
                    invalid_count += 1
                    issues.append({"project": proj_id, "reason": "FUTURE_OR_INVALID_DATE"})
                    bad_keys.add(fields[3].replace("\\", "/").casefold())
                    continue
                old_rel = fields[3]
                new_rel = fields[4]
                if not _is_safe_project_rel_md(old_rel) or not _is_safe_project_rel_md(new_rel):
                    invalid_count += 1
                    issues.append({"project": proj_id, "reason": "INVALID_CARD_PATH"})
                    continue
                old_cf = old_rel.replace("\\", "/").casefold()
                new_cf = new_rel.replace("\\", "/").casefold()
                if (
                    old_cf in declared_receipt_keys
                    or new_cf in declared_receipt_keys
                    or _is_allowed_temp_card_receipt_path(old_rel)
                    or _is_allowed_temp_card_receipt_path(new_rel)
                ):
                    invalid_count += 1
                    bad_keys.add(old_cf)
                    issues.append({"project": proj_id, "reason": "RECEIPT_CARD_ROLE_CONFLICT"})
                    continue
                if old_cf == new_cf:
                    invalid_count += 1
                    bad_keys.add(old_cf)
                    issues.append({"project": proj_id, "reason": "SELF_OR_RECEIPT_PAIR"})
                    continue

                # ZERO reads of temp-card bodies: lstat metadata check only!
                old_st, old_err = _check_chain_links_and_stat(root_resolved, f"{proj_dir}/{old_rel}")
                new_st, new_err = _check_chain_links_and_stat(root_resolved, f"{proj_dir}/{new_rel}")
                if old_err is not None or old_st is None or not stat.S_ISREG(old_st.st_mode) or old_st.st_nlink != 1:
                    invalid_count += 1
                    bad_keys.add(old_cf)
                    issues.append({"project": proj_id, "reason": old_err or "CARD_TARGET_INVALID"})
                    continue
                if new_err is not None or new_st is None or not stat.S_ISREG(new_st.st_mode) or new_st.st_nlink != 1:
                    invalid_count += 1
                    bad_keys.add(old_cf)
                    issues.append({"project": proj_id, "reason": new_err or "CARD_TARGET_INVALID"})
                    continue

                valid_records_proj += 1
                groups[old_cf].append((old_rel, new_rel, dt_val, fields[1]))

            if receipt_rows_seen == 0:
                invalid_count += 1
                issues.append({"project": proj_id, "reason": "EMPTY_OR_UNRECOGNIZED_RECEIPT"})

        if valid_records_proj == 0 and invalid_count == 0:
            invalid_count += 1
            issues.append({"project": proj_id, "reason": "EMPTY_OR_UNRECOGNIZED_RECEIPT"})

        edges: dict[str, str] = {}
        for ok_key, rows in groups.items():
            uniq = {(r[1].casefold(), r[2], r[3]) for r in rows}
            if len(uniq) != 1 or ok_key in bad_keys:
                invalid_count += 1
                bad_keys.add(ok_key)
                issues.append({"project": proj_id, "reason": "CONFLICTING_RECORDS"})
            else:
                edges[ok_key] = rows[0][1].casefold()

        for ok_key, succ_key in edges.items():
            if succ_key not in edges:
                continue
            _, _, start_a, basis_a = groups[ok_key][0]
            _, _, start_b, basis_b = groups[succ_key][0]
            if basis_a == basis_b == "接替日" and start_b < start_a:
                bad_keys.update((ok_key, succ_key))
                invalid_count += 1
                issues.append({"project": proj_id, "reason": "REVERSED_REPLACEMENT_DATES"})

        for ok_key in sorted(edges):
            chain: set[str] = set()
            cur = ok_key
            while cur in edges and cur not in chain and cur not in bad_keys:
                chain.add(cur)
                cur = edges[cur]
            if cur in chain or cur in bad_keys:
                invalid_count += 1
                issues.append({"project": proj_id, "reason": "CYCLIC_OR_UNRESOLVED_CHAIN"})
                continue
            _, _, start_dt, _basis = groups[ok_key][0]
            if (today - start_dt).days >= TEMP_CARD_DUE_DAYS:
                states = notices.get(ok_key, set())
                if len(states) > 1:
                    invalid_count += 1
                    issues.append({"project": proj_id, "reason": "CONFLICTING_NOTIFICATION_ROWS"})
                elif states == {_TEMP_CARD_DELIVERED} and not notice_error:
                    suppressed_count += 1
                else:
                    due_count += 1

    if declared_total == 0 and invalid_count == 0:
        return {
            "id": "temp_cards.due",
            "status": NOT_CONFIGURED,
            "reason": "NO_TEMP_CARD_RECEIPTS",
            "counts": {
                "receipts": 0,
                "due": 0,
                "suppressed": 0,
                "invalid": 0,
                "can_move": False,
                "body_read": False,
            },
        }

    if invalid_count > 0:
        status, reason = FAIL, "TEMP_CARD_RECEIPT_INVALID"
    elif due_count > 0:
        status, reason = WARN, "TEMP_CARD_REVIEW_DUE"
    else:
        status, reason = PASS, "OK"

    return {
        "id": "temp_cards.due",
        "status": status,
        "reason": reason,
        "counts": {
            "receipts": declared_total,
            "due": due_count,
            "suppressed": suppressed_count,
            "invalid": invalid_count,
            "can_move": False,
            "body_read": False,
        },
        "issues": issues,
    }


def _parse_candidate_date(value: object) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    if value.strip() != value:
        return None
    if _ISO_DATE_RE.fullmatch(value):
        return _parse_iso_date(value)
    norm = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    return dt.date()


def _check_inbox_candidates(
    root_resolved: Path,
    layout_name: str,
    today: date,
) -> dict[str, object]:
    """Read-only candidate queue check + Pending metadata aging + V2 stray file check (C04)."""
    if layout_name == LAYOUT_CLASSIC:
        return {
            "id": "inbox.candidates",
            "status": NOT_CONFIGURED,
            "reason": "INBOX_QUEUE_NOT_CONFIGURED",
            "counts": {"candidates_total": 0, "pending_total": 0, "stray_files": 0, "body_read": False},
        }

    if layout_name == LAYOUT_V2:
        inbox_rel = "03-Inbox-收件箱"
        cand_rel = V2_SUBDIRS["candidates"]
        pend_rel = V2_SUBDIRS["pending"]
    else:
        inbox_rel = "inbox"
        cand_rel = "inbox/candidates"
        pend_rel = "inbox/pending"

    stray_files = 0
    unsafe = 0
    invalid_json = 0
    stale_candidates = 0
    future_candidates = 0
    archive_nominations = 0
    compatible_states = 0
    candidates_total = 0
    pending_total = 0
    pending_over_30d = 0
    queue_present = False

    if layout_name == LAYOUT_V2:
        inbox_abs = root_resolved.joinpath(*inbox_rel.split("/"))
        i_st, i_err = _stat_meta(inbox_abs)
        if i_err == "UNSAFE_LINK_DETECTED":
            unsafe += 1
        elif i_err is None and i_st is not None and stat.S_ISDIR(i_st.st_mode):
            try:
                for entry in os.scandir(inbox_abs):
                    if entry.name in HIDDEN_DIRS:
                        continue
                    est, eerr = _stat_meta(Path(entry.path))
                    if eerr == "UNSAFE_LINK_DETECTED":
                        unsafe += 1
                        continue
                    if eerr is None and est is not None and stat.S_ISREG(est.st_mode):
                        stray_files += 1
            except OSError:
                return {
                    "id": "inbox.candidates",
                    "status": UNKNOWN,
                    "reason": "INBOX_UNREADABLE",
                    "counts": {"stray_files": stray_files, "pending_body_read": False},
                }

    cand_abs = root_resolved.joinpath(*cand_rel.split("/"))
    c_st, c_err = _stat_meta(cand_abs)
    if c_err == "UNSAFE_LINK_DETECTED":
        unsafe += 1
    elif c_err is None and c_st is not None and stat.S_ISDIR(c_st.st_mode):
        queue_present = True
        try:
            cand_entries = sorted(os.scandir(cand_abs), key=lambda e: e.name)
        except OSError:
            return {
                "id": "inbox.candidates",
                "status": UNKNOWN,
                "reason": "CANDIDATES_UNREADABLE",
                "counts": {"pending_body_read": False},
            }
        for entry in cand_entries:
            if not entry.name.casefold().endswith(".json"):
                continue
            ep = Path(entry.path)
            est, eerr = _stat_meta(ep)
            if eerr == "UNSAFE_LINK_DETECTED":
                unsafe += 1
                continue
            if eerr is not None or est is None or not stat.S_ISREG(est.st_mode) or est.st_nlink != 1:
                invalid_json += 1
                continue
            candidates_total += 1
            if est.st_size > MAX_CANDIDATE_JSON_BYTES:
                invalid_json += 1
                continue
            try:
                parsed = json.loads(ep.read_bytes().decode("utf-8-sig"), parse_constant=_reject_non_finite)
            except (OSError, ValueError, UnicodeDecodeError):
                invalid_json += 1
                continue
            if not isinstance(parsed, dict):
                invalid_json += 1
                continue
            if "status" not in parsed:
                c_status = "pending"
            else:
                raw_status = parsed["status"]
                if isinstance(raw_status, str) and raw_status in _CANDIDATE_ALLOWED_STATUSES:
                    c_status = raw_status
                else:
                    invalid_json += 1
                    continue

            if c_status == "pending":
                created_dt = _parse_candidate_date(parsed.get("created_at"))
                if created_dt is None:
                    invalid_json += 1
                elif created_dt > today:
                    future_candidates += 1
                elif (today - created_dt).days > CANDIDATE_STALE_DAYS:
                    stale_candidates += 1
            elif c_status in _CANDIDATE_NOMINATION_STATUSES:
                archive_nominations += 1
            elif c_status in _CANDIDATE_COMPAT_STATUSES:
                compatible_states += 1

    pend_abs = root_resolved.joinpath(*pend_rel.split("/"))
    p_st, p_err = _stat_meta(pend_abs)
    if p_err == "UNSAFE_LINK_DETECTED":
        unsafe += 1
    elif p_err is None and p_st is not None and stat.S_ISDIR(p_st.st_mode):
        queue_present = True
        try:
            for entry in os.scandir(pend_abs):
                if entry.name in HIDDEN_DIRS:
                    continue
                est, eerr = _stat_meta(Path(entry.path))
                if eerr == "UNSAFE_LINK_DETECTED":
                    unsafe += 1
                    continue
                if eerr is None and est is not None and stat.S_ISREG(est.st_mode):
                    pending_total += 1
                    mtime_dt = datetime.fromtimestamp(est.st_mtime, tz=_BEIJING_TZ).date()
                    if (today - mtime_dt).days > CANDIDATE_STALE_DAYS:
                        pending_over_30d += 1
        except OSError:
            return {
                "id": "inbox.candidates",
                "status": UNKNOWN,
                "reason": "PENDING_UNREADABLE",
                "counts": {"pending_body_read": False},
            }

    counts: dict[str, object] = {
        "candidates_total": candidates_total,
        "stale_candidates": stale_candidates,
        "future_candidates": future_candidates,
        "invalid_candidate_json": invalid_json,
        "archive_nominations": archive_nominations,
        "compatible_states": compatible_states,
        "pending_total": pending_total,
        "pending_over_30d": pending_over_30d,
        "pending_body_read": False,
        "stray_files": stray_files,
        "unsafe": unsafe,
        "can_move": False,
    }
    if unsafe > 0:
        return {"id": "inbox.candidates", "status": FAIL, "reason": "UNSAFE_LINK_DETECTED", "counts": counts}
    if not queue_present and stray_files == 0:
        return {"id": "inbox.candidates", "status": NOT_CONFIGURED, "reason": "INBOX_QUEUE_NOT_CONFIGURED", "counts": counts}
    if invalid_json > 0:
        return {"id": "inbox.candidates", "status": WARN, "reason": "INVALID_CANDIDATE_JSON", "counts": counts}
    if future_candidates > 0:
        return {"id": "inbox.candidates", "status": WARN, "reason": "FUTURE_CANDIDATE_DATE", "counts": counts}
    if stray_files > 0:
        return {"id": "inbox.candidates", "status": WARN, "reason": "INBOX_ROOT_STRAY_FILE", "counts": counts}
    if stale_candidates > 0:
        return {"id": "inbox.candidates", "status": WARN, "reason": "STALE_CANDIDATE", "counts": counts}
    return {"id": "inbox.candidates", "status": PASS, "reason": "OK", "counts": counts}


def _arg_fail(reason: str) -> tuple[dict[str, object], int]:
    return {"schema_version": LINT_SCHEMA_VERSION, "status": FAIL, "reason": reason, "exit_code": 2}, 2


def run_lint(
    root_str: str,
    *,
    requested_layout: str = "auto",
    legacy_only: bool = False,
    baseline_path: str | None = None,
    json_out: str | None = None,
    run_id: str | None = None,
    today_str: str | None = None,
    gate: bool = False,
    quiet: bool = False,
) -> tuple[dict[str, object], int]:
    """Run unified read-only vault lint (Contract 3). Writes ONLY explicit external `--json-out`."""
    started_at = _utc_now()

    if run_id is not None:
        if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
            return _arg_fail("INVALID_RUN_ID")
        eff_run_id = run_id
    else:
        eff_run_id = f"lint-{uuid.uuid4().hex[:16]}"

    if today_str is not None:
        today_dt = _parse_iso_date(today_str)
        if today_dt is None:
            return _arg_fail("INVALID_TODAY_DATE")
    else:
        today_dt = datetime.now(_BEIJING_TZ).date()

    # Lexical preflight across ALL explicit path arguments before any filesystem IO.
    for p_str in (root_str, baseline_path, json_out):
        if p_str is not None:
            lex = _lexical_path_error(p_str)
            if lex is not None:
                return _arg_fail(lex)

    # Validate root safety BEFORE any layout call or output write!
    root_resolved, root_err = validate_safe_dir(root_str)
    if root_err is not None or root_resolved is None:
        return _arg_fail(root_err or "INVALID_DIRECTORY")

    # Validate external json_out and baseline isolation + pairwise non-conflict BEFORE any branch writes.
    out_target: Path | None = None
    if json_out is not None:
        out_target, out_err = _validate_external_file_target(root_resolved, json_out)
        if out_err is not None or out_target is None:
            return _arg_fail(out_err or "INVALID_OUTPUT_PATH")

    if baseline_path is not None and out_target is not None:
        b_raw_path = Path(baseline_path)
        if b_raw_path.name and b_raw_path.name not in (".", "..") and not has_control_chars(baseline_path):
            b_parent, b_perr = validate_safe_dir(str(b_raw_path.parent))
            if b_perr is None and b_parent is not None:
                b_cand = b_parent / b_raw_path.name
                if _paths_collide(out_target, b_cand):
                    return _arg_fail("BASELINE_OUTPUT_CONFLICT")
            elif _paths_collide(out_target, Path(os.path.normpath(str(b_raw_path)))):
                return _arg_fail("BASELINE_OUTPUT_CONFLICT")

    layout_res = detect_layout(root_str, requested=requested_layout, legacy_only=legacy_only)
    layout_name = layout_res.get("layout") if isinstance(layout_res.get("layout"), str) else None

    checks: list[dict[str, object]] = []
    if layout_res["status"] != PASS:
        checks.append({
            "id": "layout.structure",
            "status": str(layout_res["status"]),
            "reason": str(layout_res["reason"]),
            "counts": {
                "diagnostics": len(layout_res.get("diagnostics", [])),  # type: ignore[arg-type]
                "missing_roots": len(layout_res.get("missing_roots", [])),  # type: ignore[arg-type]
            },
        })
        return _finalize_lint(
            checks,
            layout_name=layout_name,
            run_id=eff_run_id,
            started_at=started_at,
            root_resolved=root_resolved,
            json_out=out_target.as_posix() if out_target is not None else None,
            json_out_path=out_target,
            gate=gate,
            quiet=quiet,
        )

    if not layout_res.get("entry_ready") or layout_name is None:
        checks.append({
            "id": "layout.structure",
            "status": FAIL,
            "reason": "INDEX_MISSING",
            "counts": {"diagnostics": len(layout_res.get("diagnostics", []))},  # type: ignore[arg-type]
        })
        return _finalize_lint(
            checks,
            layout_name=layout_name,
            run_id=eff_run_id,
            started_at=started_at,
            root_resolved=root_resolved,
            json_out=out_target.as_posix() if out_target is not None else None,
            json_out_path=out_target,
            gate=gate,
            quiet=quiet,
        )

    checks.append({
        "id": "layout.structure",
        "status": PASS,
        "reason": "OK",
        "counts": {
            "diagnostics": len(layout_res.get("diagnostics", [])),  # type: ignore[arg-type]
            "projects": len(layout_res.get("projects", [])),  # type: ignore[arg-type]
        },
    })

    # 1. core.entries (metadata-first size guard on AI-POLICY.md; metadata-only stat on V2 USER.md)
    core_missing = 0
    core_unsafe = 0
    core_unreadable = 0
    core_warns: list[str] = []
    core_fails: list[str] = []
    index_text: str | None = None
    for name in ("AGENTS.md", "AI-POLICY.md", "AI-INDEX.md"):
        if name == "AI-POLICY.md":
            p_st, p_err = _check_chain_links_and_stat(root_resolved, name)
            if p_err == "FILE_MISSING":
                core_missing += 1
                continue
            if p_err in ("UNSAFE_LINK_DETECTED", "PATH_ESCAPE"):
                core_unsafe += 1
                continue
            if p_err is not None or p_st is None:
                core_unreadable += 1
                continue
            if not stat.S_ISREG(p_st.st_mode) or p_st.st_nlink != 1:
                core_unsafe += 1
                continue
            if p_st.st_size > POLICY_FAIL_BYTES:
                core_fails.append("POLICY_SIZE_EXCEEDED")
                continue

        raw, _norm, r_err = read_restricted_bytes(
            root_resolved,
            name,
            allowed_zones=DEFAULT_GENERAL_READ_ZONES,
            max_bytes=MAX_READ_BYTES,
        )
        if r_err == "FILE_MISSING":
            core_missing += 1
            continue
        if r_err in ("UNSAFE_LINK_DETECTED", "UNSAFE_FILE_TYPE", "HARDLINK_DETECTED", "PATH_ESCAPE"):
            core_unsafe += 1
            continue
        if r_err is not None or raw is None:
            core_unreadable += 1
            continue
        try:
            txt = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            core_unreadable += 1
            continue
        if name == "AI-POLICY.md":
            if len(raw) > POLICY_FAIL_BYTES:
                core_fails.append("POLICY_SIZE_EXCEEDED")
            elif len(raw) > POLICY_WARN_BYTES:
                core_warns.append("POLICY_SIZE_WARN")
        elif name == "AGENTS.md":
            if len(txt.splitlines()) > AGENTS_WARN_LINES or len(raw) > AGENTS_WARN_BYTES:
                core_warns.append("AGENTS_LENGTH_WARN")
        elif name == "AI-INDEX.md":
            index_text = txt

    if layout_name == LAYOUT_V2:
        user_rel = layout_res.get("user_file")
        if isinstance(user_rel, str):
            u_st, u_err = _check_chain_links_and_stat(root_resolved, user_rel)
            if u_err == "UNSAFE_LINK_DETECTED":
                core_unsafe += 1
            elif u_err == "FILE_MISSING":
                core_warns.append("USER_FILE_MISSING")
            elif u_err is not None or u_st is None:
                core_unreadable += 1
            elif not stat.S_ISREG(u_st.st_mode) or u_st.st_nlink != 1:
                core_unsafe += 1

    core_counts = {
        "checked": 3,
        "missing": core_missing,
        "unsafe": core_unsafe,
        "unreadable": core_unreadable,
        "warns": len(core_warns),
        "fails": len(core_fails),
        "user_body_read": False,
    }
    if core_unsafe:
        core_chk = {"id": "core.entries", "status": FAIL, "reason": "UNSAFE_LINK_DETECTED", "counts": core_counts}
    elif core_missing:
        core_chk = {"id": "core.entries", "status": FAIL, "reason": "CORE_ENTRY_MISSING", "counts": core_counts}
    elif core_fails:
        core_chk = {"id": "core.entries", "status": FAIL, "reason": core_fails[0], "counts": core_counts}
    elif core_unreadable:
        core_chk = {"id": "core.entries", "status": UNKNOWN, "reason": "UNREADABLE_FILE", "counts": core_counts}
    elif core_warns:
        core_chk = {"id": "core.entries", "status": WARN, "reason": core_warns[0], "counts": core_counts}
    else:
        core_chk = {"id": "core.entries", "status": PASS, "reason": "OK", "counts": core_counts}
    checks.append(core_chk)

    # 2. projects.registry (B09 + A08 frozen zero-read + unregistered + duplicate equiv versions)
    projects: list[dict[str, object]] = list(layout_res.get("projects", []))  # type: ignore[arg-type]
    active_projects = [p for p in projects if p.get("status") != "frozen"]
    frozen_projects = [p for p in projects if p.get("status") == "frozen"]

    reg_missing = 0
    reg_unsafe = 0
    reg_unreadable = 0
    unregistered = 0
    equiv_dupes: list[dict[str, object]] = []
    registered_top_names: set[str] = set()

    for proj in frozen_projects:
        entry = str(proj["entry"])
        if proj.get("kind") == "single":
            registered_top_names.add(entry.split("/", 2)[1].casefold())
        else:
            registered_top_names.add(entry.split("/", 2)[1].casefold())
        # Frozen project: metadata-only lstat on entry, ZERO body reads!
        f_st, f_err = _check_chain_links_and_stat(root_resolved, entry)
        if f_err == "UNSAFE_LINK_DETECTED":
            reg_unsafe += 1
        elif f_err == "FILE_MISSING":
            reg_missing += 1
        elif f_err is not None or f_st is None:
            reg_unreadable += 1
        elif not stat.S_ISREG(f_st.st_mode) or f_st.st_nlink != 1:
            reg_unsafe += 1

    doc_texts: dict[str, str] = {}
    doc_raw_sizes: dict[str, int] = {}
    current_files: list[str] = []
    for proj in active_projects:
        entry = str(proj["entry"])
        parts = entry.split("/")
        if len(parts) >= 2:
            registered_top_names.add(parts[1].casefold())
        if proj.get("kind") == "single":
            req_files = [entry]
        else:
            proj_dir = entry.rsplit("/", 1)[0]
            req_files = [entry, str(proj["current"])]
            if not _has_decisions_exception(list(proj.get("exceptions", []))):  # type: ignore[arg-type]
                req_files.append(f"{proj_dir}/DECISIONS.md")
            sub_d, sub_u, sub_unr = _scan_dir_for_equiv_versions(root_resolved, proj_dir)
            equiv_dupes.extend(sub_d)
            reg_unsafe += sub_u
            reg_unreadable += sub_unr
            current_files.append(str(proj["current"]))

        for rel_f in req_files:
            raw, norm_rel, r_err = read_restricted_bytes(
                root_resolved,
                rel_f,
                allowed_zones=DEFAULT_GENERAL_READ_ZONES,
                max_bytes=MAX_READ_BYTES,
            )
            if r_err == "FILE_MISSING":
                reg_missing += 1
            elif r_err in ("UNSAFE_LINK_DETECTED", "UNSAFE_FILE_TYPE", "HARDLINK_DETECTED", "PATH_ESCAPE"):
                reg_unsafe += 1
            elif r_err is not None or raw is None or norm_rel is None:
                reg_unreadable += 1
            else:
                try:
                    doc_texts[norm_rel] = raw.decode("utf-8-sig")
                    doc_raw_sizes[norm_rel] = len(raw)
                except UnicodeDecodeError:
                    reg_unreadable += 1

    proj_root_rel = layout_res.get("roots", {}).get("projects")  # type: ignore[union-attr]
    if isinstance(proj_root_rel, str):
        pr_abs = root_resolved.joinpath(*proj_root_rel.split("/"))
        pr_st, pr_err = _stat_meta(pr_abs)
        if pr_err is None and pr_st is not None and stat.S_ISDIR(pr_st.st_mode):
            try:
                for entry in os.scandir(pr_abs):
                    if entry.name in HIDDEN_DIRS:
                        continue
                    if entry.name.casefold() not in registered_top_names:
                        unregistered += 1
            except OSError:
                reg_unreadable += 1

    reg_counts = {
        "registered": len(projects),
        "active": len(active_projects),
        "frozen": len(frozen_projects),
        "frozen_body_read": False,
        "missing": reg_missing,
        "unsafe": reg_unsafe,
        "unreadable": reg_unreadable,
        "unregistered": unregistered,
        "equiv_version_dupes": len(equiv_dupes),
    }
    if reg_unsafe:
        reg_chk = {"id": "projects.registry", "status": FAIL, "reason": "UNSAFE_LINK_DETECTED", "counts": reg_counts}
    elif reg_missing:
        reg_chk = {"id": "projects.registry", "status": FAIL, "reason": "PROJECT_ENTRY_MISSING", "counts": reg_counts}
    elif not projects:
        reg_chk = {"id": "projects.registry", "status": FAIL, "reason": "NO_REGISTERED_PROJECTS", "counts": reg_counts}
    elif reg_unreadable:
        reg_chk = {"id": "projects.registry", "status": UNKNOWN, "reason": "DIRECTORY_SCAN_INCOMPLETE", "counts": reg_counts}
    elif equiv_dupes:
        reg_chk = {"id": "projects.registry", "status": WARN, "reason": "AMBIGUOUS_VERSION_FAMILY", "counts": reg_counts}
    elif unregistered:
        reg_chk = {"id": "projects.registry", "status": WARN, "reason": "UNREGISTERED_PROJECT_ENTRY", "counts": reg_counts}
    else:
        reg_chk = {"id": "projects.registry", "status": PASS, "reason": "OK", "counts": reg_counts}
    checks.append(reg_chk)

    # 3. projects.current (new lint thresholds: >120 lines or >16384 B WARN)
    if not current_files:
        checks.append({
            "id": "projects.current",
            "status": NOT_CONFIGURED,
            "reason": "NO_SPLIT_CURRENT",
            "counts": {"checked": 0, "long": 0},
        })
    else:
        long_cur = 0
        for cur_rel in sorted(set(current_files)):
            txt = doc_texts.get(cur_rel)
            size_b = doc_raw_sizes.get(cur_rel, 0)
            if txt is None:
                continue
            norm = txt.replace("\r\n", "\n").replace("\r", "\n")
            if len(norm.splitlines()) > CURRENT_WARN_LINES or size_b > CURRENT_WARN_BYTES:
                long_cur += 1
        checks.append({
            "id": "projects.current",
            "status": WARN if long_cur else PASS,
            "reason": "CURRENT_LENGTH_WARN" if long_cur else "OK",
            "counts": {"checked": len(set(current_files)), "long": long_cur},
        })

    # 4. projects.links (with B07 exact baseline & C02 ambiguous wikilink WARN)
    baseline_map, baseline_status, baseline_reason = _load_baseline(baseline_path, root_resolved)
    links_checked = 0
    broken_unexempt = 0
    broken_exempt = 0
    ambig_unexempt = 0
    ambig_exempt = 0
    link_escaped = 0
    link_unsafe = 0
    link_unreadable = 0
    skipped_external = 0
    unverified_pkg_refs = 0
    matched_baseline_keys: set[tuple[str, str, str]] = set()

    by_stem, by_name, by_rel, unsafe_wiki_keys, wiki_unsafe_dirs, wiki_unreadable_dirs = _build_active_wiki_index(
        root_resolved, active_projects
    )
    link_unsafe += wiki_unsafe_dirs
    link_unreadable += wiki_unreadable_dirs

    def _audit_md_link(src_rel: str, raw_target: str, allow_pkg: bool) -> None:
        nonlocal links_checked, broken_unexempt, broken_exempt, link_escaped, link_unsafe, link_unreadable, skipped_external, unverified_pkg_refs
        if _is_external_or_anchor(raw_target):
            skipped_external += 1
            return
        if allow_pkg and strip_link_target(raw_target) in ALLOWED_PACKAGE_SIBLING_LINKS:
            unverified_pkg_refs += 1
            return
        links_checked += 1
        cleaned = strip_link_target(raw_target)
        if not cleaned:
            return
        if has_control_chars(cleaned) or "\\" in cleaned or ":" in cleaned or cleaned.startswith("/"):
            link_escaped += 1
            return
        decoded = unquote(cleaned)
        if not decoded or has_control_chars(decoded) or "\\" in decoded or ":" in decoded or decoded.startswith("/"):
            link_escaped += 1
            return
        base_dir = (root_resolved / src_rel).parent
        joined = Path(os.path.normpath(str(base_dir.joinpath(*[p for p in decoded.split("/") if p]))))
        if not is_within_root(root_resolved, joined):
            link_escaped += 1
            return
        rel_posix = joined.relative_to(root_resolved).as_posix()
        st, err = _check_chain_links_and_stat(root_resolved, rel_posix)
        if err == "UNSAFE_LINK_DETECTED":
            link_unsafe += 1
        elif err == "PATH_ESCAPE":
            link_escaped += 1
        elif err == "FILE_MISSING":
            bkey = (src_rel, cleaned, "BROKEN_LINK")
            if baseline_map is not None and bkey in baseline_map:
                matched_baseline_keys.add(bkey)
                broken_exempt += 1
            else:
                broken_unexempt += 1
        elif err is not None or st is None:
            link_unreadable += 1
        elif stat.S_ISREG(st.st_mode) and st.st_nlink != 1:
            link_unsafe += 1

    def _audit_wikilink(src_rel: str, raw_wiki: str) -> None:
        nonlocal links_checked, broken_unexempt, broken_exempt, ambig_unexempt, ambig_exempt, link_escaped, link_unsafe, link_unreadable
        target = raw_wiki.split("|", 1)[0].split("#", 1)[0].strip()
        if not target:
            return
        links_checked += 1
        if has_control_chars(target) or "\\" in target or ":" in target or target.startswith("/") or ".." in target.split("/"):
            link_escaped += 1
            return
        decoded = unquote(target)
        if not decoded or has_control_chars(decoded) or "\\" in decoded or ":" in decoded or decoded.startswith("/") or ".." in decoded.split("/"):
            link_escaped += 1
            return
        if "/" in decoded:
            norm = _normalize_rel_posix(decoded)
            candidates_rel: list[str] = [norm]
            if not norm.casefold().endswith(".md"):
                candidates_rel.append(f"{norm}.md")
            src_parent = src_rel.rsplit("/", 1)[0] if "/" in src_rel else ""
            if src_parent:
                joined_p = Path(os.path.normpath(str((root_resolved / src_parent).joinpath(*norm.split("/")))))
                if not is_within_root(root_resolved, joined_p):
                    link_escaped += 1
                    return
                rel_from_src = joined_p.relative_to(root_resolved).as_posix()
                if rel_from_src != norm:
                    candidates_rel.append(rel_from_src)
                    if not rel_from_src.casefold().endswith(".md"):
                        candidates_rel.append(f"{rel_from_src}.md")

            found_valid = False
            saw_unreadable = False
            for cand_rel in candidates_rel:
                st, err = _check_chain_links_and_stat(root_resolved, cand_rel)
                if err == "UNSAFE_LINK_DETECTED":
                    link_unsafe += 1
                    return
                if err == "PATH_ESCAPE":
                    link_escaped += 1
                    return
                if err == "FILE_MISSING":
                    continue
                if err is not None or st is None:
                    saw_unreadable = True
                    continue
                if stat.S_ISREG(st.st_mode) and st.st_nlink != 1:
                    link_unsafe += 1
                    return
                found_valid = True
                break

            if found_valid:
                return
            if saw_unreadable:
                link_unreadable += 1
                return
            bkey = (src_rel, target, "BROKEN_LINK")
            if baseline_map is not None and bkey in baseline_map:
                matched_baseline_keys.add(bkey)
                broken_exempt += 1
            else:
                broken_unexempt += 1
            return

        if decoded.casefold() in unsafe_wiki_keys:
            link_unsafe += 1
            return
        cands = sorted(set(by_stem.get(decoded.casefold(), []) + by_name.get(decoded.casefold(), [])))
        if len(cands) == 1:
            st, err = _check_chain_links_and_stat(root_resolved, cands[0])
            if err == "UNSAFE_LINK_DETECTED" or (err is None and st is not None and stat.S_ISREG(st.st_mode) and st.st_nlink != 1):
                link_unsafe += 1
            elif err == "PATH_ESCAPE":
                link_escaped += 1
            elif err is not None or st is None:
                link_unreadable += 1
            return
        if len(cands) > 1:
            bkey = (src_rel, target, "AMBIGUOUS_WIKILINK")
            if baseline_map is not None and bkey in baseline_map:
                matched_baseline_keys.add(bkey)
                ambig_exempt += 1
            else:
                ambig_unexempt += 1
            return
        if wiki_unreadable_dirs > 0:
            link_unreadable += 1
            return
        bkey = (src_rel, target, "BROKEN_LINK")
        if baseline_map is not None and bkey in baseline_map:
            matched_baseline_keys.add(bkey)
            broken_exempt += 1
        else:
            broken_unexempt += 1

    if index_text is not None:
        md_l, _wk_l = _extract_links_and_wikilinks(index_text)
        for raw_t in md_l:
            _audit_md_link("AI-INDEX.md", raw_t, allow_pkg=True)

    for src_rel in sorted(doc_texts):
        md_l, wk_l = _extract_links_and_wikilinks(doc_texts[src_rel])
        for raw_t in md_l:
            _audit_md_link(src_rel, raw_t, allow_pkg=False)
        for raw_w in wk_l:
            _audit_wikilink(src_rel, raw_w)

    stale_baseline = len(baseline_map) - len(matched_baseline_keys) if baseline_map is not None else 0
    links_counts: dict[str, object] = {
        "checked": links_checked,
        "broken": broken_unexempt,
        "broken_exempted": broken_exempt,
        "ambiguous_wikilinks": ambig_unexempt,
        "ambiguous_exempted": ambig_exempt,
        "escaped": link_escaped,
        "unsafe": link_unsafe,
        "unreadable": link_unreadable,
        "skipped_external": skipped_external,
        "unverified_package_refs": unverified_pkg_refs,
        "stale_baseline_entries": stale_baseline,
    }
    if baseline_status == FAIL:
        links_chk = {"id": "projects.links", "status": FAIL, "reason": baseline_reason or "INVALID_BASELINE_FILE", "counts": links_counts}
    elif link_unsafe:
        links_chk = {"id": "projects.links", "status": FAIL, "reason": "UNSAFE_LINK_DETECTED", "counts": links_counts}
    elif link_escaped:
        links_chk = {"id": "projects.links", "status": FAIL, "reason": "PATH_ESCAPE", "counts": links_counts}
    elif broken_unexempt:
        links_chk = {"id": "projects.links", "status": FAIL, "reason": "BROKEN_LINK", "counts": links_counts}
    elif baseline_status == UNKNOWN:
        links_chk = {"id": "projects.links", "status": UNKNOWN, "reason": baseline_reason or "BASELINE_UNREADABLE", "counts": links_counts}
    elif link_unreadable:
        links_chk = {"id": "projects.links", "status": UNKNOWN, "reason": "UNREADABLE_FILE", "counts": links_counts}
    elif baseline_status == WARN:
        links_chk = {"id": "projects.links", "status": WARN, "reason": baseline_reason or "BASELINE_FILE_MISSING", "counts": links_counts}
    elif ambig_unexempt:
        links_chk = {"id": "projects.links", "status": WARN, "reason": "AMBIGUOUS_WIKILINK", "counts": links_counts}
    elif stale_baseline > 0:
        links_chk = {"id": "projects.links", "status": WARN, "reason": "STALE_BASELINE_ENTRY", "counts": links_counts}
    else:
        links_chk = {"id": "projects.links", "status": PASS, "reason": "OK", "counts": links_counts}
    checks.append(links_chk)

    # 5. releases.chain (B03)
    checks.append(_check_releases_chain(root_resolved, active_projects, doc_texts, today_dt))

    # 6. temp_cards.due (B08)
    checks.append(_check_temp_cards(root_resolved, active_projects, doc_texts, today_dt))

    # 7. inbox.candidates (C04)
    checks.append(_check_inbox_candidates(root_resolved, layout_name, today_dt))

    return _finalize_lint(
        checks,
        layout_name=layout_name,
        run_id=eff_run_id,
        started_at=started_at,
        root_resolved=root_resolved,
        json_out=out_target.as_posix() if out_target is not None else None,
        json_out_path=out_target,
        gate=gate,
        quiet=quiet,
    )


def _finalize_lint(
    checks: list[dict[str, object]],
    *,
    layout_name: str | None,
    run_id: str,
    started_at: datetime,
    root_resolved: Path | None,
    json_out: str | None,
    json_out_path: Path | None = None,
    gate: bool = False,
    quiet: bool = False,
) -> tuple[dict[str, object], int]:
    checks.sort(key=lambda item: str(item["id"]))
    status = aggregate_status(checks)
    exit_code = lint_exit_code(status)
    counts = _count_statuses(checks)
    checked_at = _format_utc(max(_utc_now(), started_at))

    report: dict[str, object] = {
        "schema_version": LINT_SCHEMA_VERSION,
        "run_id": run_id,
        "helper_version": HELPER_VERSION,
        "checked_at": checked_at,
        "layout": layout_name,
        "status": status,
        "exit_code": exit_code,
        "warn_count": counts["warn_count"],
        "fail_count": counts["fail_count"],
        "unknown_count": counts["unknown_count"],
        "not_configured_count": counts["not_configured_count"],
        "checks": checks,
    }
    report["report_sha256"] = compute_report_sha256(report)

    target_path = json_out_path
    if target_path is None and json_out is not None:
        target_path, out_err = _validate_external_file_target(root_resolved, json_out)
        if out_err is not None or target_path is None:
            return _arg_fail(out_err or "INVALID_OUTPUT_PATH")

    if target_path is not None:
        ok, w_err, rb_info = _publish_verified_report(target_path, report, started_at=started_at)
        if not ok:
            return {
                "schema_version": LINT_SCHEMA_VERSION,
                "run_id": run_id,
                "helper_version": HELPER_VERSION,
                "status": UNKNOWN,
                "reason": w_err or "REPORT_WRITE_FAILED",
                "exit_code": 1,
                **rb_info,
            }, 1

    if gate:
        return {
            "schema_version": LINT_SCHEMA_VERSION,
            "run_id": run_id,
            "helper_version": HELPER_VERSION,
            "layout": layout_name,
            "status": status,
            "exit_code": exit_code,
            "gate_passed": status == PASS,
            "warn_count": counts["warn_count"],
            "fail_count": counts["fail_count"],
            "unknown_count": counts["unknown_count"],
            "report_sha256": report["report_sha256"],
        }, exit_code

    if quiet:
        compact_checks = [
            {"id": c["id"], "status": c["status"], "reason": c.get("reason")}
            for c in checks
            if c.get("status") != PASS
        ]
        return {
            "schema_version": LINT_SCHEMA_VERSION,
            "run_id": run_id,
            "helper_version": HELPER_VERSION,
            "checked_at": checked_at,
            "layout": layout_name,
            "status": status,
            "exit_code": exit_code,
            "warn_count": counts["warn_count"],
            "fail_count": counts["fail_count"],
            "unknown_count": counts["unknown_count"],
            "not_configured_count": counts["not_configured_count"],
            "checks": compact_checks,
            "report_sha256": report["report_sha256"],
        }, exit_code

    return report, exit_code
