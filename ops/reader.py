"""Project-scoped read-only outline, exact section read, and bounded search (P4b, C05/R2/R6).

Contract rules (Codex P0 Contract 4):
- Every call requires an explicit vault `--root` and single-segment registered active `--project`.
- Project authorization uses platform path semantics (`os.path.normcase`, `is_within_root`,
  `os.path.samefile`) on resolved targets — NEVER `casefold()` string-prefix matching
  (preventing e.g. `strasse` from reading `straße`).
- Accepts project-relative `--file` paths (primary contract form, e.g. `README.md`, `docs/guide.md`)
  and vault-relative compatible paths verified against the exact resolved project scope.
- `outline` enforces a strict 64 KiB UTF-8 JSON output budget, truncating at whole heading items.
- `read-section` performs EXACT heading matching only (NO automatic prefix fallback).
- `search` enforces max file size 5,000,000 B (oversized files skipped & counted),
  max 50 hits, max 240 chars per snippet, and distinguishes `snippet_truncated` from
  `hit_limit_reached` (early stop sets `coverage_complete=False`).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import (
    FAIL,
    PASS,
    exit_code_for,
    has_control_chars,
    is_unc_or_device_path,
    is_unsupported_windows_path_form,
    is_within_root,
    validate_project_id,
    validate_safe_dir,
    validate_vault_relative_path,
)
from .layout import detect_layout
from .safe_io import read_restricted_bytes, resolve_vault_target, safe_walk_files

MAX_FILE_BYTES = 5_000_000
MAX_OUTPUT_BYTES = 65_536
MAX_SEARCH_HITS = 50
MAX_SNIPPET_CHARS = 240
_PROJECT_ZONE = frozenset({"projects"})
_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


def _fail(reason: str, **extra: object) -> tuple[dict[str, object], int]:
    payload: dict[str, object] = {"schema": 1, "status": FAIL, "reason": reason}
    payload.update(extra)
    return payload, exit_code_for(FAIL)


def _strip_atx_closing_hashes(title: str) -> str:
    return re.sub(r"\s+#+$", "", title.strip())


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool, int]:
    raw = text.encode("utf-8")
    total = len(raw)
    if total <= max_bytes:
        return text, False, total
    clipped = raw[:max_bytes].decode("utf-8", errors="ignore")
    return clipped, True, total


def _authorize_project(
    root_str: str,
    project_id: str,
    *,
    requested_layout: str = "auto",
    legacy_only: bool = False,
) -> tuple[Path | None, dict[str, object] | None, Path | None, dict[str, object] | None, dict[str, object] | None, int]:
    if is_unc_or_device_path(root_str):
        err_p, code = _fail("UNC_PATH_REJECTED")
        return None, None, None, None, err_p, code
    if is_unsupported_windows_path_form(root_str):
        err_p, code = _fail("UNSUPPORTED_PATH_FORM")
        return None, None, None, None, err_p, code
    id_err = validate_project_id(project_id)
    if id_err is not None:
        err_p, code = _fail(id_err)
        return None, None, None, None, err_p, code

    layout_res = detect_layout(root_str, requested=requested_layout, legacy_only=legacy_only)
    if layout_res["status"] != PASS:
        status = str(layout_res["status"])
        return None, None, None, None, {"schema": 1, "status": status, "reason": str(layout_res["reason"])}, exit_code_for(status)
    if not layout_res.get("entry_ready"):
        err_p, code = _fail("INDEX_MISSING")
        return None, None, None, None, err_p, code

    proj: dict[str, object] | None = None
    target_key = os.path.normcase(project_id)
    for item in layout_res.get("projects", []):  # type: ignore[union-attr]
        if os.path.normcase(str(item.get("id", ""))) == target_key:
            proj = item
            break
    if proj is None:
        err_p, code = _fail("PROJECT_NOT_REGISTERED")
        return None, None, None, None, err_p, code
    if proj.get("status") == "frozen":
        err_p, code = _fail("PROJECT_FROZEN")
        return None, None, None, None, err_p, code

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        err_p, code = _fail(root_err or "INVALID_DIRECTORY")
        return None, None, None, None, err_p, code

    proj_entry_resolved, _entry_rel, entry_err = resolve_vault_target(
        root, str(proj["entry"]), allowed_zones=_PROJECT_ZONE, expect_dir=False, reject_hardlinks=True
    )
    if entry_err is not None or proj_entry_resolved is None:
        err_p, code = _fail(entry_err or "PROJECT_ENTRY_UNVERIFIED")
        return None, None, None, None, err_p, code

    return root, proj, proj_entry_resolved, layout_res, None, 0


def _authorize_project_file(
    root: Path,
    proj: dict[str, object],
    proj_entry_resolved: Path,
    layout_res: dict[str, object],
    file_rel: str,
) -> tuple[str | None, str | None]:
    rel_path, rel_err = validate_vault_relative_path(file_rel)
    if rel_err is not None or rel_path is None:
        return None, rel_err or "PATH_ESCAPE"

    norm_input = rel_path.as_posix()
    proj_root_rel = layout_res.get("roots", {}).get("projects")  # type: ignore[union-attr]
    is_vault_rel = False
    if isinstance(proj_root_rel, str) and proj_root_rel:
        first_seg = rel_path.parts[0]
        if os.path.normcase(first_seg) == os.path.normcase(proj_root_rel):
            is_vault_rel = True

    entry_rel = str(proj["entry"])
    if is_vault_rel:
        candidate_rel = norm_input
    elif proj["kind"] == "single":
        # Single-page project accepts its own basename (e.g. `reading-plan.md`).
        if os.path.normcase(norm_input) != os.path.normcase(Path(entry_rel).name):
            return None, "OUTSIDE_PROJECT_SCOPE"
        candidate_rel = entry_rel
    else:
        proj_dir_rel = entry_rel.rsplit("/", 1)[0]
        candidate_rel = f"{proj_dir_rel}/{norm_input}"

    resolved_target, norm_resolved, res_err = resolve_vault_target(
        root, candidate_rel, allowed_zones=_PROJECT_ZONE, expect_dir=False, reject_hardlinks=True
    )
    if res_err is not None or resolved_target is None or norm_resolved is None:
        return None, res_err or "OUTSIDE_PROJECT_SCOPE"

    if proj["kind"] == "single":
        try:
            same = os.path.samefile(resolved_target, proj_entry_resolved)
        except OSError:
            return None, "UNREADABLE_FILE"
        if not same:
            return None, "OUTSIDE_PROJECT_SCOPE"
        return norm_resolved, None

    proj_dir_resolved = proj_entry_resolved.parent
    if not is_within_root(proj_dir_resolved, resolved_target):
        return None, "OUTSIDE_PROJECT_SCOPE"
    return norm_resolved, None


def _parse_headings(text: str) -> list[dict[str, object]]:
    """Parse Markdown ATX headings ignoring fenced code blocks, computing line ranges & UTF-8 bytes."""
    lines = text.splitlines(keepends=True)
    raw_heads: list[tuple[int, str, int]] = []
    active_fence: tuple[str, int] | None = None

    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if active_fence is not None:
            fence_char, fence_len = active_fence
            if re.match(rf"^{re.escape(fence_char)}{{{fence_len},}}\s*$", stripped):
                active_fence = None
            continue
        m_fence = _FENCE_OPEN_RE.match(stripped)
        if m_fence:
            marker, info = m_fence.group(1), m_fence.group(2)
            if marker[0] != "`" or "`" not in info:
                active_fence = (marker[0], len(marker))
                continue
        m_head = _HEADING_RE.match(stripped)
        if m_head:
            level = len(m_head.group(1))
            title = _strip_atx_closing_hashes(m_head.group(2))
            raw_heads.append((level, title, idx + 1))

    total_lines = len(lines)
    out: list[dict[str, object]] = []
    for pos, (level, title, start_line) in enumerate(raw_heads):
        end_line = total_lines
        for n_level, _n_title, n_start in raw_heads[pos + 1 :]:
            if n_level <= level:
                end_line = n_start - 1
                break
        section_text = "".join(lines[start_line - 1 : end_line])
        out.append(
            {
                "level": level,
                "title": title,
                "start_line": start_line,
                "end_line": end_line,
                "bytes": len(section_text.encode("utf-8")),
            }
        )
    return out


def _serialized_len(payload: dict[str, object]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def run_outline(
    root_str: str,
    project_id: str,
    file_rel: str,
    *,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
    requested_layout: str = "auto",
    legacy_only: bool = False,
) -> tuple[dict[str, object], int]:
    """Return heading outline for one authorized file inside an active registered project."""
    limit = min(max(128, int(max_output_bytes)), MAX_OUTPUT_BYTES)
    root, proj, proj_entry_resolved, layout_res, err_p, code = _authorize_project(
        root_str, project_id, requested_layout=requested_layout, legacy_only=legacy_only
    )
    if err_p is not None or root is None or proj is None or proj_entry_resolved is None or layout_res is None:
        return err_p or {"schema": 1, "status": FAIL, "reason": "UNKNOWN"}, code

    scoped_rel, scope_err = _authorize_project_file(root, proj, proj_entry_resolved, layout_res, file_rel)
    if scope_err is not None or scoped_rel is None:
        return _fail(scope_err or "OUTSIDE_PROJECT_SCOPE")

    raw, norm_rel, read_err = read_restricted_bytes(
        root, scoped_rel, allowed_zones=_PROJECT_ZONE, max_bytes=MAX_FILE_BYTES
    )
    if read_err is not None or raw is None or norm_rel is None:
        return _fail(read_err or "UNREADABLE_FILE")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _fail("UNREADABLE_FILE")

    all_headings = _parse_headings(text)
    total_headings = len(all_headings)
    kept: list[dict[str, object]] = []
    truncated = False

    for h in all_headings:
        kept.append(h)
        candidate: dict[str, object] = {
            "schema": 1,
            "status": PASS,
            "reason": "OK",
            "project": str(proj["id"]),
            "file_rel": norm_rel,
            "headings": kept,
            "total_headings": total_headings,
            "returned_headings": len(kept),
            "truncated": len(kept) < total_headings,
        }
        if _serialized_len(candidate) > limit:
            kept.pop()
            truncated = True
            break

    payload: dict[str, object] = {
        "schema": 1,
        "status": PASS,
        "reason": "OK",
        "project": str(proj["id"]),
        "file_rel": norm_rel,
        "headings": kept,
        "total_headings": total_headings,
        "returned_headings": len(kept),
        "truncated": truncated or (len(kept) < total_headings),
    }
    return payload, exit_code_for(PASS)


def run_read_section(
    root_str: str,
    project_id: str,
    file_rel: str,
    heading: str,
    *,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
    requested_layout: str = "auto",
    legacy_only: bool = False,
) -> tuple[dict[str, object], int]:
    """Read one section by EXACT heading match (no automatic prefix fallback)."""
    if not isinstance(heading, str) or not heading.strip() or has_control_chars(heading):
        return _fail("INVALID_HEADING")
    limit = min(max(1, int(max_output_bytes)), MAX_OUTPUT_BYTES)

    root, proj, proj_entry_resolved, layout_res, err_p, code = _authorize_project(
        root_str, project_id, requested_layout=requested_layout, legacy_only=legacy_only
    )
    if err_p is not None or root is None or proj is None or proj_entry_resolved is None or layout_res is None:
        return err_p or {"schema": 1, "status": FAIL, "reason": "UNKNOWN"}, code

    scoped_rel, scope_err = _authorize_project_file(root, proj, proj_entry_resolved, layout_res, file_rel)
    if scope_err is not None or scoped_rel is None:
        return _fail(scope_err or "OUTSIDE_PROJECT_SCOPE")

    raw, norm_rel, read_err = read_restricted_bytes(
        root, scoped_rel, allowed_zones=_PROJECT_ZONE, max_bytes=MAX_FILE_BYTES
    )
    if read_err is not None or raw is None or norm_rel is None:
        return _fail(read_err or "UNREADABLE_FILE")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _fail("UNREADABLE_FILE")

    target_title = heading.strip()
    matches = [h for h in _parse_headings(text) if str(h["title"]) == target_title]
    if not matches:
        return _fail("HEADING_NOT_FOUND")
    if len(matches) > 1:
        return _fail("AMBIGUOUS_HEADING")

    sec = matches[0]
    lines = text.splitlines(keepends=True)
    full_section = "".join(lines[int(sec["start_line"]) - 1 : int(sec["end_line"])])
    content, truncated, total_bytes = _truncate_utf8(full_section, limit)
    return {
        "schema": 1,
        "status": PASS,
        "reason": "OK",
        "project": str(proj["id"]),
        "file_rel": norm_rel,
        "heading": target_title,
        "start_line": int(sec["start_line"]),
        "end_line": int(sec["end_line"]),
        "total_bytes": total_bytes,
        "returned_bytes": len(content.encode("utf-8")),
        "truncated": truncated,
        "content": content,
    }, exit_code_for(PASS)


def _match_window(text: str, terms: list[str], limit: int) -> str:
    """Return a contiguous original slice, favouring the first query term."""
    folded = text.casefold()
    starts = [folded.index(term) for term in terms]
    left = min(starts)
    right = max(pos + len(term) for pos, term in zip(starts, terms))
    # Folding can expand a character (ß -> ss). Map just the needed
    # boundaries without allocating an offset table for a long line.
    offset = lo = first = 0
    for i, char in enumerate(text):
        end = offset + len(char.casefold())
        if offset <= left < end:
            lo = i
        if offset <= starts[0] < end:
            first = i
        if end >= right:
            if i + 1 - lo > limit:
                return text[first:first + limit]
            start = max(0, min(lo - (limit - (i + 1 - lo)) // 2, len(text) - limit))
            return text[start:start + limit]
        offset = end
    raise AssertionError("missing matched span")


def run_search(
    root_str: str,
    project_id: str,
    query: str,
    *,
    max_hits: int = MAX_SEARCH_HITS,
    max_snippet_chars: int = MAX_SNIPPET_CHARS,
    requested_layout: str = "auto",
    legacy_only: bool = False,
) -> tuple[dict[str, object], int]:
    """Bounded literal case-insensitive search scoped to one active registered project."""
    if not isinstance(query, str) or not query.strip() or has_control_chars(query):
        return _fail("EMPTY_QUERY")
    hit_limit = min(max(1, int(max_hits)), MAX_SEARCH_HITS)
    snip_limit = min(max(20, int(max_snippet_chars)), MAX_SNIPPET_CHARS)

    root, proj, proj_entry_resolved, _layout_res, err_p, code = _authorize_project(
        root_str, project_id, requested_layout=requested_layout, legacy_only=legacy_only
    )
    if err_p is not None or root is None or proj is None or proj_entry_resolved is None:
        return err_p or {"schema": 1, "status": FAIL, "reason": "UNKNOWN"}, code

    entry = str(proj["entry"])
    if proj["kind"] == "single":
        candidates: list[tuple[Path, str]] = [(proj_entry_resolved, entry)]
    else:
        proj_dir = entry.rsplit("/", 1)[0]
        walked, w_err = safe_walk_files(root, proj_dir, allowed_zones=_PROJECT_ZONE)
        if w_err is not None or walked is None:
            return _fail(w_err or "UNREADABLE_DIR")
        candidates = walked

    terms = [t.casefold() for t in query.strip().split() if t]
    hits: list[dict[str, object]] = []
    skipped_oversized = 0
    skipped_unreadable = 0
    scanned_files = 0
    hit_limit_reached = False
    snippet_truncated = False

    for _abs_path, rel_posix in candidates:
        if not rel_posix.casefold().endswith(".md"):
            continue
        raw, norm_rel, read_err = read_restricted_bytes(
            root, rel_posix, allowed_zones=_PROJECT_ZONE, max_bytes=MAX_FILE_BYTES
        )
        if read_err == "FILE_TOO_LARGE":
            skipped_oversized += 1
            continue
        if read_err is not None or raw is None or norm_rel is None:
            skipped_unreadable += 1
            continue
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            skipped_unreadable += 1
            continue
        scanned_files += 1

        for line_no, line in enumerate(text.splitlines(), start=1):
            folded = line.casefold()
            if not all(term in folded for term in terms):
                continue
            if len(hits) >= hit_limit:
                hit_limit_reached = True
                break
            snip = line.strip()
            if len(snip) > snip_limit:
                snip = _match_window(snip, terms, snip_limit)
                snippet_truncated = True
            hits.append({"file_rel": norm_rel, "line": line_no, "snippet": snip})
        if hit_limit_reached:
            break

    coverage_complete = (skipped_oversized == 0 and skipped_unreadable == 0 and not hit_limit_reached)
    return {
        "schema": 1,
        "status": PASS,
        "reason": "OK",
        "project": str(proj["id"]),
        "query": query.strip(),
        "hits": hits,
        "hit_count": len(hits),
        "scanned_files": scanned_files,
        "skipped_oversized": skipped_oversized,
        "skipped_unreadable": skipped_unreadable,
        "coverage_complete": coverage_complete,
        "hit_limit_reached": hit_limit_reached,
        "snippet_truncated": snippet_truncated,
        "truncated": hit_limit_reached or snippet_truncated,
    }, exit_code_for(PASS)
