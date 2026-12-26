"""Pure layout table, root conflict detection, and AI-INDEX project parser (P2a).

Contract rules:
- Only parses declared layout roots and `AI-INDEX.md` — never creates directories,
  never scans the whole vault, never auto-merges or silently falls back on dual roots.
- Supported layouts: `legacy-public` (CLI alias `legacy`), `classic`, and `v2`.
- Actual content reads beyond `AI-INDEX.md` and writes/migrations belong to P4a/P2b/P3.

Stage boundary:
- `AI-INDEX.md` reads are wired through P4a `ops.safe_io.read_restricted_bytes`
  (component-wise link checks, hardlink rejection, and post-resolve zone verification).
- When `AI-INDEX.md` is absent, `detect_layout` reports layout recognition only
  (`index_present=False`, `entry_ready=False`, `reason="OK_LAYOUT_ONLY_INDEX_MISSING"`,
  diagnostic `INDEX_MISSING`). Absence is NOT a valid empty registration, and callers
  whose operations depend on the index MUST require `entry_ready is True`.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from urllib.parse import unquote

from . import (
    DEFAULT_GENERAL_READ_ZONES,
    FAIL,
    PASS,
    UNKNOWN,
    has_control_chars,
    is_reparse_or_link,
    is_unc_or_device_path,
    is_unsupported_windows_path_form,
    strip_link_target,
    validate_safe_dir,
)
from .safe_io import read_restricted_bytes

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
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_HEADING_PREFIX_RE = re.compile(r"^\d+(?:\.\d+)*\s*[.、)\]]?\s*")
_HEADING_TRAILING_PAREN_RE = re.compile(r"(?:（[^）]*）|\([^)]*\))\s*$")
_FROZEN_HEADING_RE = re.compile(
    r"^(?:已?冻结(?:项目|列表|区)?|frozen(?:\s+projects?)?)$",
    re.IGNORECASE,
)
_PROSE_CLAUSE_RE = re.compile(
    r"(?:例外|exception|说明|备注|描述|note|description)\s*[:：]\s*[^|；;\n]+",
    re.IGNORECASE,
)
_EXPLICIT_FROZEN_FIELD_RE = re.compile(
    r"^(?:状态|status)\s*[:：]\s*(?:已?冻结|frozen)$",
    re.IGNORECASE,
)
_FROZEN_CELL_RE = re.compile(r"^(?:已?冻结|frozen)$", re.IGNORECASE)
_LIST_BULLET_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_SEGMENT_SPLIT_RE = re.compile(r"[|；;，,（()）\[\]【】]+")
_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{3,}:?$")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")
_EXCEPTION_RE = re.compile(r"(?:例外|exception)\s*[:：]\s*([^|；;\n]+)", re.IGNORECASE)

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


def _is_frozen_heading(title: str) -> bool:
    """Match only agreed frozen-section headings (not general policy headings)."""
    cleaned = re.sub(r"\s+#+$", "", title.strip())
    cleaned = _HEADING_PREFIX_RE.sub("", cleaned)
    while True:
        stripped = _HEADING_TRAILING_PAREN_RE.sub("", cleaned).strip()
        if stripped == cleaned:
            break
        cleaned = stripped
    return bool(_FROZEN_HEADING_RE.match(cleaned))


def _strip_inline_code_spans(text: str) -> str:
    """Replace balanced equal-length backtick inline code spans with a single space."""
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


def _strip_non_status_spans(text: str) -> str:
    """Remove inline code, Markdown links, and prose/exception clauses before status matching."""
    cleaned = _strip_inline_code_spans(text)
    cleaned = _MD_LINK_RE.sub(" ; ", cleaned)
    cleaned = _PROSE_CLAUSE_RE.sub(" ; ", cleaned)
    return cleaned


def _has_explicit_frozen_status(line: str) -> bool:
    """Check standalone frozen status cells or fields only; never match inside prose/exceptions."""
    if line.startswith("|"):
        for raw_cell in line.strip("|").split("|"):
            cell = _strip_non_status_spans(raw_cell).strip()
            if _FROZEN_CELL_RE.match(cell):
                return True
            if any(_EXPLICIT_FROZEN_FIELD_RE.match(seg.strip()) for seg in _SEGMENT_SPLIT_RE.split(cell)):
                return True
        return False
    body = _LIST_BULLET_RE.sub("", line)
    cleaned = _strip_non_status_spans(body)
    return any(_EXPLICIT_FROZEN_FIELD_RE.match(seg.strip()) for seg in _SEGMENT_SPLIT_RE.split(cleaned))


def _is_table_separator_line(line: str) -> bool:
    if not line.startswith("|"):
        return False
    cells = [c.strip() for c in line.strip("|").split("|")]
    return bool(cells) and all(_TABLE_SEP_CELL_RE.match(c) for c in cells if c)


def _clean_index_link(raw_target: str) -> str | None:
    cleaned = strip_link_target(raw_target)
    if not cleaned or has_control_chars(cleaned):
        return None
    if cleaned.startswith("/") or cleaned.startswith("\\") or "\\" in cleaned or ":" in cleaned:
        return None
    decoded = unquote(cleaned)
    if not decoded or has_control_chars(decoded) or "\\" in decoded or ":" in decoded or decoded.startswith("/"):
        return None
    raw_parts = decoded.split("/")
    if any(seg in ("", "..") for seg in raw_parts):
        return None
    parts = [seg for seg in raw_parts if seg != "."]
    if not parts:
        return None
    return "/".join(parts)


def _classify_project_link(rel_posix: str) -> tuple[str, str, str, str] | None:
    """Classify a link under any layout's project root as `(layout, slug, role, rel_posix)`.

    Roles: `split_entry`, `single_entry`, `status_link`, `other_project_link`.
    Ordinary non-project document links return None.
    """
    parts = rel_posix.split("/")
    for root_name, lay in _PROJECT_ROOT_TO_LAYOUT:
        root_match = (parts[0].casefold() == root_name.casefold()) if os.name == "nt" else (parts[0] == root_name)
        if not root_match:
            continue
        if len(parts) == 3 and parts[2].casefold() == "readme.md":
            return lay, parts[1], "split_entry", rel_posix
        if len(parts) == 3 and parts[2].casefold() == "current.md":
            return lay, parts[1], "status_link", rel_posix
        if len(parts) == 2 and parts[1].casefold().endswith(".md") and parts[1].casefold() != "readme.md":
            return lay, parts[1][:-3], "single_entry", rel_posix
        if len(parts) >= 2:
            return lay, parts[1], "other_project_link", rel_posix
    return None


def _registration_signature(rec: dict[str, object]) -> tuple[object, ...]:
    return (
        rec["entry"],
        rec["kind"],
        rec["status"],
        rec["current"],
        tuple(rec["exceptions"]),  # type: ignore[arg-type]
    )


def parse_index_projects(
    index_text: str,
    layout: str,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Pure parser extracting registered projects and layout diagnostics from AI-INDEX.md."""
    records_by_id: dict[str, dict[str, object]] = {}
    conflicted_ids: set[str] = set()
    diagnostics: list[dict[str, object]] = []
    frozen_heading_level: int | None = None
    active_fence: tuple[str, int] | None = None

    def _mark_conflict(slug: str, diag: dict[str, object]) -> None:
        id_key = slug.casefold()
        conflicted_ids.add(id_key)
        records_by_id.pop(id_key, None)
        diagnostics.append(diag)

    for raw_line in index_text.splitlines():
        line = raw_line.strip()
        if active_fence is not None:
            fence_char, fence_len = active_fence
            if re.match(rf"^{re.escape(fence_char)}{{{fence_len},}}\s*$", line):
                active_fence = None
            continue
        if not line:
            continue
        m_fence = _FENCE_OPEN_RE.match(line)
        if m_fence:
            marker, info = m_fence.group(1), m_fence.group(2)
            # CommonMark §4.5: backtick fence info strings cannot contain backticks.
            if marker[0] != "`" or "`" not in info:
                active_fence = (marker[0], len(marker))
                continue

        m_head = _HEADING_RE.match(line)
        if m_head:
            level = len(m_head.group(1))
            title = m_head.group(2)
            if frozen_heading_level is not None and level <= frozen_heading_level:
                frozen_heading_level = None
            if frozen_heading_level is None and _is_frozen_heading(title):
                frozen_heading_level = level
            continue

        if _is_table_separator_line(line):
            continue

        scan_line = _strip_inline_code_spans(line)
        matched_links: list[tuple[str, str, str, str, str]] = []
        rejected_raw_links: list[str] = []
        unmatched_status_links: list[str] = []
        for m_link in _MD_LINK_RE.finditer(scan_line):
            link_label = m_link.group(1).strip()
            raw_target = m_link.group(2)
            rel_posix = _clean_index_link(raw_target)
            if rel_posix is None:
                rejected_raw_links.append(raw_target.strip())
                continue
            classified = _classify_project_link(rel_posix)
            if classified is None:
                if rel_posix.rsplit("/", 1)[-1].casefold() == "current.md":
                    unmatched_status_links.append(rel_posix)
                continue
            link_layout, slug, role, norm_rel = classified
            matched_links.append((link_layout, slug, role, norm_rel, link_label))

        if not matched_links:
            continue

        # Validate EVERY project-root link on the row (entries AND explicit CURRENT.md links)
        # before building any project record.
        row_layout_mismatch = False
        for link_layout, _slug, role, norm_rel, _label in matched_links:
            if link_layout != layout:
                row_layout_mismatch = True
                diagnostics.append(
                    {
                        "code": "INDEX_LAYOUT_MISMATCH",
                        "entry": norm_rel,
                        "expected_layout": layout,
                        "found_layout": link_layout,
                        "role": role,
                    }
                )
        if row_layout_mismatch:
            continue

        entry_links = [item for item in matched_links if item[2] in ("split_entry", "single_entry")]
        status_links = [item for item in matched_links if item[2] == "status_link"]
        if not entry_links:
            continue

        if rejected_raw_links or unmatched_status_links:
            bad_targets = sorted(set(rejected_raw_links + unmatched_status_links))
            for _e_lay, e_slug, _e_role, e_rel, _e_label in entry_links:
                _mark_conflict(
                    e_slug,
                    {
                        "code": "INDEX_REGISTRATION_CONFLICT",
                        "id": e_slug,
                        "detail": "invalid_or_rejected_link_on_registration_row",
                        "entries": sorted({e_rel, *bad_targets}),
                    },
                )
            continue

        status_by_slug: dict[str, str] = {}
        pairing_conflict = False
        if status_links:
            if len(entry_links) == 1:
                _e_lay, e_slug, e_role, e_rel, _e_label = entry_links[0]
                e_key = e_slug.casefold()
                for _s_lay, s_slug, _s_role, s_rel, _s_label in status_links:
                    if e_role != "split_entry" or s_slug.casefold() != e_key:
                        pairing_conflict = True
                        _mark_conflict(
                            e_slug,
                            {
                                "code": "INDEX_REGISTRATION_CONFLICT",
                                "id": e_slug,
                                "detail": "invalid_status_link_pairing",
                                "entries": sorted({e_rel, s_rel}),
                            },
                        )
                    else:
                        status_by_slug[e_key] = s_rel
            else:
                split_entries_by_key: dict[str, tuple[str, str]] = {}
                for _e_lay, e_slug, e_role, e_rel, _e_label in entry_links:
                    if e_role == "split_entry":
                        split_entries_by_key[e_slug.casefold()] = (e_slug, e_rel)
                for _s_lay, s_slug, _s_role, s_rel, _s_label in status_links:
                    s_key = s_slug.casefold()
                    target = split_entries_by_key.get(s_key)
                    if target is None:
                        pairing_conflict = True
                        _mark_conflict(
                            s_slug,
                            {
                                "code": "INDEX_REGISTRATION_CONFLICT",
                                "id": s_slug,
                                "detail": "invalid_status_link_pairing",
                                "entries": sorted({s_rel}),
                            },
                        )
                    else:
                        status_by_slug[s_key] = s_rel
        if pairing_conflict:
            continue

        row_status = "frozen" if (frozen_heading_level is not None or _has_explicit_frozen_status(line)) else "active"
        exc_match = _EXCEPTION_RE.search(scan_line)
        exceptions = [exc_match.group(1).strip()] if exc_match else []

        display_name: str | None = None
        if line.startswith("|"):
            cols = [c.strip() for c in line.strip("|").split("|")]
            if cols and cols[0] and not cols[0].startswith("---"):
                display_name = cols[0]

        for _e_lay, slug, role, norm_rel, link_label in entry_links:
            id_key = slug.casefold()
            if id_key in conflicted_ids:
                continue
            kind = "split" if role == "split_entry" else "single"
            if kind == "split":
                current_rel = status_by_slug.get(id_key, f"{norm_rel.rsplit('/', 1)[0]}/CURRENT.md")
            else:
                current_rel = norm_rel
            cand: dict[str, object] = {
                "id": slug,
                "name": display_name or link_label or slug,
                "kind": kind,
                "status": row_status,
                "entry": norm_rel,
                "current": current_rel,
                "exceptions": exceptions,
                "layout": layout,
            }
            existing = records_by_id.get(id_key)
            if existing is None:
                records_by_id[id_key] = cand
            elif _registration_signature(existing) != _registration_signature(cand):
                _mark_conflict(
                    slug,
                    {
                        "code": "INDEX_REGISTRATION_CONFLICT",
                        "id": slug,
                        "entries": sorted({str(existing["entry"]), str(cand["entry"])}),
                        "statuses": sorted({str(existing["status"]), str(cand["status"])}),
                    },
                )

    return list(records_by_id.values()), diagnostics


def _make_result(
    status: str,
    reason: str,
    *,
    layout: str | None = None,
    index_present: bool | None = None,
    entry_ready: bool = False,
    projects: list[dict[str, object]] | None = None,
    diagnostics: list[dict[str, object]] | None = None,
    missing_roots: list[str] | None = None,
) -> dict[str, object]:
    return {
        "schema": 1,
        "status": status,
        "reason": reason,
        "layout": layout,
        "index_present": index_present,
        "entry_ready": entry_ready,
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
    idx_raw, _idx_rel, idx_err = read_restricted_bytes(
        root,
        "AI-INDEX.md",
        allowed_zones=DEFAULT_GENERAL_READ_ZONES,
        max_bytes=_MAX_INDEX_BYTES,
    )
    if idx_err == "FILE_MISSING":
        diagnostics.append({"code": "INDEX_MISSING", "detail": "layout_recognized_only_index_absent"})
        return _make_result(
            PASS,
            "OK_LAYOUT_ONLY_INDEX_MISSING",
            layout=detected,
            index_present=False,
            entry_ready=False,
            projects=[],
            diagnostics=diagnostics,
        )
    if idx_err in ("UNSAFE_LINK_DETECTED", "HARDLINK_DETECTED", "PATH_ESCAPE"):
        return _make_result(
            FAIL,
            idx_err,
            layout=detected,
            index_present=True,
            entry_ready=False,
            diagnostics=diagnostics,
        )
    if idx_err in ("UNSAFE_FILE_TYPE", "FILE_TOO_LARGE"):
        return _make_result(
            FAIL,
            "INVALID_INDEX",
            layout=detected,
            index_present=True,
            entry_ready=False,
            diagnostics=diagnostics,
        )
    if idx_err is not None or idx_raw is None:
        return _make_result(
            UNKNOWN,
            "UNREADABLE_INDEX",
            layout=detected,
            index_present=True,
            entry_ready=False,
            diagnostics=diagnostics,
        )
    try:
        idx_text = idx_raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _make_result(
            UNKNOWN,
            "UNREADABLE_INDEX",
            layout=detected,
            index_present=True,
            entry_ready=False,
            diagnostics=diagnostics,
        )
    projects, idx_diags = parse_index_projects(idx_text, detected)
    diagnostics.extend(idx_diags)
    if any(d.get("code") == "INDEX_LAYOUT_MISMATCH" for d in idx_diags):
        return _make_result(
            FAIL,
            "INDEX_LAYOUT_MISMATCH",
            layout=detected,
            index_present=True,
            entry_ready=False,
            projects=projects,
            diagnostics=diagnostics,
        )
    if any(d.get("code") == "INDEX_REGISTRATION_CONFLICT" for d in idx_diags):
        return _make_result(
            FAIL,
            "INDEX_REGISTRATION_CONFLICT",
            layout=detected,
            index_present=True,
            entry_ready=False,
            projects=projects,
            diagnostics=diagnostics,
        )

    return _make_result(
        PASS,
        "OK",
        layout=detected,
        index_present=True,
        entry_ready=True,
        projects=projects,
        diagnostics=diagnostics,
    )
