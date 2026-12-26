"""Controlled warm archive preview/single-move and read-only cold archive plan (P4b, A10/B06/C01/R1/R11).

Contract rules (Codex P0 Contract 4):
- `trace_active_dependencies` performs BFS starting from ALL registered active project
  entries (depth 0), max 4 hops, max 1024 unique files, deduplicated by real file
  identity `(st_dev, st_ino)`. Recognizes both links and local embeds (`![...](...)`,
  `![[...]]`), URL-encoded paths, anchors, aliases, and extensionless wikilinks.
  Missing targets, unresolved/ambiguous wikilinks, restricted-zone edges, frozen
  project references, unreadable files, or hop/file budget exhaustion fail closed
  (`safe_to_judge = False`).
- `archive-old` defaults to read-only preview (`can_move = False`). Frozen projects
  are rejected from index metadata BEFORE reading any target body. Version protection
  counts only valid regular single-link non-empty sibling files (never directories)
  and protects both sole/highest versions (`FINAL_EVIDENCE_PROTECTED`) and the sole
  direct rollback fallback (`ROLLBACK_WINDOW_OPEN_PROTECTED`).
- Single-item `--apply` persists and reads back an exclusive PREPARED receipt BEFORE
  removing the source file, then writes an exclusive COMPLETED receipt after unlink.
- `archive-plan` is strictly read-only on the vault, requires explicit structured
  metadata (never arbitrary prose or future dates), tracks 30/60/90-day old-version
  stages and 30-day direct-successor temp cards, and keeps `can_move = False` everywhere.
"""

from __future__ import annotations

import json
import os
import re
import stat
import uuid
from collections import deque
from datetime import date
from pathlib import Path
from typing import Callable
from urllib.parse import unquote

from . import (
    DEFAULT_GENERAL_READ_ZONES,
    FAIL,
    PASS,
    UNKNOWN,
    classify_vault_zone,
    exit_code_for,
    has_control_chars,
    is_reparse_or_link,
    is_unc_or_device_path,
    is_unsupported_windows_path_form,
    is_within_root,
    strip_link_target,
    validate_safe_dir,
    validate_vault_relative_path,
)
from .layout import LAYOUT_V2, detect_layout
from .safe_io import (
    _file_identity,
    _stat_regular_single,
    read_restricted_bytes,
    resolve_vault_target,
    safe_walk_files,
    sha256_bytes,
    write_new_exclusive,
)

MAX_BFS_HOPS = 4
MAX_BFS_FILES = 1024
_MAX_SCAN_BYTES = 5_000_000
_PROJECT_ZONE = frozenset({"projects"})
_WARM_ARCHIVE_ZONES = frozenset({"projects", "inbox"})
_DEST_ZONES = frozenset({"projects", "inbox", "restricted_history"})
_PLAN_ZONES = frozenset({"restricted_history", "projects", "inbox"})

_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")
# Include local embeds (`![...](...)` and `![[...]]`) as active dependencies.
_MD_LINK_RE = re.compile(r"\[[^\]\r\n]*\]\((?:<([^<>\r\n]+)>|([^)\r\n]+))\)")
_WIKILINK_RE = re.compile(r"\[\[([^\]\r\n]+)\]\]")
_EXTERNAL_SCHEME_RE = re.compile(r"^(?:https?|mailto):", re.IGNORECASE)
_VERS_RE = re.compile(r"(?<![A-Za-z0-9])V\d+(?:\.\d+){1,5}(?!\d|\.\d)", re.IGNORECASE)
_ISO_DATE_EXACT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_META_DATE_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:superseded_date|archived_date|接替日期|归档日期)\s*[:：]\s*(\S.*?)\s*$",
    re.IGNORECASE,
)
_META_SUCC_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:superseded_by|direct_successor|接替版本|直接接替)\s*[:：]\s*(\S.*?)\s*$",
    re.IGNORECASE,
)
_META_BATCH_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:subsequent_batch|batch_id|后续批次)\s*[:：]\s*(\S.*?)\s*$",
    re.IGNORECASE,
)

# Optional test hook for deterministic receipt conflict injection.
_move_id_hook: Callable[[], str] | None = None


def _fail(reason: str, **extra: object) -> tuple[dict[str, object], int]:
    payload: dict[str, object] = {"schema": 1, "status": FAIL, "reason": reason}
    payload.update(extra)
    return payload, exit_code_for(FAIL)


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


def _extract_raw_refs(text: str) -> tuple[list[str], list[str]]:
    """Extract (markdown_targets, wikilink_targets) including local embeds, ignoring code."""
    md_refs: list[str] = []
    wiki_refs: list[str] = []
    active_fence: tuple[str, int] | None = None

    for raw_line in text.splitlines():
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
        clean_line = _strip_inline_code(raw_line)
        for angle, plain in _MD_LINK_RE.findall(clean_line):
            raw = (angle if angle else plain).strip()
            if raw:
                md_refs.append(raw)
        for raw_wiki in _WIKILINK_RE.findall(clean_line):
            cleaned = raw_wiki.strip()
            if cleaned:
                wiki_refs.append(cleaned)
    return md_refs, wiki_refs


def _build_frozen_scope(layout_res: dict[str, object]) -> tuple[set[str], set[str]]:
    """Return `(frozen_files_normcase, frozen_dirs_normcase)` from index metadata."""
    frozen_files: set[str] = set()
    frozen_dirs: set[str] = set()
    for proj in layout_res.get("projects", []):  # type: ignore[union-attr]
        if proj.get("status") != "frozen":
            continue
        entry = str(proj["entry"])
        if proj.get("kind") == "single":
            frozen_files.add(os.path.normcase(entry))
        else:
            frozen_dirs.add(os.path.normcase(entry.rsplit("/", 1)[0]))
    return frozen_files, frozen_dirs


def _is_in_frozen_scope(rel_posix: str, frozen_files: set[str], frozen_dirs: set[str]) -> bool:
    nc = os.path.normcase(rel_posix.replace("/", os.sep))
    if os.path.normcase(rel_posix) in frozen_files:
        return True
    for fdir in frozen_dirs:
        fdir_nc = os.path.normcase(fdir.replace("/", os.sep))
        if nc == fdir_nc or nc.startswith(fdir_nc + os.sep):
            return True
    return False


def _resolve_md_ref(
    root_resolved: Path,
    source_rel: str,
    raw_target: str,
) -> tuple[str | None, str | None]:
    cleaned = strip_link_target(raw_target)
    if not cleaned or cleaned.startswith("#") or _EXTERNAL_SCHEME_RE.match(cleaned):
        return None, None
    if has_control_chars(cleaned) or "\\" in cleaned or ":" in cleaned or cleaned.startswith("/"):
        return None, "PATH_ESCAPE"
    decoded = unquote(cleaned)
    if not decoded or has_control_chars(decoded) or "\\" in decoded or ":" in decoded or decoded.startswith("/"):
        return None, "PATH_ESCAPE"
    base_dir = (root_resolved / source_rel).parent
    joined = Path(os.path.normpath(str(base_dir.joinpath(*[p for p in decoded.split("/") if p]))))
    if not is_within_root(root_resolved, joined):
        return None, "PATH_ESCAPE"
    rel_posix = joined.relative_to(root_resolved).as_posix()
    return rel_posix, None


def _resolve_wiki_ref(
    root_resolved: Path,
    source_rel: str,
    raw_wiki: str,
    all_files_by_rel: dict[str, str],
    all_files_by_stem: dict[str, list[str]],
    all_files_by_name: dict[str, list[str]],
) -> tuple[str | None, str | None]:
    """Resolve `[[target#anchor|alias]]` across project & allowed vault paths; fail closed on unknown."""
    target = raw_wiki.split("|", 1)[0].split("#", 1)[0].strip()
    if not target:
        return None, None
    if has_control_chars(target) or "\\" in target or ":" in target or target.startswith("/"):
        return None, "PATH_ESCAPE"
    decoded = unquote(target)
    if not decoded or has_control_chars(decoded) or "\\" in decoded or ":" in decoded or decoded.startswith("/"):
        return None, "PATH_ESCAPE"
    if ".." in decoded.split("/"):
        return None, "PATH_ESCAPE"

    if "/" in decoded:
        norm = "/".join(p for p in decoded.split("/") if p and p != ".")
        for cand in (norm, f"{norm}.md"):
            hit = all_files_by_rel.get(cand.casefold())
            if hit is not None:
                return hit, None
            zone = classify_vault_zone(cand)
            if zone not in DEFAULT_GENERAL_READ_ZONES:
                return None, f"RESTRICTED_ZONE_{zone.upper()}"
            cand_path = root_resolved / cand
            if is_reparse_or_link(cand_path):
                return None, "UNSAFE_LINK_DETECTED"
            if cand_path.exists():
                return cand, None
        base_dir = (root_resolved / source_rel).parent
        joined = Path(os.path.normpath(str(base_dir.joinpath(*decoded.split("/")))))
        if not is_within_root(root_resolved, joined):
            return None, "PATH_ESCAPE"
        rel_posix = joined.relative_to(root_resolved).as_posix()
        for cand in (rel_posix, f"{rel_posix}.md"):
            hit = all_files_by_rel.get(cand.casefold())
            if hit is not None:
                return hit, None
            zone = classify_vault_zone(cand)
            if zone not in DEFAULT_GENERAL_READ_ZONES:
                return None, f"RESTRICTED_ZONE_{zone.upper()}"
            cand_path = root_resolved / cand
            if is_reparse_or_link(cand_path):
                return None, "UNSAFE_LINK_DETECTED"
            if cand_path.exists():
                return cand, None
        return None, "UNRESOLVED_WIKILINK"

    key = decoded.casefold()
    matches = all_files_by_name.get(key) if key.endswith(".md") else all_files_by_stem.get(key)
    if not matches:
        return None, "UNRESOLVED_WIKILINK"
    if len(matches) > 1:
        return None, "AMBIGUOUS_WIKILINK"
    return matches[0], None


def _collect_active_seeds(root_resolved: Path, layout_res: dict[str, object]) -> list[str]:
    seeds: list[str] = []
    seen: set[str] = set()

    def _add(rel: str) -> None:
        key = os.path.normcase(rel)
        if key not in seen:
            seen.add(key)
            seeds.append(rel)

    for proj in layout_res.get("projects", []):  # type: ignore[union-attr]
        if proj.get("status") != "active":
            continue
        entry = str(proj["entry"])
        current = str(proj.get("current", entry))
        _add(entry)
        _add(current)
        if proj.get("kind") == "split":
            dec_rel = f"{entry.rsplit('/', 1)[0]}/DECISIONS.md"
            if (root_resolved / dec_rel).exists():
                _add(dec_rel)
    return seeds


def trace_active_dependencies(
    root_resolved: Path,
    layout_res: dict[str, object],
    *,
    max_hops: int = MAX_BFS_HOPS,
    max_files: int = MAX_BFS_FILES,
) -> dict[str, object]:
    """BFS active dependency tracer deduplicated by real file identity `(st_dev, st_ino)`."""
    proj_root_rel = layout_res.get("roots", {}).get("projects")  # type: ignore[union-attr]
    frozen_files, frozen_dirs = _build_frozen_scope(layout_res)
    all_files_by_rel: dict[str, str] = {}
    all_files_by_stem: dict[str, list[str]] = {}
    all_files_by_name: dict[str, list[str]] = {}
    unverified_edges: list[dict[str, object]] = []

    if isinstance(proj_root_rel, str) and proj_root_rel:
        walked, w_err = safe_walk_files(root_resolved, proj_root_rel, allowed_zones=_PROJECT_ZONE)
        if w_err is not None or walked is None:
            unverified_edges.append({"reason": w_err or "UNREADABLE_DIR"})
        else:
            for _abs_p, rel in walked:
                if _is_in_frozen_scope(rel, frozen_files, frozen_dirs):
                    continue
                all_files_by_rel[rel.casefold()] = rel
                p = Path(rel)
                all_files_by_name.setdefault(p.name.casefold(), []).append(rel)
                all_files_by_stem.setdefault(p.stem.casefold(), []).append(rel)

    seeds = _collect_active_seeds(root_resolved, layout_res)
    visited_ids: dict[tuple[int, int], str] = {}
    queue: deque[tuple[str, int]] = deque()
    ambiguous_wikilinks: list[dict[str, object]] = []
    boundary_exceeded = False
    budget_exceeded = False

    def _register_node(rel_str: str, depth: int) -> bool:
        nonlocal budget_exceeded
        resolved_p, norm_p, res_err = resolve_vault_target(
            root_resolved, rel_str, allowed_zones=DEFAULT_GENERAL_READ_ZONES, expect_dir=False, reject_hardlinks=True
        )
        if res_err is not None or resolved_p is None or norm_p is None:
            unverified_edges.append({"reason": res_err or "UNREADABLE_FILE", "depth": depth})
            return False
        st, st_err = _stat_regular_single(resolved_p, reject_hardlinks=True)
        if st_err is not None or st is None:
            unverified_edges.append({"reason": st_err or "UNREADABLE_FILE", "depth": depth})
            return False
        fid = _file_identity(st)
        if fid is None:
            unverified_edges.append({"reason": "FILE_IDENTITY_UNAVAILABLE", "depth": depth})
            return False
        if fid in visited_ids:
            return True
        if len(visited_ids) >= max_files:
            budget_exceeded = True
            return False
        visited_ids[fid] = norm_p
        queue.append((norm_p, depth))
        return True

    for s_rel in seeds:
        _register_node(s_rel, 0)

    while queue:
        cur_rel, depth = queue.popleft()
        raw, norm_cur, read_err = read_restricted_bytes(
            root_resolved, cur_rel, allowed_zones=DEFAULT_GENERAL_READ_ZONES, max_bytes=_MAX_SCAN_BYTES
        )
        if read_err is not None or raw is None or norm_cur is None:
            unverified_edges.append({"reason": read_err or "UNREADABLE_FILE", "depth": depth})
            continue
        if not norm_cur.casefold().endswith(".md"):
            continue
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            unverified_edges.append({"reason": "UNREADABLE_FILE", "depth": depth})
            continue

        md_refs, wiki_refs = _extract_raw_refs(text)
        next_targets: list[str] = []

        for raw_md in md_refs:
            target_rel, err = _resolve_md_ref(root_resolved, norm_cur, raw_md)
            if err is not None:
                unverified_edges.append({"reason": err, "depth": depth})
                continue
            if target_rel is not None:
                next_targets.append(target_rel)

        for raw_wiki in wiki_refs:
            target_rel, err = _resolve_wiki_ref(
                root_resolved,
                norm_cur,
                raw_wiki,
                all_files_by_rel,
                all_files_by_stem,
                all_files_by_name,
            )
            if err == "AMBIGUOUS_WIKILINK":
                ambiguous_wikilinks.append({"depth": depth, "reason": "AMBIGUOUS_WIKILINK"})
                continue
            if err is not None:
                unverified_edges.append({"reason": err, "depth": depth})
                continue
            if target_rel is not None:
                next_targets.append(target_rel)

        for tgt_rel in next_targets:
            tgt_zone = classify_vault_zone(tgt_rel)
            if tgt_zone not in DEFAULT_GENERAL_READ_ZONES:
                unverified_edges.append({"reason": f"RESTRICTED_ZONE_{tgt_zone.upper()}", "depth": depth})
                continue
            if _is_in_frozen_scope(tgt_rel, frozen_files, frozen_dirs):
                unverified_edges.append({"reason": "FROZEN_PROJECT_REFERENCE", "depth": depth})
                continue
            tgt_resolved, norm_tgt, tgt_res_err = resolve_vault_target(
                root_resolved, tgt_rel, allowed_zones=DEFAULT_GENERAL_READ_ZONES, expect_dir=False, reject_hardlinks=True
            )
            if tgt_res_err == "FILE_MISSING":
                unverified_edges.append({"reason": "MISSING_REF_TARGET", "depth": depth})
                continue
            if tgt_res_err is not None or tgt_resolved is None or norm_tgt is None:
                unverified_edges.append({"reason": tgt_res_err or "UNREADABLE_FILE", "depth": depth})
                continue
            tgt_st, tgt_st_err = _stat_regular_single(tgt_resolved, reject_hardlinks=True)
            if tgt_st_err is not None or tgt_st is None:
                unverified_edges.append({"reason": tgt_st_err or "UNREADABLE_FILE", "depth": depth})
                continue
            tgt_fid = _file_identity(tgt_st)
            if tgt_fid is None:
                unverified_edges.append({"reason": "FILE_IDENTITY_UNAVAILABLE", "depth": depth})
                continue
            if tgt_fid in visited_ids:
                continue
            if depth >= max_hops:
                boundary_exceeded = True
                continue
            if len(visited_ids) >= max_files:
                budget_exceeded = True
                continue
            visited_ids[tgt_fid] = norm_tgt
            queue.append((norm_tgt, depth + 1))

    reachable = sorted(visited_ids.values())
    safe_to_judge = (
        not boundary_exceeded
        and not budget_exceeded
        and not ambiguous_wikilinks
        and not unverified_edges
    )
    return {
        "max_hops": max_hops,
        "max_files": max_files,
        "visited_count": len(visited_ids),
        "reachable": reachable,
        "reachable_ids": set(visited_ids.keys()),
        "seeds": seeds,
        "boundary_exceeded": boundary_exceeded,
        "budget_exceeded": budget_exceeded,
        "ambiguous_wikilinks": ambiguous_wikilinks,
        "unverified_edges": unverified_edges,
        "safe_to_judge": safe_to_judge,
    }


def _version_tuple(token: str) -> tuple[int, ...]:
    return tuple(int(part) for part in token[1:].split("."))


def _check_version_protection(target_path: Path) -> str | None:
    """Verify valid regular non-empty higher-version successors; reject duplicates and protect final/rollback."""
    matches = list(_VERS_RE.finditer(target_path.name))
    if len(matches) != 1:
        return None
    my_ver = _version_tuple(matches[0].group(0))
    family = _VERS_RE.sub("{version}", target_path.name).casefold()
    version_counts: dict[tuple[int, ...], int] = {}
    unique_higher: set[tuple[int, ...]] = set()
    try:
        with os.scandir(target_path.parent) as it:
            for entry in it:
                em = list(_VERS_RE.finditer(entry.name))
                if len(em) != 1:
                    continue
                ef = _VERS_RE.sub("{version}", entry.name).casefold()
                if ef != family:
                    continue
                ep = Path(entry.path)
                if is_reparse_or_link(ep):
                    continue
                try:
                    st = os.lstat(ep)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size <= 0:
                    continue
                cand_ver = _version_tuple(em[0].group(0))
                version_counts[cand_ver] = version_counts.get(cand_ver, 0) + 1
                if cand_ver > my_ver:
                    unique_higher.add(cand_ver)
    except OSError:
        return "FINAL_EVIDENCE_PROTECTED"
    if any(cnt > 1 for cnt in version_counts.values()):
        return "AMBIGUOUS_VERSION_FAMILY"
    if len(unique_higher) == 0:
        return "FINAL_EVIDENCE_PROTECTED"
    if len(unique_higher) == 1:
        return "ROLLBACK_WINDOW_OPEN_PROTECTED"
    return None


def _is_isolated_external(root_resolved: Path, ext_path: Path) -> bool:
    return not (
        ext_path == root_resolved
        or is_within_root(root_resolved, ext_path)
        or is_within_root(ext_path, root_resolved)
    )


def run_archive_old(
    root_str: str,
    target_rel: str,
    *,
    dest_dir_rel: str | None = None,
    backup_dir_str: str | None = None,
    expected_sha256: str | None = None,
    apply: bool = False,
    requested_layout: str = "auto",
    legacy_only: bool = False,
) -> tuple[dict[str, object], int]:
    """Preview (default) or apply a single approved warm-archive move with two-phase receipts."""
    if is_unc_or_device_path(root_str):
        return _fail("UNC_PATH_REJECTED", can_move=False)
    if is_unsupported_windows_path_form(root_str):
        return _fail("UNSUPPORTED_PATH_FORM", can_move=False)

    rel_obj, rel_err = validate_vault_relative_path(target_rel)
    if rel_err is not None or rel_obj is None:
        return _fail(rel_err or "PATH_ESCAPE", can_move=False)

    layout_res = detect_layout(root_str, requested=requested_layout, legacy_only=legacy_only)
    if layout_res["status"] != PASS:
        status = str(layout_res["status"])
        return {"schema": 1, "status": status, "reason": str(layout_res["reason"]), "can_move": False}, exit_code_for(status)
    if not layout_res.get("entry_ready"):
        return _fail("INDEX_MISSING", can_move=False)

    # Reject frozen project targets from index metadata BEFORE reading any target bytes.
    frozen_files, frozen_dirs = _build_frozen_scope(layout_res)
    if _is_in_frozen_scope(rel_obj.as_posix(), frozen_files, frozen_dirs):
        return _fail("FROZEN_PROJECT_TARGET_BLOCKED", can_move=False)

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        return _fail(root_err or "INVALID_DIRECTORY", can_move=False)

    target_path, norm_target, t_err = resolve_vault_target(
        root, target_rel, allowed_zones=_WARM_ARCHIVE_ZONES, expect_dir=False, reject_hardlinks=True
    )
    if t_err is not None or target_path is None or norm_target is None:
        return _fail(t_err or "INVALID_TARGET", can_move=False)
    if _is_in_frozen_scope(norm_target, frozen_files, frozen_dirs):
        return _fail("FROZEN_PROJECT_TARGET_BLOCKED", can_move=False)

    target_st, target_st_err = _stat_regular_single(target_path, reject_hardlinks=True)
    if target_st_err is not None or target_st is None:
        return _fail(target_st_err or "UNREADABLE_FILE", can_move=False)
    target_fid = _file_identity(target_st)
    if target_fid is None:
        return _fail("FILE_IDENTITY_UNAVAILABLE", can_move=False)

    target_raw, _tr, tr_err = read_restricted_bytes(
        root, norm_target, allowed_zones=_WARM_ARCHIVE_ZONES, max_bytes=_MAX_SCAN_BYTES
    )
    if tr_err is not None or target_raw is None:
        return _fail(tr_err or "UNREADABLE_FILE", can_move=False)
    target_sha = sha256_bytes(target_raw)

    blockers: list[str] = []
    protected_entries = {os.path.normcase(s) for s in _collect_active_seeds(root, layout_res)}
    if os.path.normcase(norm_target) in protected_entries:
        blockers.append("PROTECTED_ENTRY_BLOCKED")
    ver_blocker = _check_version_protection(target_path)
    if ver_blocker is not None:
        blockers.append(ver_blocker)

    deps = trace_active_dependencies(root, layout_res)
    reachable_ids: set[tuple[int, int]] = deps["reachable_ids"]  # type: ignore[assignment]
    if target_fid is not None and target_fid in reachable_ids:
        blockers.append("ACTIVE_DEPENDENCY_BLOCKED")
    if deps["ambiguous_wikilinks"]:
        blockers.append("AMBIGUOUS_WIKILINK_BLOCKED")
    if deps["boundary_exceeded"] or deps["budget_exceeded"] or deps["unverified_edges"]:
        blockers.append("DEPENDENCY_CHECK_INCOMPLETE")

    effective_dest_rel = dest_dir_rel
    if effective_dest_rel is None and layout_res["layout"] == LAYOUT_V2:
        effective_dest_rel = layout_res.get("subdirs", {}).get("history")  # type: ignore[union-attr]

    dest_file: Path | None = None
    norm_dest_rel: str | None = None
    if effective_dest_rel is not None:
        dest_dir, norm_dest_dir, d_err = resolve_vault_target(
            root, effective_dest_rel, allowed_zones=_DEST_ZONES, expect_dir=True, reject_hardlinks=False
        )
        if d_err is not None or dest_dir is None or norm_dest_dir is None:
            blockers.append(d_err or "INVALID_DEST_DIR")
        else:
            dest_file = dest_dir / target_path.name
            norm_dest_rel = f"{norm_dest_dir}/{target_path.name}"
            if is_reparse_or_link(dest_file) or dest_file.exists():
                blockers.append("DESTINATION_EXISTS")

    if not apply:
        eligible = not blockers
        status = PASS if eligible else FAIL
        reason = "PREVIEW_OK" if eligible else blockers[0]
        return {
            "schema": 1,
            "status": status,
            "reason": reason,
            "can_move": False,
            "eligible_if_approved": eligible,
            "target_rel": norm_target,
            "dest_rel": norm_dest_rel,
            "target_sha256": target_sha,
            "blockers": blockers,
            "dependency_summary": {
                "visited_count": deps["visited_count"],
                "boundary_exceeded": deps["boundary_exceeded"],
                "budget_exceeded": deps["budget_exceeded"],
                "ambiguous_count": len(deps["ambiguous_wikilinks"]),  # type: ignore[arg-type]
                "unverified_count": len(deps["unverified_edges"]),  # type: ignore[arg-type]
            },
        }, exit_code_for(status)

    if blockers:
        return _fail(blockers[0], can_move=False, blockers=blockers, target_rel=norm_target)
    if dest_file is None or norm_dest_rel is None:
        return _fail("DEST_DIR_REQUIRED", can_move=False)
    if backup_dir_str is None:
        return _fail("BACKUP_DIR_REQUIRED", can_move=False)
    if is_unc_or_device_path(backup_dir_str):
        return _fail("UNC_PATH_REJECTED", can_move=False)
    if is_unsupported_windows_path_form(backup_dir_str):
        return _fail("UNSUPPORTED_PATH_FORM", can_move=False)
    backup_dir, b_err = validate_safe_dir(backup_dir_str)
    if b_err is not None or backup_dir is None or not _is_isolated_external(root, backup_dir):
        return _fail("UNSAFE_BACKUP_DIR", can_move=False)
    if expected_sha256 is None or expected_sha256.strip().upper() != target_sha:
        return _fail("EXPECTED_SHA256_MISMATCH", can_move=False)

    move_id = _move_id_hook() if _move_id_hook is not None else uuid.uuid4().hex[:16]
    backup_name = f"archive-backup-{move_id}.bak"
    prepare_name = f"archive-prepare-{move_id}.json"
    complete_name = f"archive-complete-{move_id}.json"

    bak_ok, bak_err = write_new_exclusive(backup_dir / backup_name, target_raw, temp_prefix="abak")
    if not bak_ok:
        return _fail(bak_err or "BACKUP_FAILED", can_move=False)

    dst_ok, dst_err = write_new_exclusive(dest_file, target_raw, temp_prefix="amov")
    if not dst_ok:
        return _fail(dst_err or "DESTINATION_WRITE_FAILED", can_move=False, backup_name=backup_name)

    # Persist and read back PREPARED receipt BEFORE removing the source file.
    prepare_obj = {
        "schema": 1,
        "action": "WARM_ARCHIVE_SINGLE_MOVE",
        "phase": "PREPARED",
        "target_rel": norm_target,
        "dest_rel": norm_dest_rel,
        "sha256": target_sha,
        "backup_name": backup_name,
        "source_removed": False,
    }
    prepare_bytes = (json.dumps(prepare_obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    prep_ok, prep_err = write_new_exclusive(backup_dir / prepare_name, prepare_bytes, temp_prefix="aprp")
    if not prep_ok:
        return _fail(
            "RECEIPT_PREPARE_FAILED",
            can_move=False,
            state="SOURCE_PRESERVED_COPY_CREATED",
            detail=prep_err or "PREPARE_WRITE_FAILED",
            target_rel=norm_target,
            dest_rel=norm_dest_rel,
            sha256=target_sha,
            backup_name=backup_name,
            source_preserved=True,
            dest_created=True,
        )

    latest_src, _lr, latest_err = read_restricted_bytes(
        root, norm_target, allowed_zones=_WARM_ARCHIVE_ZONES, max_bytes=_MAX_SCAN_BYTES
    )
    if latest_err is not None or latest_src is None or sha256_bytes(latest_src) != target_sha:
        return _fail(
            "SOURCE_CHANGED_AFTER_COPY",
            can_move=False,
            state="SOURCE_PRESERVED_COPY_CREATED",
            target_rel=norm_target,
            dest_rel=norm_dest_rel,
            sha256=target_sha,
            backup_name=backup_name,
            prepare_receipt_name=prepare_name,
        )

    try:
        target_path.unlink()
    except OSError:
        return _fail(
            "SOURCE_REMOVE_FAILED",
            can_move=False,
            state="SOURCE_REMOVE_FAILED_RECOVERABLE",
            target_rel=norm_target,
            dest_rel=norm_dest_rel,
            sha256=target_sha,
            backup_name=backup_name,
            prepare_receipt_name=prepare_name,
        )

    complete_obj = {
        "schema": 1,
        "action": "WARM_ARCHIVE_SINGLE_MOVE",
        "phase": "COMPLETED",
        "prepare_receipt_name": prepare_name,
        "target_rel": norm_target,
        "dest_rel": norm_dest_rel,
        "sha256": target_sha,
        "backup_name": backup_name,
        "source_removed": True,
    }
    complete_bytes = (json.dumps(complete_obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    comp_ok, comp_err = write_new_exclusive(backup_dir / complete_name, complete_bytes, temp_prefix="arec")
    if not comp_ok:
        return _fail(
            "COMPLETE_RECEIPT_FAILED",
            can_move=False,
            state="MOVED_COMPLETE_RECEIPT_FAILED_RECOVERABLE",
            detail=comp_err or "COMPLETE_WRITE_FAILED",
            target_rel=norm_target,
            dest_rel=norm_dest_rel,
            sha256=target_sha,
            backup_name=backup_name,
            prepare_receipt_name=prepare_name,
        )

    return {
        "schema": 1,
        "status": PASS,
        "reason": "MOVED_WITH_RECEIPT",
        "state": "MOVED_COMPLETED",
        "target_rel": norm_target,
        "dest_rel": norm_dest_rel,
        "sha256": target_sha,
        "backup_name": backup_name,
        "prepare_receipt_name": prepare_name,
        "receipt_name": complete_name,
    }, exit_code_for(PASS)


def _extract_structured_cold_meta(rel_posix: str, raw: bytes) -> dict[str, object]:
    """Extract unique non-fence structured cold-archive metadata, flagging invalid or conflicting declarations."""
    empty: dict[str, object] = {
        "date_basis": None,
        "direct_successor": None,
        "subsequent_batch": None,
        "meta_issues": [],
    }
    if not rel_posix.casefold().endswith(".md"):
        return empty
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return {
            "date_basis": None,
            "direct_successor": None,
            "subsequent_batch": None,
            "meta_issues": ["UNDECODABLE_TEXT"],
        }

    valid_dates: set[str] = set()
    invalid_date_found = False
    direct_values: dict[str, str] = {}
    batch_values: dict[str, str] = {}
    active_fence: tuple[str, int] | None = None

    for raw_line in text.splitlines():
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

        m_date = _META_DATE_LINE_RE.match(raw_line)
        if m_date:
            raw_date = m_date.group(1).strip()
            if _ISO_DATE_EXACT_RE.fullmatch(raw_date):
                try:
                    date.fromisoformat(raw_date)
                    valid_dates.add(raw_date)
                except ValueError:
                    invalid_date_found = True
            else:
                invalid_date_found = True
            continue

        m_succ = _META_SUCC_LINE_RE.match(raw_line)
        if m_succ:
            val = m_succ.group(1).strip()
            if val:
                direct_values[val.casefold()] = val
            continue

        m_batch = _META_BATCH_LINE_RE.match(raw_line)
        if m_batch:
            val = m_batch.group(1).strip()
            if val:
                batch_values[val.casefold()] = val
            continue

    meta_issues: list[str] = []
    date_basis: str | None = None
    if invalid_date_found:
        meta_issues.append("INVALID_DATE_BASIS")
    elif len(valid_dates) > 1:
        meta_issues.append("CONFLICTING_DATE_BASIS")
    elif len(valid_dates) == 1:
        date_basis = next(iter(valid_dates))

    direct_successor: str | None = None
    if len(direct_values) > 1:
        meta_issues.append("CONFLICTING_SUCCESSION_METADATA")
    elif len(direct_values) == 1:
        direct_successor = next(iter(direct_values.values()))

    subsequent_batch: str | None = None
    if len(batch_values) > 1:
        meta_issues.append("CONFLICTING_BATCH_METADATA")
    elif len(batch_values) == 1:
        subsequent_batch = next(iter(batch_values.values()))

    return {
        "date_basis": date_basis,
        "direct_successor": direct_successor,
        "subsequent_batch": subsequent_batch,
        "meta_issues": meta_issues,
    }


def _classify_cold_item(rel_posix: str) -> str:
    low = rel_posix.casefold()
    if "temp-card" in low or "临时卡" in rel_posix:
        return "temp_card"
    if _VERS_RE.search(Path(rel_posix).name):
        return "versioned_old"
    return "other"


def _retention_stage_for(category: str, age_days: int) -> tuple[str, bool]:
    if category == "temp_card":
        if age_days < 30:
            return "UNDER_30D", False
        return "TEMP_CARD_30D_ELIGIBLE_FOR_REVIEW", True
    if age_days < 30:
        return "UNDER_30D", False
    if age_days < 60:
        return "STAGE_30D", True
    if age_days < 90:
        return "STAGE_60D", True
    return "STAGE_90D_ELIGIBLE_FOR_REVIEW", True


def run_archive_plan(
    root_str: str,
    archive_root_rel: str,
    out_str: str,
    *,
    today_str: str | None = None,
    media_id: str | None = None,
    copy_verified: bool = False,
    requested_layout: str = "auto",
    legacy_only: bool = False,
) -> tuple[dict[str, object], int]:
    """Read-only cold archive inventory written exclusively outside the vault (`can_move` always False)."""
    for p in (root_str, out_str):
        if is_unc_or_device_path(p):
            return _fail("UNC_PATH_REJECTED", can_move=False)
        if is_unsupported_windows_path_form(p):
            return _fail("UNSUPPORTED_PATH_FORM", can_move=False)

    layout_res = detect_layout(root_str, requested=requested_layout, legacy_only=legacy_only)
    if layout_res["status"] != PASS:
        status = str(layout_res["status"])
        return {"schema": 1, "status": status, "reason": str(layout_res["reason"]), "can_move": False}, exit_code_for(status)

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        return _fail(root_err or "INVALID_DIRECTORY", can_move=False)

    arch_rel_path, arch_err = validate_vault_relative_path(archive_root_rel)
    if arch_err is not None or arch_rel_path is None:
        return _fail(arch_err or "PATH_ESCAPE", can_move=False)

    # Reject frozen project targets from index metadata BEFORE walking or reading any body bytes.
    frozen_files, frozen_dirs = _build_frozen_scope(layout_res)
    if _is_in_frozen_scope(arch_rel_path.as_posix(), frozen_files, frozen_dirs):
        return _fail("FROZEN_PROJECT_TARGET_BLOCKED", can_move=False)

    out_raw = Path(out_str)
    if not out_raw.name or out_raw.name in (".", "..") or has_control_chars(out_str):
        return _fail("INVALID_OUTPUT_PATH", can_move=False)
    out_parent, p_err = validate_safe_dir(str(out_raw.parent))
    if p_err is not None or out_parent is None:
        return _fail(p_err or "INVALID_OUTPUT_PATH", can_move=False)
    out_path = out_parent / out_raw.name
    if not _is_isolated_external(root, out_path):
        return _fail("UNSAFE_OUTPUT_PATH", can_move=False)

    walked, w_err = safe_walk_files(root, arch_rel_path.as_posix(), allowed_zones=_PLAN_ZONES)
    if w_err is not None or walked is None:
        return _fail(w_err or "UNREADABLE_DIR", can_move=False)

    today_dt: date | None = None
    if isinstance(today_str, str) and _ISO_DATE_EXACT_RE.fullmatch(today_str.strip()):
        try:
            today_dt = date.fromisoformat(today_str.strip())
        except ValueError:
            today_dt = None

    items: list[dict[str, object]] = []
    evidence_issues_set: set[str] = set()

    if not walked:
        evidence_issues_set.add("PLAN_EMPTY")

    for _abs_p, rel in walked:
        if _is_in_frozen_scope(rel, frozen_files, frozen_dirs):
            items.append(
                {
                    "rel_path": rel,
                    "status": "SKIPPED_FROZEN",
                    "reason": "FROZEN_PROJECT_SKIPPED",
                    "can_move": False,
                }
            )
            evidence_issues_set.add("FROZEN_ITEMS_EXCLUDED_COVERAGE_INCOMPLETE")
            continue

        raw, norm_rel, r_err = read_restricted_bytes(root, rel, allowed_zones=_PLAN_ZONES, max_bytes=_MAX_SCAN_BYTES)
        if r_err is not None or raw is None or norm_rel is None:
            items.append({"rel_path": rel, "status": UNKNOWN, "reason": r_err or "UNREADABLE_FILE", "can_move": False})
            evidence_issues_set.add("DATE_BASIS_MISSING")
            continue

        category = _classify_cold_item(norm_rel)
        meta = _extract_structured_cold_meta(norm_rel, raw)
        date_basis: str | None = meta["date_basis"]  # type: ignore[assignment]
        direct_successor: str | None = meta["direct_successor"]  # type: ignore[assignment]
        subsequent_batch: str | None = meta["subsequent_batch"]  # type: ignore[assignment]
        meta_issues: list[str] = meta["meta_issues"]  # type: ignore[assignment]

        item_issues: list[str] = list(meta_issues)
        for mi in meta_issues:
            evidence_issues_set.add(mi)
        age_days: int | None = None
        retention_stage: str | None = None

        if date_basis is None:
            if "INVALID_DATE_BASIS" not in meta_issues and "CONFLICTING_DATE_BASIS" not in meta_issues:
                item_issues.append("DATE_BASIS_MISSING")
                evidence_issues_set.add("DATE_BASIS_MISSING")
        elif today_dt is not None:
            basis_dt = date.fromisoformat(date_basis)
            if basis_dt > today_dt:
                item_issues.append("FUTURE_DATE_BASIS")
                evidence_issues_set.add("FUTURE_DATE_BASIS")
            else:
                age_days = (today_dt - basis_dt).days
                retention_stage, met = _retention_stage_for(category, age_days)
                if not met:
                    item_issues.append("RETENTION_PERIOD_NOT_MET")
                    evidence_issues_set.add("RETENTION_PERIOD_NOT_MET")

        if category == "temp_card":
            if direct_successor is None and "CONFLICTING_SUCCESSION_METADATA" not in meta_issues:
                item_issues.append("DIRECT_SUCCESSOR_MISSING")
                evidence_issues_set.add("DIRECT_SUCCESSOR_MISSING")
            succ_kind = "direct_successor" if direct_successor else ("subsequent_batch" if subsequent_batch else None)
            succ_present = bool(direct_successor)
        elif category == "versioned_old":
            if subsequent_batch is None and "CONFLICTING_BATCH_METADATA" not in meta_issues:
                item_issues.append("SUBSEQUENT_BATCH_MISSING")
                evidence_issues_set.add("SUBSEQUENT_BATCH_MISSING")
            succ_kind = "subsequent_batch" if subsequent_batch else ("direct_successor" if direct_successor else None)
            succ_present = bool(subsequent_batch)
        else:
            if (
                subsequent_batch is None
                and direct_successor is None
                and "CONFLICTING_BATCH_METADATA" not in meta_issues
                and "CONFLICTING_SUCCESSION_METADATA" not in meta_issues
            ):
                item_issues.append("SUCCESSION_OR_BATCH_MISSING")
                evidence_issues_set.add("SUCCESSION_OR_BATCH_MISSING")
            succ_kind = "subsequent_batch" if subsequent_batch else ("direct_successor" if direct_successor else None)
            succ_present = bool(subsequent_batch or direct_successor)

        items.append(
            {
                "rel_path": norm_rel,
                "size_bytes": len(raw),
                "sha256": sha256_bytes(raw),
                "category": category,
                "date_basis": date_basis,
                "date_source": "structured_metadata" if date_basis else None,
                "succession_kind": succ_kind,
                "succession_present": succ_present,
                "direct_successor_present": bool(direct_successor),
                "subsequent_batch_present": bool(subsequent_batch),
                "age_days": age_days,
                "retention_stage": retention_stage,
                "retention_threshold_days": 30 if category == "temp_card" else 90,
                "item_issues": item_issues,
                "retention_reason": "MANUAL_REVIEW_REQUIRED",
                "can_move": False,
            }
        )

    if today_dt is None:
        evidence_issues_set.add("TODAY_DATE_MISSING")
    if not media_id or not media_id.strip():
        evidence_issues_set.add("MEDIA_ID_MISSING")
    if not copy_verified:
        evidence_issues_set.add("COPY_NOT_VERIFIED")

    evidence_issues = sorted(evidence_issues_set)
    plan_status = UNKNOWN if evidence_issues else PASS
    plan_reason = "INSUFFICIENT_COLD_ARCHIVE_EVIDENCE" if evidence_issues else "PLAN_READY_FOR_MANUAL_APPROVAL"
    plan_obj: dict[str, object] = {
        "schema": 1,
        "status": plan_status,
        "reason": plan_reason,
        "can_move": False,
        "layout": layout_res["layout"],
        "archive_root": arch_rel_path.as_posix(),
        "today": today_dt.isoformat() if today_dt else None,
        "media_id_present": bool(media_id and media_id.strip()),
        "copy_verified": bool(copy_verified),
        "evidence_issues": evidence_issues,
        "item_count": len(items),
        "items": items,
    }

    plan_bytes = (json.dumps(plan_obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    ok, w_out_err = write_new_exclusive(out_path, plan_bytes, temp_prefix="plan")
    if not ok:
        return _fail(w_out_err or "PLAN_WRITE_FAILED", can_move=False)

    return {
        "schema": 1,
        "status": plan_status,
        "reason": plan_reason,
        "can_move": False,
        "item_count": len(items),
        "evidence_issues": evidence_issues,
        "out_name": out_path.name,
    }, exit_code_for(plan_status)
