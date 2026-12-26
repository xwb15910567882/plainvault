"""Read-only vault health check (`python -B -m ops doctor`)."""

from __future__ import annotations

import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path

from offline.offline import snapshot as offline_snapshot

from . import (
    FAIL,
    NOT_CONFIGURED,
    PASS,
    UNKNOWN,
    WARN,
    aggregate_status,
    check_no_links_up_to,
    exit_code_for,
    is_reparse_or_link,
    is_unc_or_device_path,
    is_unsupported_windows_path_form,
    resolve_under_root,
    strip_link_target,
    validate_safe_dir,
    validate_safe_file,
)

CORE_ENTRIES = ("AGENTS.md", "AI-POLICY.md", "AI-INDEX.md")
BRIEF_START = "<!-- current-brief:start -->"
BRIEF_END = "<!-- current-brief:end -->"
MAX_CURRENT_LINES = 150
MAX_CURRENT_BYTES = 20480

# Exact, un-decoded allowlist of sibling package references used by the public sample AI-INDEX.md.
# These references are explicitly counted as `unverified_package_refs` (not verified outside ROOT).
ALLOWED_PACKAGE_SIBLING_LINKS = frozenset({
    "../docs/workflow.md",
    "../skills/knowledge-system-workflow/SKILL.md",
    "../skills/project-governance-workflow/SKILL.md",
})

_FENCE_RE = re.compile(r"(?ms)^(`{3,}|~{3,})[^\n]*\n.*?^\1[ \t]*$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]\r\n]*\]\((?:<([^<>\r\n]+)>|([^)\r\n]+))\)")
_EXTERNAL_SCHEME_RE = re.compile(r"^(?:https?|mailto):", re.I)
_SPLIT_PROJECT_ENTRY_RE = re.compile(r"^(?:projects|10-项目|02-Projects-项目)/([^/]+)/README\.md$")
_SINGLE_PROJECT_ENTRY_RE = re.compile(r"^(?:projects|10-项目|02-Projects-项目)/([^/]+\.md)$")
_MAX_READ_BYTES = 2 * 1024 * 1024


def _strip_code(text: str) -> str:
    without_fences = _FENCE_RE.sub("", text)
    return _INLINE_CODE_RE.sub("", without_fences)


def _extract_links(text: str) -> list[str]:
    stripped = _strip_code(text)
    links: list[str] = []
    for angle, plain in _MD_LINK_RE.findall(stripped):
        raw = angle if angle else plain
        links.append(raw.strip())
    return links


def _read_regular_utf8(path: Path) -> tuple[bytes | None, str | None, str | None]:
    """Read a regular non-link UTF-8 file. Returns (raw_bytes, text, error_code)."""
    if is_reparse_or_link(path):
        return None, None, "UNSAFE_LINK_DETECTED"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, None, "FILE_MISSING"
    except OSError:
        return None, None, "UNREADABLE_FILE"
    if not stat.S_ISREG(st.st_mode):
        return None, None, "UNSAFE_FILE_TYPE"
    if st.st_size > _MAX_READ_BYTES:
        return None, None, "FILE_TOO_LARGE"
    try:
        raw = path.read_bytes()
    except OSError:
        return None, None, "UNREADABLE_FILE"
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, None, "UNREADABLE_FILE"
    return raw, text, None


def _is_external_or_anchor(raw_target: str) -> bool:
    trimmed = raw_target.strip()
    if trimmed.startswith("<") and trimmed.endswith(">"):
        trimmed = trimmed[1:-1].strip()
    if not trimmed or trimmed.startswith("#"):
        return True
    return bool(_EXTERNAL_SCHEME_RE.match(trimmed))


def _is_allowed_package_sibling_link(raw_target: str) -> bool:
    """Match only the exact, un-decoded allowlist of sibling package references."""
    cleaned = strip_link_target(raw_target)
    return cleaned in ALLOWED_PACKAGE_SIBLING_LINKS


def _check_core_entries(root: Path) -> tuple[dict, str | None]:
    missing = 0
    unsafe = 0
    unreadable = 0
    index_text: str | None = None
    for name in CORE_ENTRIES:
        target = root / name
        link_err = check_no_links_up_to(root, target)
        if link_err is not None:
            unsafe += 1
            continue
        _raw, text, err = _read_regular_utf8(target)
        if err == "FILE_MISSING":
            missing += 1
        elif err in ("UNSAFE_LINK_DETECTED", "UNSAFE_FILE_TYPE"):
            unsafe += 1
        elif err is not None:
            unreadable += 1
        elif name == "AI-INDEX.md":
            index_text = text

    counts = {
        "checked": len(CORE_ENTRIES),
        "missing": missing,
        "unsafe": unsafe,
        "unreadable": unreadable,
    }
    if unsafe:
        return {"id": "core.entries", "status": FAIL, "reason": "UNSAFE_LINK_DETECTED", "counts": counts}, index_text
    if missing:
        return {"id": "core.entries", "status": FAIL, "reason": "CORE_ENTRY_MISSING", "counts": counts}, index_text
    if unreadable:
        return {"id": "core.entries", "status": UNKNOWN, "reason": "UNREADABLE_FILE", "counts": counts}, index_text
    return {"id": "core.entries", "status": PASS, "reason": "OK", "counts": counts}, index_text


def _discover_projects(
    root: Path,
    index_text: str | None,
) -> tuple[dict, list[Path], list[Path]]:
    """Parse AI-INDEX.md for registered split and single-page projects.

    Split projects require README.md, CURRENT.md, and DECISIONS.md.
    Returns (check_dict, split_current_rels, project_doc_rels).
    """
    if index_text is None:
        return (
            {
                "id": "projects.index",
                "status": UNKNOWN,
                "reason": "INDEX_UNAVAILABLE",
                "counts": {"registered": 0, "split": 0, "single": 0, "missing": 0, "unsafe": 0, "escaped": 0, "unreadable": 0},
            },
            [],
            [],
        )

    split_dirs: dict[str, Path] = {}
    single_files: dict[str, Path] = {}
    unsafe = 0
    escaped = 0

    for raw_target in _extract_links(index_text):
        if _is_external_or_anchor(raw_target):
            continue
        if _is_allowed_package_sibling_link(raw_target):
            continue
        resolved, err = resolve_under_root(root, Path("AI-INDEX.md"), raw_target)
        if err == "PATH_ESCAPE":
            escaped += 1
            continue
        if err == "UNSAFE_LINK_DETECTED":
            unsafe += 1
            continue
        if err is not None or resolved is None:
            continue
        rel_posix = resolved.relative_to(root).as_posix()
        m_split = _SPLIT_PROJECT_ENTRY_RE.match(rel_posix)
        if m_split:
            dir_rel = rel_posix.rsplit("/README.md", 1)[0]
            split_dirs[dir_rel] = Path(dir_rel)
            continue
        m_single = _SINGLE_PROJECT_ENTRY_RE.match(rel_posix)
        if m_single:
            single_files[rel_posix] = Path(rel_posix)

    missing = 0
    unreadable = 0
    split_current_rels: list[Path] = []
    project_doc_rels: list[Path] = []

    for proj_dir_rel in sorted(split_dirs.values(), key=lambda p: p.as_posix()):
        readme_rel = proj_dir_rel / "README.md"
        current_rel = proj_dir_rel / "CURRENT.md"
        decisions_rel = proj_dir_rel / "DECISIONS.md"

        # Per vault/AI-POLICY.md, split projects require all three core files.
        for required_rel in (readme_rel, current_rel, decisions_rel):
            link_err = check_no_links_up_to(root, root / required_rel)
            if link_err is not None:
                unsafe += 1
                continue
            _raw, _text, err = _read_regular_utf8(root / required_rel)
            if err == "FILE_MISSING":
                missing += 1
            elif err in ("UNSAFE_LINK_DETECTED", "UNSAFE_FILE_TYPE"):
                unsafe += 1
            elif err is not None:
                unreadable += 1
            else:
                project_doc_rels.append(required_rel)
                if required_rel == current_rel:
                    split_current_rels.append(current_rel)

    for single_rel in sorted(single_files.values(), key=lambda p: p.as_posix()):
        link_err = check_no_links_up_to(root, root / single_rel)
        if link_err is not None:
            unsafe += 1
            continue
        _raw, _text, err = _read_regular_utf8(root / single_rel)
        if err == "FILE_MISSING":
            missing += 1
        elif err in ("UNSAFE_LINK_DETECTED", "UNSAFE_FILE_TYPE"):
            unsafe += 1
        elif err is not None:
            unreadable += 1
        else:
            project_doc_rels.append(single_rel)

    registered = len(split_dirs) + len(single_files)
    counts = {
        "registered": registered,
        "split": len(split_dirs),
        "single": len(single_files),
        "missing": missing,
        "unsafe": unsafe,
        "escaped": escaped,
        "unreadable": unreadable,
    }
    if unsafe:
        return {"id": "projects.index", "status": FAIL, "reason": "UNSAFE_LINK_DETECTED", "counts": counts}, split_current_rels, project_doc_rels
    if escaped:
        return {"id": "projects.index", "status": FAIL, "reason": "PATH_ESCAPE", "counts": counts}, split_current_rels, project_doc_rels
    if missing:
        return {"id": "projects.index", "status": FAIL, "reason": "PROJECT_ENTRY_MISSING", "counts": counts}, split_current_rels, project_doc_rels
    if registered == 0:
        return {"id": "projects.index", "status": FAIL, "reason": "NO_REGISTERED_PROJECTS", "counts": counts}, split_current_rels, project_doc_rels
    if unreadable:
        return {"id": "projects.index", "status": UNKNOWN, "reason": "UNREADABLE_FILE", "counts": counts}, split_current_rels, project_doc_rels
    return {"id": "projects.index", "status": PASS, "reason": "OK", "counts": counts}, split_current_rels, project_doc_rels


def _check_links(root: Path, index_text: str | None, project_doc_rels: list[Path]) -> dict:
    if index_text is None:
        return {
            "id": "projects.links",
            "status": UNKNOWN,
            "reason": "INDEX_UNAVAILABLE",
            "counts": {
                "checked": 0,
                "broken": 0,
                "escaped": 0,
                "unsafe": 0,
                "unreadable": 0,
                "skipped_external": 0,
                "unverified_package_refs": 0,
            },
        }

    checked = 0
    broken = 0
    escaped = 0
    unsafe = 0
    unreadable = 0
    skipped_external = 0
    unverified_package_refs = 0

    def _audit_target(base_rel: Path, raw_target: str, allow_pkg_sibling: bool) -> None:
        nonlocal checked, broken, escaped, unsafe, unreadable, skipped_external, unverified_package_refs
        if _is_external_or_anchor(raw_target):
            skipped_external += 1
            return
        if allow_pkg_sibling and _is_allowed_package_sibling_link(raw_target):
            unverified_package_refs += 1
            return
        checked += 1
        resolved, err = resolve_under_root(root, base_rel, raw_target)
        if err == "PATH_ESCAPE":
            escaped += 1
            return
        if err == "UNSAFE_LINK_DETECTED":
            unsafe += 1
            return
        if err is not None or resolved is None:
            broken += 1
            return
        try:
            if not resolved.exists():
                broken += 1
                return
            if is_reparse_or_link(resolved):
                unsafe += 1
                return
            st = os.lstat(resolved)
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                unsafe += 1
        except OSError:
            unreadable += 1

    # Check AI-INDEX.md links (never read personal/ contents).
    for raw_target in _extract_links(index_text):
        _audit_target(Path("AI-INDEX.md"), raw_target, allow_pkg_sibling=True)

    # Check all explicit relative Markdown links inside registered project files.
    for doc_rel in sorted(project_doc_rels, key=lambda p: p.as_posix()):
        _raw, doc_text, err = _read_regular_utf8(root / doc_rel)
        if err == "UNSAFE_LINK_DETECTED" or err == "UNSAFE_FILE_TYPE":
            unsafe += 1
            continue
        if err is not None or doc_text is None:
            unreadable += 1
            continue
        for raw_target in _extract_links(doc_text):
            _audit_target(doc_rel, raw_target, allow_pkg_sibling=False)

    counts = {
        "checked": checked,
        "broken": broken,
        "escaped": escaped,
        "unsafe": unsafe,
        "unreadable": unreadable,
        "skipped_external": skipped_external,
        "unverified_package_refs": unverified_package_refs,
    }
    if unsafe:
        return {"id": "projects.links", "status": FAIL, "reason": "UNSAFE_LINK_DETECTED", "counts": counts}
    if escaped:
        return {"id": "projects.links", "status": FAIL, "reason": "PATH_ESCAPE", "counts": counts}
    if broken:
        return {"id": "projects.links", "status": FAIL, "reason": "BROKEN_LINK", "counts": counts}
    if unreadable:
        return {"id": "projects.links", "status": UNKNOWN, "reason": "UNREADABLE_FILE", "counts": counts}
    return {"id": "projects.links", "status": PASS, "reason": "OK", "counts": counts}


def _check_briefs(root: Path, split_current_rels: list[Path]) -> dict:
    if not split_current_rels:
        return {
            "id": "projects.brief",
            "status": NOT_CONFIGURED,
            "reason": "NO_SPLIT_CURRENT",
            "counts": {"checked": 0, "invalid": 0, "long": 0, "unsafe": 0, "unreadable": 0},
        }

    invalid = 0
    long_count = 0
    unsafe = 0
    unreadable = 0

    for current_rel in sorted(split_current_rels, key=lambda p: p.as_posix()):
        raw, text, err = _read_regular_utf8(root / current_rel)
        if err in ("UNSAFE_LINK_DETECTED", "UNSAFE_FILE_TYPE"):
            unsafe += 1
            continue
        if err is not None or raw is None or text is None:
            unreadable += 1
            continue
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if normalized.count(BRIEF_START) != 1 or normalized.count(BRIEF_END) != 1:
            invalid += 1
            continue
        match = re.search(rf"(?ms)^{re.escape(BRIEF_START)}\n(.*?)\n{re.escape(BRIEF_END)}$", normalized)
        if not match or not match[1].strip():
            invalid += 1
            continue
        if len(normalized.splitlines()) > MAX_CURRENT_LINES or len(raw) > MAX_CURRENT_BYTES:
            long_count += 1

    counts = {
        "checked": len(split_current_rels),
        "invalid": invalid,
        "long": long_count,
        "unsafe": unsafe,
        "unreadable": unreadable,
    }
    if unsafe:
        return {"id": "projects.brief", "status": FAIL, "reason": "UNSAFE_LINK_DETECTED", "counts": counts}
    if invalid:
        return {"id": "projects.brief", "status": FAIL, "reason": "INVALID_CURRENT_MARKERS", "counts": counts}
    if unreadable:
        return {"id": "projects.brief", "status": UNKNOWN, "reason": "UNREADABLE_FILE", "counts": counts}
    if long_count:
        return {"id": "projects.brief", "status": WARN, "reason": "LONG_CURRENT", "counts": counts}
    return {"id": "projects.brief", "status": PASS, "reason": "OK", "counts": counts}


def _check_snapshot(
    snapshot_report: str | None,
    snapshot_source: str | None,
    snapshot_days: int,
    snapshot_now: datetime | None,
) -> dict:
    if snapshot_report is None and snapshot_source is None:
        return {
            "id": "snapshot.report",
            "status": NOT_CONFIGURED,
            "reason": "SNAPSHOT_NOT_CONFIGURED",
            "counts": {"checked": 0},
        }
    report_path, path_err = validate_safe_file(snapshot_report or "")
    if path_err in ("UNC_PATH_REJECTED", "UNSAFE_LINK_DETECTED", "UNSUPPORTED_PATH_FORM"):
        return {
            "id": "snapshot.report",
            "status": FAIL,
            "reason": path_err,
            "counts": {"checked": 0},
        }
    if path_err is not None or report_path is None:
        return {
            "id": "snapshot.report",
            "status": UNKNOWN,
            "reason": "SNAPSHOT_REPORT_UNREADABLE",
            "counts": {"checked": 0},
        }
    _raw, text, err = _read_regular_utf8(report_path)
    if err is not None or text is None:
        return {
            "id": "snapshot.report",
            "status": FAIL if err == "UNSAFE_LINK_DETECTED" else UNKNOWN,
            "reason": err if err == "UNSAFE_LINK_DETECTED" else "SNAPSHOT_REPORT_UNREADABLE",
            "counts": {"checked": 0},
        }
    try:
        parsed = json.loads(text)
        now = snapshot_now if snapshot_now is not None else datetime.now(timezone.utc)
        code = offline_snapshot(parsed, snapshot_source or "", snapshot_days, now)
    except (ValueError, KeyError, TypeError, OverflowError):
        return {
            "id": "snapshot.report",
            "status": UNKNOWN,
            "reason": "UNKNOWN",
            "counts": {"checked": 0},
        }

    status_map = {
        "RECENT_REPORT": PASS,
        "STALE": WARN,
        "SNAPSHOT_ERRORS": FAIL,
        "NO_SNAPSHOT": FAIL,
        "UNKNOWN": UNKNOWN,
    }
    return {
        "id": "snapshot.report",
        "status": status_map.get(code, UNKNOWN),
        "reason": code,
        "counts": {"checked": 1},
    }


def _lexical_path_error(path_str: str) -> str | None:
    if is_unc_or_device_path(path_str):
        return "UNC_PATH_REJECTED"
    if is_unsupported_windows_path_form(path_str):
        return "UNSUPPORTED_PATH_FORM"
    return None


def run_doctor(
    root_str: str,
    *,
    snapshot_report: str | None = None,
    snapshot_source: str | None = None,
    snapshot_days: int = 7,
    snapshot_now: datetime | None = None,
) -> tuple[dict, int]:
    """Run read-only health checks on an explicit vault root.

    Returns (result_dict, exit_code). Output contains only stable ids,
    status/reason codes, and integer counts — never file contents, filenames,
    or absolute paths.
    """
    # Lexical preflight across ALL explicit path arguments before any filesystem IO.
    root_lex_err = _lexical_path_error(root_str)
    snap_lex_err = _lexical_path_error(snapshot_report) if snapshot_report is not None else None
    if root_lex_err is not None or snap_lex_err is not None:
        if snapshot_report is None and snapshot_source is None:
            snap_check = {
                "id": "snapshot.report",
                "status": NOT_CONFIGURED,
                "reason": "SNAPSHOT_NOT_CONFIGURED",
                "counts": {"checked": 0},
            }
        elif snap_lex_err is not None:
            snap_check = {
                "id": "snapshot.report",
                "status": FAIL,
                "reason": snap_lex_err,
                "counts": {"checked": 0},
            }
        else:
            snap_check = {
                "id": "snapshot.report",
                "status": UNKNOWN,
                "reason": "PREFLIGHT_ABORTED",
                "counts": {"checked": 0},
            }
        checks = [
            {
                "id": "core.entries",
                "status": FAIL if root_lex_err is not None else UNKNOWN,
                "reason": root_lex_err if root_lex_err is not None else "PREFLIGHT_ABORTED",
                "counts": {"checked": 0},
            },
            {"id": "projects.brief", "status": UNKNOWN, "reason": "PREFLIGHT_ABORTED", "counts": {"checked": 0}},
            {"id": "projects.index", "status": UNKNOWN, "reason": "PREFLIGHT_ABORTED", "counts": {"registered": 0}},
            {"id": "projects.links", "status": UNKNOWN, "reason": "PREFLIGHT_ABORTED", "counts": {"checked": 0}},
            snap_check,
        ]
        checks.sort(key=lambda item: item["id"])
        overall = aggregate_status(checks)
        return {"schema": 1, "status": overall, "checks": checks}, exit_code_for(overall)

    root, root_err = validate_safe_dir(root_str)
    snap_check = _check_snapshot(snapshot_report, snapshot_source, snapshot_days, snapshot_now)

    if root_err is not None or root is None:
        checks = [
            {"id": "core.entries", "status": FAIL, "reason": root_err or "INVALID_DIRECTORY", "counts": {"checked": 0}},
            {"id": "projects.brief", "status": UNKNOWN, "reason": "PREFLIGHT_ABORTED", "counts": {"checked": 0}},
            {"id": "projects.index", "status": UNKNOWN, "reason": "INDEX_UNAVAILABLE", "counts": {"registered": 0}},
            {"id": "projects.links", "status": UNKNOWN, "reason": "INDEX_UNAVAILABLE", "counts": {"checked": 0}},
            snap_check,
        ]
        checks.sort(key=lambda item: item["id"])
        overall = aggregate_status(checks)
        return {"schema": 1, "status": overall, "checks": checks}, exit_code_for(overall)

    core_check, index_text = _check_core_entries(root)
    index_check, split_current_rels, project_doc_rels = _discover_projects(root, index_text)
    links_check = _check_links(root, index_text, project_doc_rels)
    brief_check = _check_briefs(root, split_current_rels)

    checks = [core_check, index_check, links_check, brief_check, snap_check]
    checks.sort(key=lambda item: item["id"])
    overall = aggregate_status(checks)
    return {"schema": 1, "status": overall, "checks": checks}, exit_code_for(overall)
