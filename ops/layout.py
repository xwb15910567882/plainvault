"""Pure layout table, root conflict detection, and AI-INDEX project parser (P2a).

Contract rules:
- Only parses declared layout roots and `AI-INDEX.md` — never creates directories,
  never scans the whole vault, never auto-merges or silently falls back on dual roots.
- Supported layouts: `legacy-public` (CLI alias `legacy`), `classic`, and `v2`.
- Actual content reads beyond `AI-INDEX.md` and writes/migrations belong to P4a/P2b/P3.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from urllib.parse import unquote

from . import (
    FAIL,
    PASS,
    UNKNOWN,
    check_no_links_up_to,
    has_control_chars,
    is_reparse_or_link,
    is_unc_or_device_path,
    is_unsupported_windows_path_form,
    validate_safe_dir,
)

LAYOUT_LEGACY = "legacy-public"
LAYOUT_CLASSIC = "classic"
LAYOUT_V2 = "v2"

REQUESTED_LAYOUTS = ("auto", "legacy", LAYOUT_LEGACY, LAYOUT_CLASSIC, LAYOUT_V2)

HIDDEN_DIRS = frozenset({".agents", ".obsidian", ".stfolder", ".stversions", ".trash"})
PRIVATE_DIR_SEGMENTS = frozenset({"personal", "01-profile-个人档案"})
RESTRICTED_ARCHIVE_SEGMENTS = frozenset({"受限历史", "restricted-history"})

V2_ROOTS: dict[str, str] = {
    "profile": "01-Profile-个人档案",
    "projects": "02-Projects-项目",
    "inbox": "03-Inbox-收件箱",
    "archive": "04-Archive-归档",
    "system": "05-System-系统",
}

V2_SUBDIRS: dict[str, str] = {
    "candidates": "03-Inbox-收件箱/Candidates-候选",
    "pending": "03-Inbox-收件箱/Pending-待确认",
    "capture": "03-Inbox-收件箱/收集箱",
    "history": "04-Archive-归档/History-历史版本",
    "deploy": "04-Archive-归档/Deploy-系统部署",
    "restricted_history": "04-Archive-归档/受限历史",
    "scripts": "05-System-系统/scripts",
    "schemas": "05-System-系统/schemas",
    "sync": "05-System-系统/sync",
    "state": "05-System-系统/State-状态",
    "acceptance": "05-System-系统/Acceptance-验收",
    "longterm": "05-System-系统/LongTerm-长期信息档案",
    "templates": "05-System-系统/Templates-模板",
}

LEGACY_ROOTS: dict[str, str | None] = {
    "profile": "personal",
    "projects": "projects",
    "inbox": "inbox",
    "archive": None,
    "system": None,
    "templates": "templates",
}

CLASSIC_ROOTS: dict[str, str | None] = {
    "profile": None,
    "projects": "10-项目",
    "inbox": None,
    "archive": None,
    "system": None,
    "templates": None,
}

_REQUIRED_ROOTS: dict[str, tuple[str, ...]] = {
    LAYOUT_V2: tuple(V2_ROOTS.values()),
    LAYOUT_LEGACY: ("projects",),
    LAYOUT_CLASSIC: ("10-项目",),
}

_FAMILY_DIR_SETS: dict[str, dict[str, str]] = {
    LAYOUT_LEGACY: {
        "personal": "profile",
        "projects": "projects",
        "inbox": "inbox",
        "templates": "templates",
    },
    LAYOUT_CLASSIC: {
        "10-项目": "projects",
    },
    LAYOUT_V2: {v: k for k, v in V2_ROOTS.items()},
}

_MAX_INDEX_BYTES = 2 * 1024 * 1024
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")
_EXCEPTION_RE = re.compile(r"(?:例外|exception)\s*[:：]\s*([^|；;\n]+)", re.IGNORECASE)
_FROZEN_WORDS = ("冻结", "frozen")

_PROJECT_ROOT_TO_LAYOUT: tuple[tuple[str, str], ...] = (
    ("02-Projects-项目", LAYOUT_V2),
    ("projects", LAYOUT_LEGACY),
    ("10-项目", LAYOUT_CLASSIC),
)


def normalize_requested_layout(requested: str) -> str | None:
    """Normalize CLI layout alias (`legacy` -> `legacy-public`), returning None if invalid."""
    if not isinstance(requested, str):
        return None
    val = requested.strip().casefold()
    if val == "legacy":
        return LAYOUT_LEGACY
    if val in ("auto", LAYOUT_LEGACY, LAYOUT_CLASSIC, LAYOUT_V2):
        return val
    return None


def layout_roots(layout: str) -> dict[str, str | None]:
    """Return the logical-role -> vault-relative directory mapping for a layout."""
    if layout == LAYOUT_V2:
        return dict(V2_ROOTS)
    if layout == LAYOUT_LEGACY:
        return dict(LEGACY_ROOTS)
    if layout == LAYOUT_CLASSIC:
        return dict(CLASSIC_ROOTS)
    raise ValueError(f"unsupported layout: {layout}")


def layout_subdirs(layout: str) -> dict[str, str]:
    """Return optional standard subdirectories for a layout."""
    if layout == LAYOUT_V2:
        return dict(V2_SUBDIRS)
    return {}


def layout_user_file(layout: str) -> str | None:
    """Return vault-relative USER.md path for a layout (None for classic)."""
    if layout == LAYOUT_V2:
        return f"{V2_ROOTS['profile']}/USER.md"
    if layout == LAYOUT_LEGACY:
        return "personal/USER.md"
    return None


def _is_frozen_text(text: str) -> bool:
    low = text.casefold()
    return any(tok in low for tok in _FROZEN_WORDS)


def _clean_index_link(raw_target: str) -> str | None:
    cleaned = raw_target.strip()
    if cleaned.startswith("<") and cleaned.endswith(">"):
        cleaned = cleaned[1:-1].strip()
    for sep in ("#", "?"):
        pos = cleaned.find(sep)
        if pos != -1:
            cleaned = cleaned[:pos]
    if not cleaned or has_control_chars(cleaned):
        return None
    if cleaned.startswith("/") or cleaned.startswith("\\") or "\\" in cleaned or ":" in cleaned:
        return None
    decoded = unquote(cleaned)
    if not decoded or has_control_chars(decoded) or "\\" in decoded or ":" in decoded or decoded.startswith("/"):
        return None
    parts = decoded.split("/")
    if any(seg in ("", ".", "..") for seg in parts):
        return None
    return "/".join(parts)


def _match_project_entry(rel_posix: str) -> tuple[str, str, str, str] | None:
    """Match a normalized vault-relative link to `(layout, slug, kind, current_rel)`."""
    parts = rel_posix.split("/")
    for root_name, lay in _PROJECT_ROOT_TO_LAYOUT:
        if parts[0] != root_name:
            continue
        if len(parts) == 3 and parts[2] == "README.md":
            slug = parts[1]
            return lay, slug, "split", f"{root_name}/{slug}/CURRENT.md"
        if len(parts) == 2 and parts[1].casefold().endswith(".md") and parts[1].casefold() != "readme.md":
            slug = parts[1][:-3]
            return lay, slug, "single", rel_posix
    return None


def parse_index_projects(
    index_text: str,
    layout: str,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Pure parser extracting registered projects and layout diagnostics from AI-INDEX.md."""
    projects: list[dict[str, object]] = []
    diagnostics: list[dict[str, object]] = []
    seen_entries: set[str] = set()
    in_frozen_section = False

    for raw_line in index_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_head = _HEADING_RE.match(line)
        if m_head:
            in_frozen_section = _is_frozen_text(m_head.group(1))
            continue

        row_status = "frozen" if (in_frozen_section or _is_frozen_text(line)) else "active"
        # Distinguish explicit "active" marker in a table row only if not in a frozen section.
        if not in_frozen_section and re.search(r"(?:非冻结|活跃|active)", line, re.IGNORECASE) and not re.search(
            r"(?:已冻结|状态\s*[:：|]\s*冻结|\|\s*冻结\s*\||\bfrozen\b)", line, re.IGNORECASE
        ):
            row_status = "active"

        exc_match = _EXCEPTION_RE.search(line)
        exceptions = [exc_match.group(1).strip()] if exc_match else []

        # Track table name when present (`| name | ... |`).
        display_name: str | None = None
        if line.startswith("|"):
            cols = [c.strip() for c in line.strip("|").split("|")]
            if cols and cols[0] and not cols[0].startswith("---"):
                display_name = cols[0]

        for m_link in _MD_LINK_RE.finditer(line):
            link_label = m_link.group(1).strip()
            rel_posix = _clean_index_link(m_link.group(2))
            if rel_posix is None:
                continue
            matched = _match_project_entry(rel_posix)
            if matched is None:
                continue
            link_layout, slug, kind, current_rel = matched
            if link_layout != layout:
                diagnostics.append(
                    {
                        "code": "INDEX_LAYOUT_MISMATCH",
                        "entry": rel_posix,
                        "expected_layout": layout,
                        "found_layout": link_layout,
                    }
                )
                continue
            if rel_posix in seen_entries:
                continue
            seen_entries.add(rel_posix)
            projects.append(
                {
                    "id": slug,
                    "name": display_name or link_label or slug,
                    "kind": kind,
                    "status": row_status,
                    "entry": rel_posix,
                    "current": current_rel,
                    "exceptions": exceptions,
                    "layout": layout,
                }
            )

    return projects, diagnostics


def _make_result(
    status: str,
    reason: str,
    *,
    layout: str | None = None,
    projects: list[dict[str, object]] | None = None,
    diagnostics: list[dict[str, object]] | None = None,
    missing_roots: list[str] | None = None,
) -> dict[str, object]:
    return {
        "schema": 1,
        "status": status,
        "reason": reason,
        "layout": layout,
        "roots": layout_roots(layout) if layout in (LAYOUT_LEGACY, LAYOUT_CLASSIC, LAYOUT_V2) else {},
        "subdirs": layout_subdirs(layout) if layout in (LAYOUT_LEGACY, LAYOUT_CLASSIC, LAYOUT_V2) else {},
        "user_file": layout_user_file(layout) if layout in (LAYOUT_LEGACY, LAYOUT_CLASSIC, LAYOUT_V2) else None,
        "projects": projects if projects is not None else [],
        "diagnostics": diagnostics if diagnostics is not None else [],
        "missing_roots": missing_roots if missing_roots is not None else [],
    }


def _is_dir_empty(path: Path) -> bool:
    try:
        with os.scandir(path) as it:
            return not any(True for _ in it)
    except OSError:
        return False


def detect_layout(
    root_str: str,
    *,
    requested: str = "auto",
    legacy_only: bool = False,
) -> dict[str, object]:
    """Detect and strictly validate a vault's layout without modifying any files."""
    if is_unc_or_device_path(root_str):
        return _make_result(FAIL, "UNC_PATH_REJECTED")
    if is_unsupported_windows_path_form(root_str):
        return _make_result(FAIL, "UNSUPPORTED_PATH_FORM")

    norm_req = normalize_requested_layout(requested)
    if norm_req is None:
        return _make_result(FAIL, "INVALID_LAYOUT")

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        return _make_result(FAIL, root_err or "INVALID_DIRECTORY")

    # Build lookup from exact directory name (casefolded on Windows) -> (layout, role).
    hits_by_layout: dict[str, dict[str, str]] = {
        LAYOUT_LEGACY: {},
        LAYOUT_CLASSIC: {},
        LAYOUT_V2: {},
    }
    diagnostics: list[dict[str, object]] = []
    name_to_family: dict[str, tuple[str, str]] = {}
    for lay, mapping in _FAMILY_DIR_SETS.items():
        for dirname, role in mapping.items():
            key = dirname.casefold() if os.name == "nt" else dirname
            name_to_family[key] = (lay, role)

    try:
        with os.scandir(root) as entries:
            for entry in entries:
                ename = entry.name
                if ename in HIDDEN_DIRS:
                    continue
                lookup_key = ename.casefold() if os.name == "nt" else ename
                fam_info = name_to_family.get(lookup_key)
                if fam_info is None:
                    continue
                ep = Path(entry.path)
                if is_reparse_or_link(ep):
                    return _make_result(FAIL, "UNSAFE_LINK_DETECTED")
                try:
                    st = os.lstat(ep)
                except OSError:
                    return _make_result(UNKNOWN, "UNREADABLE_DIR")
                if not stat.S_ISDIR(st.st_mode):
                    diagnostics.append({"code": "NON_DIR_LAYOUT_ENTRY", "dir": ename})
                    continue
                lay, role = fam_info
                hits_by_layout[lay][role] = ename
                if _is_dir_empty(ep):
                    diagnostics.append({"code": "SUSPECTED_LEFTOVER_EMPTY_ROOT", "dir": ename})
    except OSError:
        return _make_result(UNKNOWN, "UNREADABLE_DIR")

    active_families = [lay for lay, roles in hits_by_layout.items() if roles]
    if not active_families:
        return _make_result(UNKNOWN, "LAYOUT_UNKNOWN", diagnostics=diagnostics)

    # Dual / mixed roots across families ALWAYS fail closed, even with explicit flags.
    if len(active_families) > 1:
        diagnostics.append({"code": "MIXED_LAYOUT_ROOTS", "families": sorted(active_families)})
        return _make_result(FAIL, "MIXED_LAYOUT_ROOTS", diagnostics=diagnostics)

    detected = active_families[0]
    if legacy_only and detected != LAYOUT_LEGACY:
        return _make_result(FAIL, "LEGACY_ONLY_REJECTED", layout=detected, diagnostics=diagnostics)

    if norm_req != "auto" and detected != norm_req:
        return _make_result(FAIL, "LAYOUT_MISMATCH", layout=detected, diagnostics=diagnostics)

    present_names = set(hits_by_layout[detected].values())
    present_folded = {n.casefold() for n in present_names} if os.name == "nt" else present_names
    missing: list[str] = []
    for req_name in _REQUIRED_ROOTS[detected]:
        chk = req_name.casefold() if os.name == "nt" else req_name
        if chk not in present_folded:
            missing.append(req_name)
    if missing:
        return _make_result(
            FAIL,
            "REQUIRED_ROOT_MISSING",
            layout=detected,
            diagnostics=diagnostics,
            missing_roots=sorted(missing),
        )

    projects: list[dict[str, object]] = []
    index_path = root / "AI-INDEX.md"
    link_err = check_no_links_up_to(root, index_path)
    if link_err is not None:
        return _make_result(FAIL, link_err, layout=detected, diagnostics=diagnostics)
    try:
        st_idx = os.lstat(index_path)
    except FileNotFoundError:
        st_idx = None
    except OSError:
        return _make_result(UNKNOWN, "UNREADABLE_INDEX", layout=detected, diagnostics=diagnostics)

    if st_idx is not None:
        if not stat.S_ISREG(st_idx.st_mode) or st_idx.st_size > _MAX_INDEX_BYTES:
            return _make_result(FAIL, "INVALID_INDEX", layout=detected, diagnostics=diagnostics)
        try:
            idx_text = index_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            return _make_result(UNKNOWN, "UNREADABLE_INDEX", layout=detected, diagnostics=diagnostics)
        projects, idx_diags = parse_index_projects(idx_text, detected)
        diagnostics.extend(idx_diags)
        if any(d.get("code") == "INDEX_LAYOUT_MISMATCH" for d in idx_diags):
            return _make_result(
                FAIL,
                "INDEX_LAYOUT_MISMATCH",
                layout=detected,
                projects=projects,
                diagnostics=diagnostics,
            )

    return _make_result(PASS, "OK", layout=detected, projects=projects, diagnostics=diagnostics)
