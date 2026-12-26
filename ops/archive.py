"""Controlled warm archive preview/single-move and read-only cold archive plan (P4b, A10/B06/C01/R1/R11).

Contract rules (Codex P0 Contract 4):
- `trace_active_dependencies` performs BFS starting from ALL registered active project
  entries (depth 0), max 4 hops, max 1024 unique files. Handles cycles, URL-encoded links,
  anchors, aliases, and extensionless wikilinks. Ambiguous bare wikilinks or budget/boundary
  exhaustion fail closed (`safe_to_judge = False`).
- `archive-old` defaults to read-only preview (`can_move = False`). Single-item `--apply`
  requires zero blockers, matching `--expected-sha256`, isolated `--backup-dir`, exclusive
  backup, exclusive non-overwriting destination creation, and a reversible move receipt.
  Protected entries and final/highest version evidence cannot be moved.
- `archive-plan` is strictly read-only on the vault, writes exclusively outside the vault,
  keeps `can_move = False` everywhere, and returns `UNKNOWN` whenever date basis, physical
  media id, or copy verification is incomplete. Batch cold-archive apply is NOT implemented.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections import deque
from datetime import date
from pathlib import Path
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
from .safe_io import read_restricted_bytes, resolve_vault_target, safe_walk_files, sha256_bytes, write_new_exclusive

MAX_BFS_HOPS = 4
MAX_BFS_FILES = 1024
_MAX_SCAN_BYTES = 5_000_000
_PROJECT_ZONE = frozenset({"projects"})
_WARM_ARCHIVE_ZONES = frozenset({"projects", "inbox"})
_DEST_ZONES = frozenset({"projects", "inbox", "restricted_history"})
_PLAN_ZONES = frozenset({"restricted_history", "projects", "inbox"})

_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]\r\n]*\]\((?:<([^<>\r\n]+)>|([^)\r\n]+))\)")
_WIKILINK_RE = re.compile(r"(?<!!)\[\[([^\]\r\n]+)\]\]")
_EXTERNAL_SCHEME_RE = re.compile(r"^(?:https?|mailto):", re.IGNORECASE)
_VERS_RE = re.compile(r"(?<![A-Za-z0-9])V\d+(?:\.\d+){1,5}(?!\d|\.\d)", re.IGNORECASE)
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_ISO_DATE_EXACT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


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
    """Extract (markdown_targets, wikilink_targets) ignoring fenced and inline code."""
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
    """Resolve `[[target#anchor|alias]]` against indexed active-project files."""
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
        base_dir = (root_resolved / source_rel).parent
        joined = Path(os.path.normpath(str(base_dir.joinpath(*decoded.split("/")))))
        if not is_within_root(root_resolved, joined):
            return None, "PATH_ESCAPE"
        rel_posix = joined.relative_to(root_resolved).as_posix()
        for cand in (rel_posix, f"{rel_posix}.md"):
            hit = all_files_by_rel.get(cand.casefold())
            if hit is not None:
                return hit, None
        return None, None

    key = decoded.casefold()
    matches = all_files_by_name.get(key) if key.endswith(".md") else all_files_by_stem.get(key)
    if not matches:
        return None, None
    if len(matches) > 1:
        return None, "AMBIGUOUS_WIKILINK"
    return matches[0], None


def _collect_active_seeds(root_resolved: Path, layout_res: dict[str, object]) -> list[str]:
    seeds: list[str] = []
    seen: set[str] = set()

    def _add(rel: str) -> None:
        key = rel.casefold()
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
    """BFS active dependency tracer from all registered active project entries."""
    proj_root_rel = layout_res.get("roots", {}).get("projects")  # type: ignore[union-attr]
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
                all_files_by_rel[rel.casefold()] = rel
                p = Path(rel)
                all_files_by_name.setdefault(p.name.casefold(), []).append(rel)
                all_files_by_stem.setdefault(p.stem.casefold(), []).append(rel)

    seeds = _collect_active_seeds(root_resolved, layout_res)
    visited: dict[str, int] = {}
    queue: deque[tuple[str, int]] = deque()
    ambiguous_wikilinks: list[dict[str, object]] = []
    boundary_exceeded = False
    budget_exceeded = False

    for s_rel in seeds:
        s_key = s_rel.casefold()
        if s_key not in visited:
            if len(visited) >= max_files:
                budget_exceeded = True
                break
            visited[s_key] = 0
            queue.append((s_rel, 0))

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
            tgt_key = tgt_rel.casefold()
            if tgt_key in visited:
                continue
            if not (root_resolved / tgt_rel).exists():
                continue
            if depth >= max_hops:
                boundary_exceeded = True
                continue
            if len(visited) >= max_files:
                budget_exceeded = True
                continue
            visited[tgt_key] = depth + 1
            queue.append((tgt_rel, depth + 1))

    reachable = sorted(
        all_files_by_rel.get(k, k) for k in visited.keys()
    )
    safe_to_judge = (
        not boundary_exceeded
        and not budget_exceeded
        and not ambiguous_wikilinks
        and not unverified_edges
    )
    return {
        "max_hops": max_hops,
        "max_files": max_files,
        "visited_count": len(visited),
        "reachable": reachable,
        "boundary_exceeded": boundary_exceeded,
        "budget_exceeded": budget_exceeded,
        "ambiguous_wikilinks": ambiguous_wikilinks,
        "unverified_edges": unverified_edges,
        "safe_to_judge": safe_to_judge,
    }


def _version_tuple(token: str) -> tuple[int, ...]:
    return tuple(int(part) for part in token[1:].split("."))


def _is_final_version_evidence(target_path: Path) -> bool:
    """Protect sole or highest-version file in its directory's version family."""
    matches = list(_VERS_RE.finditer(target_path.name))
    if len(matches) != 1:
        return False
    my_ver = _version_tuple(matches[0].group(0))
    family = _VERS_RE.sub("{version}", target_path.name).casefold()
    same_family_versions: list[tuple[int, ...]] = []
    try:
        with os.scandir(target_path.parent) as it:
            for entry in it:
                em = list(_VERS_RE.finditer(entry.name))
                if len(em) != 1:
                    continue
                ef = _VERS_RE.sub("{version}", entry.name).casefold()
                if ef == family:
                    same_family_versions.append(_version_tuple(em[0].group(0)))
    except OSError:
        return True
    if len(same_family_versions) <= 1:
        return True
    return my_ver >= max(same_family_versions)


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
    """Preview (default) or apply a single approved warm-archive move with full dependency guards."""
    if is_unc_or_device_path(root_str):
        return _fail("UNC_PATH_REJECTED", can_move=False)
    if is_unsupported_windows_path_form(root_str):
        return _fail("UNSUPPORTED_PATH_FORM", can_move=False)

    layout_res = detect_layout(root_str, requested=requested_layout, legacy_only=legacy_only)
    if layout_res["status"] != PASS:
        status = str(layout_res["status"])
        return {"schema": 1, "status": status, "reason": str(layout_res["reason"]), "can_move": False}, exit_code_for(status)
    if not layout_res.get("entry_ready"):
        return _fail("INDEX_MISSING", can_move=False)

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        return _fail(root_err or "INVALID_DIRECTORY", can_move=False)

    target_path, norm_target, t_err = resolve_vault_target(
        root, target_rel, allowed_zones=_WARM_ARCHIVE_ZONES, expect_dir=False, reject_hardlinks=True
    )
    if t_err is not None or target_path is None or norm_target is None:
        return _fail(t_err or "INVALID_TARGET", can_move=False)

    target_raw, _tr, tr_err = read_restricted_bytes(
        root, norm_target, allowed_zones=_WARM_ARCHIVE_ZONES, max_bytes=_MAX_SCAN_BYTES
    )
    if tr_err is not None or target_raw is None:
        return _fail(tr_err or "UNREADABLE_FILE", can_move=False)
    target_sha = sha256_bytes(target_raw)

    blockers: list[str] = []
    protected_entries = {s.casefold() for s in _collect_active_seeds(root, layout_res)}
    if norm_target.casefold() in protected_entries:
        blockers.append("PROTECTED_ENTRY_BLOCKED")
    if _is_final_version_evidence(target_path):
        blockers.append("FINAL_EVIDENCE_PROTECTED")

    deps = trace_active_dependencies(root, layout_res)
    reachable_folded = {r.casefold() for r in deps["reachable"]}  # type: ignore[union-attr]
    if norm_target.casefold() in reachable_folded:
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

    move_id = uuid.uuid4().hex[:16]
    backup_name = f"archive-backup-{move_id}.bak"
    receipt_name = f"archive-receipt-{move_id}.json"

    bak_ok, bak_err = write_new_exclusive(backup_dir / backup_name, target_raw, temp_prefix="abak")
    if not bak_ok:
        return _fail(bak_err or "BACKUP_FAILED", can_move=False)

    dst_ok, dst_err = write_new_exclusive(dest_file, target_raw, temp_prefix="amov")
    if not dst_ok:
        return _fail(dst_err or "DESTINATION_WRITE_FAILED", can_move=False, backup_name=backup_name)

    latest_src, _lr, latest_err = read_restricted_bytes(
        root, norm_target, allowed_zones=_WARM_ARCHIVE_ZONES, max_bytes=_MAX_SCAN_BYTES
    )
    if latest_err is not None or latest_src is None or sha256_bytes(latest_src) != target_sha:
        return _fail("SOURCE_CHANGED_AFTER_COPY", can_move=False, backup_name=backup_name, dest_rel=norm_dest_rel)

    try:
        target_path.unlink()
    except OSError:
        return _fail("SOURCE_REMOVE_FAILED", can_move=False, backup_name=backup_name, dest_rel=norm_dest_rel)

    receipt_obj = {
        "schema": 1,
        "action": "WARM_ARCHIVE_SINGLE_MOVE",
        "target_rel": norm_target,
        "dest_rel": norm_dest_rel,
        "sha256": target_sha,
        "backup_name": backup_name,
    }
    receipt_bytes = (json.dumps(receipt_obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    rec_ok, rec_err = write_new_exclusive(backup_dir / receipt_name, receipt_bytes, temp_prefix="arec")
    if not rec_ok:
        return _fail(rec_err or "RECEIPT_WRITE_FAILED", can_move=False, backup_name=backup_name, dest_rel=norm_dest_rel)

    return {
        "schema": 1,
        "status": PASS,
        "reason": "MOVED_WITH_RECEIPT",
        "target_rel": norm_target,
        "dest_rel": norm_dest_rel,
        "sha256": target_sha,
        "backup_name": backup_name,
        "receipt_name": receipt_name,
    }, exit_code_for(PASS)


def _infer_date_basis(rel_posix: str, raw: bytes) -> str | None:
    m = _DATE_RE.search(rel_posix)
    if m:
        try:
            date.fromisoformat(m.group(1))
            return m.group(1)
        except ValueError:
            pass
    if rel_posix.casefold().endswith(".md"):
        try:
            head = raw[:4096].decode("utf-8-sig", errors="ignore")
        except Exception:
            return None
        m2 = _DATE_RE.search(head)
        if m2:
            try:
                date.fromisoformat(m2.group(1))
                return m2.group(1)
            except ValueError:
                pass
    return None


def _classify_cold_item(rel_posix: str) -> tuple[str, int]:
    low = rel_posix.casefold()
    if "temp-card" in low or "临时卡" in rel_posix:
        return "temp_card", 30
    if _VERS_RE.search(Path(rel_posix).name):
        return "versioned_old", 90
    return "other", 90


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
    missing_dates = 0
    for _abs_p, rel in walked:
        raw, norm_rel, r_err = read_restricted_bytes(root, rel, allowed_zones=_PLAN_ZONES, max_bytes=_MAX_SCAN_BYTES)
        if r_err is not None or raw is None or norm_rel is None:
            items.append({"rel_path": rel, "status": UNKNOWN, "reason": r_err or "UNREADABLE_FILE", "can_move": False})
            missing_dates += 1
            continue
        date_basis = _infer_date_basis(norm_rel, raw)
        age_days: int | None = None
        if date_basis is None:
            missing_dates += 1
        elif today_dt is not None:
            age_days = (today_dt - date.fromisoformat(date_basis)).days
        category, retention_days = _classify_cold_item(norm_rel)
        items.append(
            {
                "rel_path": norm_rel,
                "size_bytes": len(raw),
                "sha256": sha256_bytes(raw),
                "category": category,
                "date_basis": date_basis,
                "age_days": age_days,
                "retention_threshold_days": retention_days,
                "retention_reason": "MANUAL_REVIEW_REQUIRED",
                "can_move": False,
            }
        )

    evidence_issues: list[str] = []
    if today_dt is None:
        evidence_issues.append("TODAY_DATE_MISSING")
    if not media_id or not media_id.strip():
        evidence_issues.append("MEDIA_ID_MISSING")
    if not copy_verified:
        evidence_issues.append("COPY_NOT_VERIFIED")
    if missing_dates > 0:
        evidence_issues.append("DATE_BASIS_INCOMPLETE")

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
