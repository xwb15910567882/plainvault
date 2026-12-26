"""Supervised legacy-to-V2 vault migration (`ops refactor-tree`, Contract 5).

Safety boundaries:
- Strictly stdlib Python 3.12+; zero network, subprocess, or user-directory probes.
- Mutually exclusive modes: `dry-run` (default), `apply`, `verify`, `rollback`.
- `work_dir` and `backup_dir` MUST lie strictly outside the vault and not overlap;
  the tool directory and current working directory MUST NOT reside inside the vault.
- Never auto-merges mixed/dual roots, never follows symlinks/junctions/reparse points,
  and never reads private/frozen/restricted file bodies unless explicitly approved.
- Historical version files, DECISIONS.md, and drafts are moved byte-for-byte intact
  without rewriting links. Only active entry files receive deterministic relative link
  rewrites.
- Outputs, plans, and journals never echo host absolute paths or file body contents.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import unquote

from . import (
    FAIL,
    PASS,
    UNKNOWN,
    WARN,
    __version__,
    check_no_links_up_to,
    exit_code_for,
    has_control_chars,
    is_reparse_or_link,
    is_unc_or_device_path,
    is_unsupported_windows_path_form,
    is_within_root,
    validate_safe_dir,
    validate_safe_file,
)
from .layout import (
    HIDDEN_DIRS,
    LAYOUT_CLASSIC,
    LAYOUT_LEGACY,
    LAYOUT_V2,
    V2_ROOTS,
    detect_layout,
)
from .lint import run_lint
from .locks import run_check_locks
from .safe_io import (
    _is_formal_version_filename,
    _remove_quiet,
    _write_temp_synced,
    sha256_bytes,
    write_new_exclusive,
)

PLAN_SCHEMA_VERSION = 1
JOURNAL_SCHEMA_VERSION = 1

V2_INIT_EXTRA_DIRS: tuple[str, ...] = (
    "01-Profile-个人档案",
    "02-Projects-项目",
    "03-Inbox-收件箱/Candidates-候选",
    "03-Inbox-收件箱/Pending-待确认",
    "03-Inbox-收件箱/收集箱",
    "04-Archive-归档/History-历史版本",
    "04-Archive-归档/Deploy-系统部署",
    "04-Archive-归档/受限历史",
    "05-System-系统/Templates-模板",
)

_IGNORED_TOP_DIRS = frozenset(HIDDEN_DIRS | {".git", ".cache", "__pycache__"})
_SHA64_RE = re.compile(r"^[0-9A-F]{64}$")
_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")
_EXTERNAL_SCHEME_RE = re.compile(r"^(?:https?|mailto):", re.IGNORECASE)
_RESTRICTED_SEGMENTS = frozenset({"受限历史", "restricted-history"})
_HISTORY_SEGMENTS = frozenset({"docs", "drafts", "history-历史版本", "history"})
_LEGACY_TOP_ROOTS = ("personal", "projects", "inbox", "templates")
_CLASSIC_TOP_ROOTS = ("10-项目",)
_MAX_META_READ_BYTES = 16 * 1024 * 1024
_MAX_REWRITE_BYTES = 5_000_000

# Optional fault-injection hook used strictly by unit tests to simulate crashes.
_after_action_hook: Callable[[str, str], None] | None = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json_bytes(payload: dict[str, object]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def compute_plan_sha256(plan: dict[str, object]) -> str:
    body = {k: v for k, v in plan.items() if k != "plan_sha256"}
    return sha256_bytes(_canonical_json_bytes(body))


def compute_journal_sha256(journal: dict[str, object]) -> str:
    body = {k: v for k, v in journal.items() if k != "journal_sha256"}
    return sha256_bytes(_canonical_json_bytes(body))


def _reject_non_finite(token: str) -> None:
    raise ValueError(f"non-finite JSON constant: {token}")


def _lexical_error(path_str: str) -> str | None:
    if not isinstance(path_str, str) or not path_str.strip() or has_control_chars(path_str):
        return "INVALID_PATH"
    if is_unc_or_device_path(path_str):
        return "UNC_PATH_REJECTED"
    if is_unsupported_windows_path_form(path_str):
        return "UNSUPPORTED_PATH_FORM"
    return None


def _fail(reason: str, **extra: object) -> tuple[dict[str, object], int]:
    payload: dict[str, object] = {"schema": PLAN_SCHEMA_VERSION, "status": FAIL, "reason": reason}
    payload.update(extra)
    return payload, exit_code_for(FAIL)


def _paths_overlap(a: Path, b: Path) -> bool:
    return a == b or is_within_root(a, b) or is_within_root(b, a)


def _root_identity(root: Path) -> dict[str, object]:
    st = os.lstat(root)
    return {
        "root_sha256": sha256_bytes(str(root).encode("utf-8")),
        "dev": int(getattr(st, "st_dev", 0)),
        "ino": int(getattr(st, "st_ino", 0)),
    }


def _stat_no_follow(path: Path) -> tuple[os.stat_result | None, str | None]:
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


def _read_regular_single_bytes(path: Path, *, max_bytes: int = _MAX_META_READ_BYTES) -> tuple[bytes | None, str | None]:
    st, err = _stat_no_follow(path)
    if err is not None or st is None:
        return None, err or "UNREADABLE_FILE"
    if not stat.S_ISREG(st.st_mode):
        return None, "UNSAFE_FILE_TYPE"
    if st.st_nlink > 1:
        return None, "HARDLINK_DETECTED"
    if st.st_size > max_bytes:
        return None, "FILE_TOO_LARGE"
    try:
        return path.read_bytes(), None
    except OSError:
        return None, "UNREADABLE_FILE"


def _write_json_atomic(target: Path, payload: dict[str, object]) -> tuple[bool, str | None]:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False).encode("utf-8") + b"\n"
    if target.exists():
        st, err = _stat_no_follow(target)
        if err is not None or st is None or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            return False, "UNSAFE_JOURNAL_TARGET"
    tmp, w_err = _write_temp_synced(target.parent, "jrn", raw, "journal")
    if w_err is not None or tmp is None:
        return False, w_err or "JOURNAL_WRITE_FAILED"
    try:
        os.replace(tmp, target)
    except OSError:
        _remove_quiet(tmp)
        return False, "JOURNAL_REPLACE_FAILED"
    rb, rb_err = _read_regular_single_bytes(target)
    if rb_err is not None or rb != raw:
        return False, "JOURNAL_READBACK_MISMATCH"
    return True, None


def _write_json_exclusive(target: Path, payload: dict[str, object]) -> tuple[bool, str | None]:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False).encode("utf-8") + b"\n"
    return write_new_exclusive(target, raw, temp_prefix="plan")


def _load_json_strict(path: Path) -> tuple[dict[str, object] | None, str | None]:
    raw, err = _read_regular_single_bytes(path)
    if err is not None or raw is None:
        return None, err or "UNREADABLE_JSON"
    try:
        parsed = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_non_finite)
    except (ValueError, UnicodeDecodeError):
        return None, "INVALID_JSON"
    if not isinstance(parsed, dict):
        return None, "INVALID_JSON"
    return parsed, None


def map_legacy_rel_to_v2(rel_posix: str, source_layout: str) -> str:
    """Deterministically map a vault-relative POSIX path from legacy/classic to V2."""
    norm = posixpath.normpath(rel_posix)
    if norm.startswith("./"):
        norm = norm[2:]
    parts = norm.split("/")
    if not parts or norm in (".", ""):
        return rel_posix
    first_cf = parts[0].casefold()

    if source_layout == LAYOUT_CLASSIC:
        if parts[0] == "10-项目":
            return "/".join(["02-Projects-项目", *parts[1:]])
        return norm

    if source_layout == LAYOUT_LEGACY:
        if first_cf == "projects":
            return "/".join(["02-Projects-项目", *parts[1:]])
        if first_cf == "personal":
            return "/".join(["01-Profile-个人档案", *parts[1:]])
        if first_cf == "templates":
            return "/".join(["05-System-系统/Templates-模板", *parts[1:]])
        if first_cf == "inbox":
            if len(parts) == 1:
                return "03-Inbox-收件箱"
            sub_cf = parts[1].casefold()
            if len(parts) == 2 and sub_cf in ("readme.md", "quick-notes.md"):
                return f"03-Inbox-收件箱/收集箱/{parts[1]}"
            if sub_cf == "candidates":
                return "/".join(["03-Inbox-收件箱/Candidates-候选", *parts[2:]]) if len(parts) > 2 else "03-Inbox-收件箱/Candidates-候选"
            if sub_cf == "pending":
                return "/".join(["03-Inbox-收件箱/Pending-待确认", *parts[2:]]) if len(parts) > 2 else "03-Inbox-收件箱/Pending-待确认"
            return "/".join(["03-Inbox-收件箱/Pending-待确认", *parts[1:]])
        return norm

    raise ValueError(f"unsupported source layout: {source_layout}")


def _split_dest_and_title(inner: str) -> tuple[str, str, str, bool, str] | None:
    """Parse inner content of `(...)` in an inline Markdown link.

    Returns (leading_ws, dest, tail_with_title_and_ws, angled, trailing_ws) or None.
    """
    n = len(inner)
    p = 0
    while p < n and inner[p] in (" ", "\t"):
        p += 1
    lead = inner[:p]
    if p >= n:
        return None
    if inner[p] == "<":
        gt = inner.find(">", p + 1)
        if gt == -1 or "<" in inner[p + 1 : gt]:
            return None
        dest = inner[p + 1 : gt]
        after = gt + 1
        angled = True
    else:
        k = p
        depth = 0
        while k < n:
            ch = inner[k]
            if ch in (" ", "\t"):
                break
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    return None
                depth -= 1
            k += 1
        if depth != 0:
            return None
        dest = inner[p:k]
        after = k
        angled = False
    tail = inner[after:]
    return lead, dest, tail, angled, ""


def _split_path_and_suffix(dest: str) -> tuple[str, str]:
    idxs = [pos for pos in (dest.find("#"), dest.find("?")) if pos != -1]
    if not idxs:
        return dest, ""
    cut = min(idxs)
    return dest[:cut], dest[cut:]


def _rewrite_link_line(
    line: str,
    old_rel: str,
    new_rel: str,
    move_map_folded: dict[str, str],
) -> tuple[str, int]:
    """Rewrite inline Markdown links on one non-fenced line, skipping inline code spans."""
    old_dir = posixpath.dirname(old_rel)
    new_dir = posixpath.dirname(new_rel)
    out: list[str] = []
    n = len(line)
    i = 0
    rewritten = 0

    while i < n:
        ch = line[i]
        # Skip balanced inline code spans verbatim.
        if ch == "`":
            j = i
            while j < n and line[j] == "`":
                j += 1
            tick_len = j - i
            k = j
            close_end = -1
            while k < n:
                if line[k] != "`":
                    k += 1
                    continue
                m = k
                while m < n and line[m] == "`":
                    m += 1
                if m - k == tick_len:
                    close_end = m
                    break
                k = m
            if close_end != -1:
                out.append(line[i:close_end])
                i = close_end
                continue
            out.append(line[i:j])
            i = j
            continue

        # Attempt inline link parse at `[` (skipping image links `![...]`).
        if ch == "[" and (i == 0 or line[i - 1] != "!"):
            rb = line.find("]", i + 1)
            if rb != -1 and rb + 1 < n and line[rb + 1] == "(" and "`" not in line[i + 1 : rb]:
                # Scan matching closing ')' honoring angle dest, quotes, and balanced parens.
                pos = rb + 2
                depth = 1
                in_quote = ""
                in_angle = False
                rp = -1
                while pos < n:
                    c = line[pos]
                    if in_quote:
                        if c == "\\":
                            pos += 2
                            continue
                        if c == in_quote:
                            in_quote = ""
                    elif in_angle:
                        if c == ">":
                            in_angle = False
                    else:
                        if c == "<" and line[rb + 2 : pos].strip() == "":
                            in_angle = True
                        elif c in ('"', "'"):
                            in_quote = c
                        elif c == "(":
                            depth += 1
                        elif c == ")":
                            depth -= 1
                            if depth == 0:
                                rp = pos
                                break
                    pos += 1
                if rp != -1:
                    label = line[i + 1 : rb]
                    inner = line[rb + 2 : rp]
                    parsed = _split_dest_and_title(inner)
                    if parsed is not None:
                        lead, dest, tail, angled, _unused = parsed
                        path_part, suffix = _split_path_and_suffix(dest)
                        if (
                            path_part
                            and not path_part.startswith(("#", "/", "\\"))
                            and "\\" not in path_part
                            and not _EXTERNAL_SCHEME_RE.match(path_part)
                            and ":" not in path_part
                        ):
                            decoded_path = unquote(path_part)
                            if (
                                decoded_path
                                and "\\" not in decoded_path
                                and ":" not in decoded_path
                                and not decoded_path.startswith("/")
                            ):
                                old_target_rel = posixpath.normpath(
                                    posixpath.join(old_dir, decoded_path) if old_dir else decoded_path
                                )
                                if (
                                    old_target_rel not in (".", "..")
                                    and not old_target_rel.startswith("../")
                                ):
                                    new_target_rel = move_map_folded.get(old_target_rel.casefold(), old_target_rel)
                                    if new_target_rel != old_target_rel or new_dir != old_dir:
                                        new_rel_path = posixpath.relpath(new_target_rel, new_dir or ".")
                                        if "%20" in path_part:
                                            new_rel_path = new_rel_path.replace(" ", "%20")
                                        new_dest = new_rel_path + suffix
                                        if new_dest != dest:
                                            new_label = new_dest if label == dest else label
                                            dest_fmt = f"<{new_dest}>" if angled else new_dest
                                            out.append(f"[{new_label}]({lead}{dest_fmt}{tail})")
                                            rewritten += 1
                                            i = rp + 1
                                            continue
                    out.append(line[i : rp + 1])
                    i = rp + 1
                    continue

        out.append(ch)
        i += 1

    return "".join(out), rewritten


def rewrite_markdown_links_for_move(
    text: str,
    old_rel: str,
    new_rel: str,
    move_map_folded: dict[str, str],
) -> tuple[str, int]:
    """Rewrite relative Markdown links in an active entry file preserving fences & formatting."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    active_fence: tuple[str, int] | None = None
    total = 0
    for raw_line in lines:
        stripped = raw_line.strip()
        if active_fence is not None:
            fc, fl = active_fence
            if re.match(rf"^{re.escape(fc)}{{{fl},}}\s*$", stripped):
                active_fence = None
            out.append(raw_line)
            continue
        m_fence = _FENCE_OPEN_RE.match(stripped)
        if m_fence:
            marker, info = m_fence.group(1), m_fence.group(2)
            if marker[0] != "`" or "`" not in info:
                active_fence = (marker[0], len(marker))
                out.append(raw_line)
                continue
        new_line, count = _rewrite_link_line(raw_line, old_rel, new_rel, move_map_folded)
        total += count
        out.append(new_line)
    return "".join(out), total


def _is_restricted_or_private(rel_posix: str, frozen_keys: set[str]) -> str | None:
    parts = rel_posix.split("/")
    low_parts = [p.casefold() for p in parts]
    if low_parts[0] in ("personal", "01-profile-个人档案") or low_parts[-1] == "user.md":
        return "private_opaque"
    if any(p in _RESTRICTED_SEGMENTS for p in low_parts):
        return "restricted_opaque"
    if low_parts[0] in ("projects", "10-项目", "02-projects-项目") and len(parts) >= 2:
        slug_key = parts[1].casefold()
        if len(parts) == 2 and slug_key.endswith(".md"):
            slug_key = slug_key[:-3]
        if slug_key in frozen_keys:
            return "frozen_opaque"
    return None


def _is_active_entry_for_rewrite(rel_posix: str, source_layout: str, active_entries_folded: set[str]) -> bool:
    rel_cf = rel_posix.casefold()
    if rel_cf in ("ai-index.md", "ai-policy.md", "agents.md", "claude.md", "copy_to_your_agent.md"):
        return True
    if rel_cf in active_entries_folded:
        return True
    parts = rel_posix.split("/")
    low_parts = [p.casefold() for p in parts]
    if len(parts) == 2 and low_parts[0] == "inbox" and low_parts[1] == "readme.md":
        return True
    if low_parts[0] == "templates" and low_parts[-1].endswith(".md"):
        return True
    _ = source_layout
    return False


def _is_history_verbatim(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    low_parts = [p.casefold() for p in parts]
    name = parts[-1]
    if name.casefold() == "decisions.md":
        return True
    if _is_formal_version_filename(name):
        return True
    if any(seg in _HISTORY_SEGMENTS for seg in low_parts[1:-1]):
        return True
    return False


def _validate_isolation_and_cwd(
    root_str: str,
    work_dir_str: str,
    backup_dir_str: str,
    plan_path_str: str | None,
    *,
    mode: str,
) -> tuple[Path | None, Path | None, Path | None, Path | None, str | None]:
    for raw in (root_str, work_dir_str, backup_dir_str):
        lex = _lexical_error(raw)
        if lex is not None:
            return None, None, None, None, lex
    if plan_path_str is not None:
        lex_p = _lexical_error(plan_path_str)
        if lex_p is not None:
            return None, None, None, None, lex_p

    root, r_err = validate_safe_dir(root_str)
    if r_err is not None or root is None:
        return None, None, None, None, r_err or "INVALID_DIRECTORY"
    work_dir, w_err = validate_safe_dir(work_dir_str)
    if w_err is not None or work_dir is None:
        return None, None, None, None, w_err or "INVALID_WORK_DIR"
    backup_dir, b_err = validate_safe_dir(backup_dir_str)
    if b_err is not None or backup_dir is None:
        return None, None, None, None, b_err or "INVALID_BACKUP_DIR"

    if _paths_overlap(root, work_dir):
        return None, None, None, None, "WORK_DIR_OVERLAPS_VAULT"
    if _paths_overlap(root, backup_dir):
        return None, None, None, None, "BACKUP_DIR_OVERLAPS_VAULT"
    if _paths_overlap(work_dir, backup_dir):
        return None, None, None, None, "WORK_AND_BACKUP_OVERLAP"

    ops_dir = Path(__file__).resolve().parent
    try:
        cwd_resolved = Path(os.getcwd()).resolve(strict=True)
    except OSError:
        return None, None, None, None, "INVALID_CWD"
    if is_within_root(root, ops_dir) or is_within_root(root, cwd_resolved):
        return None, None, None, None, "TOOL_OR_CWD_INSIDE_VAULT"

    plan_path: Path | None = None
    if plan_path_str is not None:
        if mode == "dry-run":
            raw_p = Path(plan_path_str)
            if not raw_p.is_absolute():
                return None, None, None, None, "PLAN_PATH_OUTSIDE_WORK_DIR"
            parent_dir, pd_err = validate_safe_dir(str(raw_p.parent))
            if pd_err is not None or parent_dir is None:
                return None, None, None, None, pd_err or "INVALID_PLAN_PATH"
            if not is_within_root(work_dir, parent_dir):
                return None, None, None, None, "PLAN_PATH_OUTSIDE_WORK_DIR"
            if not raw_p.name or raw_p.name in (".", ".."):
                return None, None, None, None, "INVALID_PLAN_PATH"
            cand = parent_dir / raw_p.name
            if is_reparse_or_link(cand):
                return None, None, None, None, "UNSAFE_LINK_DETECTED"
            if cand.exists():
                return None, None, None, None, "PLAN_FILE_ALREADY_EXISTS"
            plan_path = cand
        else:
            p_res, p_err = validate_safe_file(plan_path_str, reject_hardlinks=True)
            if p_err is not None or p_res is None:
                return None, None, None, None, p_err or "INVALID_PLAN_FILE"
            if not is_within_root(work_dir, p_res):
                return None, None, None, None, "PLAN_PATH_OUTSIDE_WORK_DIR"
            plan_path = p_res

    return root, work_dir, backup_dir, plan_path, None


def _build_plan_core(
    root: Path,
    *,
    approve_restricted_move: bool,
    max_path_len: int,
) -> tuple[dict[str, object] | None, str | None, dict[str, bytes]]:
    """Build deterministic migration plan core without writing any file."""
    det = detect_layout(str(root), requested="auto")
    if det["status"] != PASS:
        return None, str(det["reason"]), {}
    if det.get("entry_ready") is not True:
        return None, str(det["reason"] or "INDEX_NOT_READY"), {}
    src_layout = det.get("layout")
    if src_layout == LAYOUT_V2:
        return None, "ALREADY_V2_LAYOUT", {}
    if src_layout not in (LAYOUT_LEGACY, LAYOUT_CLASSIC):
        return None, "UNSUPPORTED_SOURCE_LAYOUT", {}

    legacy_names = _LEGACY_TOP_ROOTS if src_layout == LAYOUT_LEGACY else _CLASSIC_TOP_ROOTS
    legacy_keys = {n.casefold() for n in legacy_names}
    projects = det.get("projects") or []
    frozen_keys: set[str] = set()
    active_entries_folded: set[str] = set()
    for proj in projects:
        if not isinstance(proj, dict):
            continue
        pid = str(proj.get("id", ""))
        p_status = proj.get("status")
        if p_status == "frozen":
            frozen_keys.add(pid.casefold())
        elif p_status == "active":
            entry = proj.get("entry")
            curr = proj.get("current")
            if isinstance(entry, str) and entry:
                active_entries_folded.add(entry.casefold())
            if isinstance(curr, str) and curr:
                active_entries_folded.add(curr.casefold())

    ignored_hidden_dirs: list[str] = []
    legacy_roots_present: list[str] = []
    discovered_files: list[tuple[Path, str]] = []
    conflicts: list[dict[str, object]] = []

    try:
        top_entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError:
        return None, "UNREADABLE_DIR", {}

    for entry in top_entries:
        ename = entry.name
        if ename in _IGNORED_TOP_DIRS:
            ignored_hidden_dirs.append(ename)
            continue
        ep = Path(entry.path)
        st, st_err = _stat_no_follow(ep)
        if st_err == "UNSAFE_LINK_DETECTED":
            conflicts.append({"code": "UNSAFE_LINK_DETECTED", "path": ename})
            continue
        if st_err is not None or st is None:
            conflicts.append({"code": "UNREADABLE_ENTRY", "path": ename})
            continue
        if stat.S_ISDIR(st.st_mode):
            if ename.casefold() in legacy_keys:
                legacy_roots_present.append(ename)
                stack = [ep]
                while stack:
                    cur = stack.pop()
                    try:
                        sub_entries = sorted(os.scandir(cur), key=lambda e: e.name)
                    except OSError:
                        conflicts.append({"code": "UNREADABLE_DIR", "path": cur.relative_to(root).as_posix()})
                        continue
                    for se in sub_entries:
                        sp = Path(se.path)
                        rel_p = sp.relative_to(root).as_posix()
                        if se.name in _IGNORED_TOP_DIRS:
                            ignored_hidden_dirs.append(rel_p)
                            continue
                        sst, s_err = _stat_no_follow(sp)
                        if s_err == "UNSAFE_LINK_DETECTED":
                            conflicts.append({"code": "UNSAFE_LINK_DETECTED", "path": rel_p})
                            continue
                        if s_err is not None or sst is None:
                            conflicts.append({"code": "UNREADABLE_ENTRY", "path": rel_p})
                            continue
                        if stat.S_ISDIR(sst.st_mode):
                            stack.append(sp)
                        elif stat.S_ISREG(sst.st_mode):
                            if sst.st_nlink > 1:
                                conflicts.append({"code": "HARDLINK_DETECTED", "path": rel_p})
                                continue
                            discovered_files.append((sp, rel_p))
                        else:
                            conflicts.append({"code": "UNSAFE_FILE_TYPE", "path": rel_p})
            continue
        if stat.S_ISREG(st.st_mode):
            if st.st_nlink > 1:
                conflicts.append({"code": "HARDLINK_DETECTED", "path": ename})
                continue
            discovered_files.append((ep, ename))
        else:
            conflicts.append({"code": "UNSAFE_FILE_TYPE", "path": ename})

    discovered_files.sort(key=lambda item: item[1])
    move_map_folded: dict[str, str] = {}
    mapped_entries: list[tuple[Path, str, str]] = []
    dest_seen_folded: dict[str, str] = {}

    for fp, old_rel in discovered_files:
        new_rel = map_legacy_rel_to_v2(old_rel, src_layout)
        move_map_folded[old_rel.casefold()] = new_rel
        mapped_entries.append((fp, old_rel, new_rel))
        dest_key = new_rel.casefold()
        if dest_key in dest_seen_folded:
            conflicts.append({
                "code": "DESTINATION_CASE_COLLISION",
                "old_rel": old_rel,
                "collides_with": dest_seen_folded[dest_key],
                "new_rel": new_rel,
            })
        else:
            dest_seen_folded[dest_key] = old_rel
        if new_rel != old_rel:
            dest_abs = root.joinpath(*new_rel.split("/"))
            if len(str(dest_abs)) > max_path_len:
                conflicts.append({"code": "PATH_TOO_LONG", "old_rel": old_rel, "new_rel": new_rel})
            if dest_abs.exists() or is_reparse_or_link(dest_abs):
                conflicts.append({"code": "DESTINATION_ALREADY_EXISTS", "old_rel": old_rel, "new_rel": new_rel})

    moves: list[dict[str, object]] = []
    rewrites: list[dict[str, object]] = []
    restricted_unapproved: list[dict[str, object]] = []
    rewrite_payloads: dict[str, bytes] = {}

    for fp, old_rel, new_rel in mapped_entries:
        st_cur, st_err = _stat_no_follow(fp)
        if st_err is not None or st_cur is None or not stat.S_ISREG(st_cur.st_mode):
            conflicts.append({"code": st_err or "UNSAFE_FILE_TYPE", "path": old_rel})
            continue
        restricted_cls = _is_restricted_or_private(old_rel, frozen_keys)
        if restricted_cls is not None:
            if not approve_restricted_move:
                restricted_unapproved.append({
                    "old_rel": old_rel,
                    "new_rel": new_rel,
                    "category": restricted_cls,
                    "body_read": False,
                    "before_sha256": None,
                })
                continue
            raw, r_err = _read_regular_single_bytes(fp)
            if r_err is not None or raw is None:
                conflicts.append({"code": r_err or "UNREADABLE_FILE", "path": old_rel})
                continue
            if new_rel != old_rel:
                moves.append({
                    "old_rel": old_rel,
                    "new_rel": new_rel,
                    "category": restricted_cls,
                    "size": len(raw),
                    "before_sha256": sha256_bytes(raw),
                    "verbatim": True,
                })
            continue

        raw, r_err = _read_regular_single_bytes(fp)
        if r_err is not None or raw is None:
            conflicts.append({"code": r_err or "UNREADABLE_FILE", "path": old_rel})
            continue
        before_sha = sha256_bytes(raw)
        is_hist = _is_history_verbatim(old_rel)
        category = "history_verbatim" if is_hist else (
            "active_entry" if _is_active_entry_for_rewrite(old_rel, src_layout, active_entries_folded) else "regular"
        )
        if new_rel != old_rel:
            moves.append({
                "old_rel": old_rel,
                "new_rel": new_rel,
                "category": category,
                "size": len(raw),
                "before_sha256": before_sha,
                "verbatim": True,
            })

        if not is_hist and category == "active_entry" and len(raw) <= _MAX_REWRITE_BYTES:
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                continue
            has_bom = raw.startswith(b"\xef\xbb\xbf")
            new_text, count = rewrite_markdown_links_for_move(text, old_rel, new_rel, move_map_folded)
            if count > 0 and new_text != text:
                new_bytes = (b"\xef\xbb\xbf" if has_bom else b"") + new_text.encode("utf-8")
                rewrites.append({
                    "old_rel": old_rel,
                    "target_rel": new_rel,
                    "before_sha256": before_sha,
                    "after_sha256": sha256_bytes(new_bytes),
                    "rewritten_links": count,
                })
                rewrite_payloads[new_rel] = new_bytes

    conflicts.sort(key=lambda item: (str(item.get("code", "")), str(item.get("old_rel", item.get("path", "")))))
    moves.sort(key=lambda item: str(item["old_rel"]))
    rewrites.sort(key=lambda item: str(item["target_rel"]))
    restricted_unapproved.sort(key=lambda item: str(item["old_rel"]))
    legacy_roots_present.sort()
    ignored_hidden_dirs.sort()

    apply_ready = not conflicts and not restricted_unapproved
    core: dict[str, object] = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "helper_version": __version__,
        "source_layout": src_layout,
        "target_layout": LAYOUT_V2,
        "source_root_identity": _root_identity(root),
        "approve_restricted_move": bool(approve_restricted_move),
        "legacy_roots": legacy_roots_present,
        "ignored_hidden_dirs": ignored_hidden_dirs,
        "moves": moves,
        "rewrites": rewrites,
        "restricted_unapproved": restricted_unapproved,
        "conflicts": conflicts,
        "apply_ready": apply_ready,
        "required_v2_roots": sorted(V2_ROOTS.values()),
    }
    return core, None, rewrite_payloads


def _plan_drift_key(core: dict[str, object]) -> dict[str, object]:
    return {
        "source_layout": core.get("source_layout"),
        "target_layout": core.get("target_layout"),
        "source_root_identity": core.get("source_root_identity"),
        "legacy_roots": core.get("legacy_roots"),
        "ignored_hidden_dirs": core.get("ignored_hidden_dirs"),
        "moves": core.get("moves"),
        "rewrites": core.get("rewrites"),
        "restricted_unapproved": core.get("restricted_unapproved"),
        "conflicts": core.get("conflicts"),
    }


def _verify_loaded_plan(
    plan: dict[str, object],
    expected_sha: str,
    root: Path,
) -> str | None:
    norm_exp = expected_sha.strip().upper()
    if not _SHA64_RE.fullmatch(norm_exp):
        return "INVALID_EXPECTED_PLAN_SHA256"
    embedded = plan.get("plan_sha256")
    computed = compute_plan_sha256(plan)
    if not isinstance(embedded, str) or embedded.upper() != computed or computed != norm_exp:
        return "PLAN_SHA256_MISMATCH"
    if plan.get("schema_version") != PLAN_SCHEMA_VERSION:
        return "PLAN_SCHEMA_UNSUPPORTED"
    if plan.get("helper_version") != __version__:
        return "HELPER_VERSION_MISMATCH"
    if plan.get("source_root_identity") != _root_identity(root):
        return "SOURCE_ROOT_IDENTITY_MISMATCH"
    return None


def _is_dir_strictly_empty(directory: Path) -> tuple[bool, str | None]:
    st, err = _stat_no_follow(directory)
    if err is not None or st is None:
        return False, err or "UNREADABLE_DIR"
    if not stat.S_ISDIR(st.st_mode):
        return False, "NOT_A_DIRECTORY"
    try:
        with os.scandir(directory) as it:
            for _ in it:
                return False, None
    except OSError:
        return False, "UNREADABLE_DIR"
    return True, None


def _collect_empty_tree_bottom_up(root: Path, rel_root: str) -> tuple[list[str], str | None]:
    base = root.joinpath(*rel_root.split("/"))
    st, err = _stat_no_follow(base)
    if err == "FILE_MISSING":
        return [], None
    if err is not None or st is None:
        return [], err or "LEGACY_ROOT_NOT_EMPTY"
    if not stat.S_ISDIR(st.st_mode):
        return [], "LEGACY_ROOT_NOT_EMPTY"

    collected: list[str] = []
    stack: list[tuple[Path, bool]] = [(base, False)]
    while stack:
        cur, visited = stack.pop()
        if visited:
            collected.append(cur.relative_to(root).as_posix())
            continue
        cst, cerr = _stat_no_follow(cur)
        if cerr is not None or cst is None or not stat.S_ISDIR(cst.st_mode):
            return [], cerr or "LEGACY_ROOT_NOT_EMPTY"
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            return [], "UNREADABLE_DIR"
        stack.append((cur, True))
        for entry in entries:
            ep = Path(entry.path)
            est, eerr = _stat_no_follow(ep)
            if eerr is not None or est is None:
                return [], eerr or "LEGACY_ROOT_NOT_EMPTY"
            if not stat.S_ISDIR(est.st_mode):
                return [], "LEGACY_ROOT_NOT_EMPTY"
            stack.append((ep, False))
    return collected, None


def _ensure_dir_tracked(root: Path, rel_dir: str, created_dirs: list[str]) -> str | None:
    parts = [p for p in rel_dir.split("/") if p]
    cursor = root
    for part in parts:
        cursor = cursor / part
        if is_reparse_or_link(cursor):
            return "UNSAFE_LINK_DETECTED"
        if cursor.exists():
            st, err = _stat_no_follow(cursor)
            if err is not None or st is None or not stat.S_ISDIR(st.st_mode):
                return err or "NOT_A_DIRECTORY"
            continue
        try:
            cursor.mkdir(exist_ok=False)
            created_dirs.append(cursor.relative_to(root).as_posix())
        except OSError:
            return "DIR_CREATE_FAILED"
    return None


def _save_journal(journal_path: Path, journal: dict[str, object]) -> tuple[bool, str | None]:
    journal["journal_sha256"] = compute_journal_sha256(journal)
    return _write_json_atomic(journal_path, journal)


def _load_verified_journal(journal_path: Path, expected_plan_sha: str, root: Path) -> tuple[dict[str, object] | None, str | None]:
    journal, j_err = _load_json_strict(journal_path)
    if j_err is not None or journal is None:
        return None, j_err or "JOURNAL_INVALID"
    embedded = journal.get("journal_sha256")
    computed = compute_journal_sha256(journal)
    if not isinstance(embedded, str) or embedded.upper() != computed:
        return None, "JOURNAL_SHA256_MISMATCH"
    if journal.get("plan_sha256") != expected_plan_sha.strip().upper():
        return None, "JOURNAL_PLAN_MISMATCH"
    if journal.get("source_root_identity") != _root_identity(root):
        return None, "SOURCE_ROOT_IDENTITY_MISMATCH"
    return journal, None


def run_refactor_tree(
    root_str: str,
    work_dir_str: str,
    backup_dir_str: str,
    *,
    mode: str = "dry-run",
    plan_path_str: str | None = None,
    expected_plan_sha256: str | None = None,
    approve_restricted_move: bool = False,
    confirm_single_writer: bool = False,
    confirm_sync_idle: bool = False,
    confirm_backup_verified: bool = False,
    retire_empty_legacy_roots: bool = False,
    today_str: str | None = None,
    max_path_len: int = 240,
) -> tuple[dict[str, object], int]:
    """Execute one mutually exclusive mode of supervised legacy-to-V2 migration."""
    if mode not in ("dry-run", "apply", "verify", "rollback"):
        return _fail("INVALID_MODE")
    if retire_empty_legacy_roots and mode != "apply":
        return _fail("RETIRE_REQUIRES_APPLY")

    root, work_dir, backup_dir, plan_path, iso_err = _validate_isolation_and_cwd(
        root_str,
        work_dir_str,
        backup_dir_str,
        plan_path_str,
        mode=mode,
    )
    if iso_err is not None or root is None or work_dir is None or backup_dir is None:
        return _fail(iso_err or "INVALID_PATH")

    # ── DRY-RUN ───────────────────────────────────────────────────────────────
    if mode == "dry-run":
        core, build_err, _payloads = _build_plan_core(
            root,
            approve_restricted_move=approve_restricted_move,
            max_path_len=max_path_len,
        )
        if build_err is not None or core is None:
            return _fail(build_err or "DRY_RUN_FAILED")
        batch_id = f"mig-{uuid.uuid4().hex[:12]}"
        plan = dict(core)
        plan["batch_id"] = batch_id
        plan["created_at"] = _utc_now_iso()
        plan["plan_sha256"] = compute_plan_sha256(plan)
        target_plan = plan_path if plan_path is not None else (work_dir / f"plan-{batch_id}.json")
        ok, w_err = _write_json_exclusive(target_plan, plan)
        if not ok:
            return _fail(w_err or "PLAN_WRITE_FAILED")
        return {
            "schema": PLAN_SCHEMA_VERSION,
            "status": PASS,
            "reason": "DRY_RUN_OK",
            "mode": "dry-run",
            "batch_id": batch_id,
            "plan_filename": target_plan.name,
            "plan_sha256": plan["plan_sha256"],
            "source_layout": plan["source_layout"],
            "target_layout": LAYOUT_V2,
            "apply_ready": plan["apply_ready"],
            "counts": {
                "moves": len(plan["moves"]),  # type: ignore[arg-type]
                "rewrites": len(plan["rewrites"]),  # type: ignore[arg-type]
                "restricted_unapproved": len(plan["restricted_unapproved"]),  # type: ignore[arg-type]
                "conflicts": len(plan["conflicts"]),  # type: ignore[arg-type]
                "legacy_roots": len(plan["legacy_roots"]),  # type: ignore[arg-type]
                "ignored_hidden_dirs": len(plan["ignored_hidden_dirs"]),  # type: ignore[arg-type]
            },
            "conflicts": plan["conflicts"],
            "restricted_unapproved": plan["restricted_unapproved"],
            "legacy_roots": plan["legacy_roots"],
        }, exit_code_for(PASS)

    # All non-dry-run modes require an explicit approved plan and SHA-256.
    if plan_path is None:
        return _fail("PLAN_REQUIRED")
    if expected_plan_sha256 is None:
        return _fail("EXPECTED_PLAN_SHA256_REQUIRED")
    plan, p_err = _load_json_strict(plan_path)
    if p_err is not None or plan is None:
        return _fail(p_err or "INVALID_PLAN_FILE")
    pv_err = _verify_loaded_plan(plan, expected_plan_sha256, root)
    if pv_err is not None:
        return _fail(pv_err)

    batch_id = str(plan.get("batch_id", ""))
    if not batch_id or "/" in batch_id or "\\" in batch_id or ".." in batch_id:
        return _fail("INVALID_BATCH_ID")
    journal_path = work_dir / f"journal-{batch_id}.json"
    batch_backup_dir = backup_dir / batch_id

    # ── APPLY ─────────────────────────────────────────────────────────────────
    if mode == "apply":
        if not (confirm_single_writer and confirm_sync_idle and confirm_backup_verified):
            return _fail("CONFIRMATIONS_REQUIRED")
        lock_payload, _lock_code = run_check_locks()
        if lock_payload.get("status") == WARN:
            return _fail("WATCHED_PROCESS_ACTIVE", lock_precheck=lock_payload)

        # Batch 2: retire verified empty legacy roots under separate explicit flag.
        if retire_empty_legacy_roots:
            if not journal_path.exists():
                return _fail("JOURNAL_MISSING")
            journal, j_err = _load_verified_journal(journal_path, expected_plan_sha256, root)
            if j_err is not None or journal is None:
                return _fail(j_err or "JOURNAL_INVALID")
            if journal.get("phase") != "APPLIED_RESIDUAL_OLD_ROOTS":
                return _fail("INVALID_JOURNAL_PHASE_FOR_RETIRE", phase=journal.get("phase"))

            dirs_to_remove: list[str] = []
            for leg_root in plan.get("legacy_roots", []):  # type: ignore[union-attr]
                sub_dirs, c_err = _collect_empty_tree_bottom_up(root, str(leg_root))
                if c_err is not None:
                    return _fail(c_err, legacy_root=str(leg_root))
                dirs_to_remove.extend(sub_dirs)

            retired_record_path = batch_backup_dir / "retired-legacy-dirs.json"
            ok_rec, rec_err = _write_json_exclusive(
                retired_record_path,
                {
                    "batch_id": batch_id,
                    "plan_sha256": plan["plan_sha256"],
                    "retired_dirs": dirs_to_remove,
                    "recorded_at": _utc_now_iso(),
                },
            )
            if not ok_rec:
                return _fail(rec_err or "RETIRE_RECORD_WRITE_FAILED")

            retired_done: list[str] = []
            for rel_d in dirs_to_remove:
                dp = root.joinpath(*rel_d.split("/"))
                try:
                    dp.rmdir()
                    retired_done.append(rel_d)
                except OSError:
                    journal["retired_legacy_dirs"] = retired_done
                    journal["lock_precheck"] = lock_payload
                    _save_journal(journal_path, journal)
                    return _fail("LEGACY_ROOT_RMDIR_FAILED", retired_count=len(retired_done))

            journal["retired_legacy_dirs"] = retired_done
            journal["lock_precheck"] = lock_payload
            journal["phase"] = "APPLIED_COMPLETE"
            journal["updated_at"] = _utc_now_iso()
            j_ok, jw_err = _save_journal(journal_path, journal)
            if not j_ok:
                return _fail(jw_err or "JOURNAL_WRITE_FAILED")
            return {
                "schema": PLAN_SCHEMA_VERSION,
                "status": PASS,
                "reason": "LEGACY_ROOTS_RETIRED",
                "mode": "apply",
                "batch_id": batch_id,
                "phase": "APPLIED_COMPLETE",
                "retired_count": len(retired_done),
                "migration_complete": True,
                "lock_precheck": lock_payload,
            }, exit_code_for(PASS)

        # Batch 1: controlled backup, move, and entry rewrite.
        if plan.get("apply_ready") is not True:
            return _fail("PLAN_NOT_READY")
        if journal_path.exists() or is_reparse_or_link(journal_path):
            return _fail("JOURNAL_ALREADY_EXISTS_INSPECT_OR_ROLLBACK")
        if batch_backup_dir.exists() or is_reparse_or_link(batch_backup_dir):
            return _fail("BACKUP_BATCH_ALREADY_EXISTS")

        # Recompute dry-run live and fail closed on ANY drift.
        live_core, live_err, rewrite_payloads = _build_plan_core(
            root,
            approve_restricted_move=bool(plan.get("approve_restricted_move")),
            max_path_len=max_path_len,
        )
        if live_err is not None or live_core is None:
            return _fail(live_err or "LIVE_PRECHECK_FAILED")
        if _plan_drift_key(live_core) != _plan_drift_key(plan):
            return _fail("PLAN_DRIFT_DETECTED")

        # Create initial journal before any writes.
        move_actions: list[dict[str, object]] = [
            {
                "old_rel": m["old_rel"],
                "new_rel": m["new_rel"],
                "before_sha256": m["before_sha256"],
                "status": "PENDING",
            }
            for m in plan.get("moves", [])  # type: ignore[union-attr]
        ]
        rewrite_actions: list[dict[str, object]] = [
            {
                "old_rel": r["old_rel"],
                "target_rel": r["target_rel"],
                "before_sha256": r["before_sha256"],
                "after_sha256": r["after_sha256"],
                "status": "PENDING",
            }
            for r in plan.get("rewrites", [])  # type: ignore[union-attr]
        ]
        journal: dict[str, object] = {
            "schema_version": JOURNAL_SCHEMA_VERSION,
            "helper_version": __version__,
            "batch_id": batch_id,
            "plan_sha256": plan["plan_sha256"],
            "source_root_identity": plan["source_root_identity"],
            "phase": "IN_PROGRESS",
            "created_at": _utc_now_iso(),
            "updated_at": _utc_now_iso(),
            "lock_precheck": lock_payload,
            "backups": {},
            "created_dirs": [],
            "moves": move_actions,
            "rewrites": rewrite_actions,
            "retired_legacy_dirs": [],
        }
        j_ok, j_err = _save_journal(journal_path, journal)
        if not j_ok:
            return _fail(j_err or "JOURNAL_WRITE_FAILED")

        # Step 1: Exclusive backup of every file that will be moved or rewritten.
        try:
            batch_backup_dir.mkdir(parents=False, exist_ok=False)
        except OSError:
            return _fail("BACKUP_DIR_CREATE_FAILED")

        backup_targets: dict[str, str] = {}
        for m in plan.get("moves", []):  # type: ignore[union-attr]
            backup_targets[str(m["old_rel"])] = str(m["before_sha256"])
        for r in plan.get("rewrites", []):  # type: ignore[union-attr]
            backup_targets[str(r["old_rel"])] = str(r["before_sha256"])

        backups_map: dict[str, str] = {}
        for old_rel in sorted(backup_targets):
            src_fp = root.joinpath(*old_rel.split("/"))
            raw, r_err = _read_regular_single_bytes(src_fp)
            if r_err is not None or raw is None or sha256_bytes(raw) != backup_targets[old_rel]:
                journal["phase"] = "FAILED_BEFORE_MUTATION"
                _save_journal(journal_path, journal)
                return _fail("SOURCE_CHANGED_BEFORE_BACKUP", old_rel=old_rel)
            bak_rel = old_rel
            bak_fp = batch_backup_dir.joinpath(*bak_rel.split("/"))
            bak_fp.parent.mkdir(parents=True, exist_ok=True)
            b_ok, b_err = write_new_exclusive(bak_fp, raw, temp_prefix="mbak")
            if not b_ok:
                journal["phase"] = "FAILED_BEFORE_MUTATION"
                _save_journal(journal_path, journal)
                return _fail(b_err or "BACKUP_WRITE_FAILED", old_rel=old_rel)
            backups_map[old_rel] = bak_rel
        journal["backups"] = backups_map
        journal["updated_at"] = _utc_now_iso()
        j_ok, j_err = _save_journal(journal_path, journal)
        if not j_ok:
            return _fail(j_err or "JOURNAL_WRITE_FAILED")

        # Step 2: Ensure V2 required top-level roots exist and track newly created dirs.
        created_dirs: list[str] = []
        for req_dir in plan.get("required_v2_roots", []):  # type: ignore[union-attr]
            d_err = _ensure_dir_tracked(root, str(req_dir), created_dirs)
            if d_err is not None:
                journal["created_dirs"] = created_dirs
                journal["phase"] = "FAILED_PARTIAL"
                _save_journal(journal_path, journal)
                return _fail(d_err)
        journal["created_dirs"] = created_dirs
        _save_journal(journal_path, journal)

        # Step 3: Controlled moves (copy exclusively -> readback SHA -> remove old).
        for act in move_actions:
            old_rel = str(act["old_rel"])
            new_rel = str(act["new_rel"])
            exp_sha = str(act["before_sha256"])
            src_fp = root.joinpath(*old_rel.split("/"))
            dst_fp = root.joinpath(*new_rel.split("/"))

            parent_rel = posixpath.dirname(new_rel)
            if parent_rel:
                d_err = _ensure_dir_tracked(root, parent_rel, created_dirs)
                if d_err is not None:
                    journal["created_dirs"] = created_dirs
                    journal["phase"] = "FAILED_PARTIAL"
                    _save_journal(journal_path, journal)
                    return _fail(d_err, old_rel=old_rel)

            act["status"] = "INTENT_MOVE"
            journal["created_dirs"] = created_dirs
            journal["updated_at"] = _utc_now_iso()
            j_ok, j_err = _save_journal(journal_path, journal)
            if not j_ok:
                return _fail(j_err or "JOURNAL_WRITE_FAILED")

            raw, r_err = _read_regular_single_bytes(src_fp)
            if r_err is not None or raw is None or sha256_bytes(raw) != exp_sha:
                journal["phase"] = "FAILED_PARTIAL"
                _save_journal(journal_path, journal)
                return _fail("SOURCE_CHANGED_DURING_MOVE", old_rel=old_rel)

            w_ok, w_err = write_new_exclusive(dst_fp, raw, temp_prefix="mov")
            if not w_ok:
                journal["phase"] = "FAILED_PARTIAL"
                _save_journal(journal_path, journal)
                return _fail(w_err or "MOVE_WRITE_FAILED", new_rel=new_rel)

            try:
                src_fp.unlink()
            except OSError:
                journal["phase"] = "FAILED_PARTIAL"
                _save_journal(journal_path, journal)
                return _fail("SOURCE_REMOVE_FAILED", old_rel=old_rel)

            act["status"] = "MOVED_VERIFIED"
            journal["updated_at"] = _utc_now_iso()
            j_ok, j_err = _save_journal(journal_path, journal)
            if not j_ok:
                return _fail(j_err or "JOURNAL_WRITE_FAILED")
            if _after_action_hook is not None:
                _after_action_hook("move", old_rel)

        # Step 4: Directed entry link rewrites (executed last).
        for ract in rewrite_actions:
            target_rel = str(ract["target_rel"])
            before_sha = str(ract["before_sha256"])
            after_sha = str(ract["after_sha256"])
            dst_fp = root.joinpath(*target_rel.split("/"))
            new_bytes = rewrite_payloads.get(target_rel)
            if new_bytes is None or sha256_bytes(new_bytes) != after_sha:
                journal["phase"] = "FAILED_PARTIAL"
                _save_journal(journal_path, journal)
                return _fail("REWRITE_PAYLOAD_MISMATCH", target_rel=target_rel)

            ract["status"] = "INTENT_REWRITE"
            journal["updated_at"] = _utc_now_iso()
            j_ok, j_err = _save_journal(journal_path, journal)
            if not j_ok:
                return _fail(j_err or "JOURNAL_WRITE_FAILED")

            cur_raw, cur_err = _read_regular_single_bytes(dst_fp)
            if cur_err is not None or cur_raw is None or sha256_bytes(cur_raw) != before_sha:
                journal["phase"] = "FAILED_PARTIAL"
                _save_journal(journal_path, journal)
                return _fail("TARGET_CHANGED_BEFORE_REWRITE", target_rel=target_rel)

            tmp_rw, rw_err = _write_temp_synced(dst_fp.parent, "rw", new_bytes, "rewrite")
            if rw_err is not None or tmp_rw is None:
                journal["phase"] = "FAILED_PARTIAL"
                _save_journal(journal_path, journal)
                return _fail(rw_err or "REWRITE_STAGE_FAILED", target_rel=target_rel)
            try:
                os.replace(tmp_rw, dst_fp)
            except OSError:
                _remove_quiet(tmp_rw)
                journal["phase"] = "FAILED_PARTIAL"
                _save_journal(journal_path, journal)
                return _fail("REWRITE_REPLACE_FAILED", target_rel=target_rel)

            rb_raw, rb_err = _read_regular_single_bytes(dst_fp)
            if rb_err is not None or rb_raw is None or sha256_bytes(rb_raw) != after_sha:
                journal["phase"] = "FAILED_PARTIAL"
                _save_journal(journal_path, journal)
                return _fail("REWRITE_READBACK_MISMATCH", target_rel=target_rel)

            ract["status"] = "REWRITTEN_VERIFIED"
            journal["updated_at"] = _utc_now_iso()
            j_ok, j_err = _save_journal(journal_path, journal)
            if not j_ok:
                return _fail(j_err or "JOURNAL_WRITE_FAILED")
            if _after_action_hook is not None:
                _after_action_hook("rewrite", target_rel)

        residual_roots = list(plan.get("legacy_roots", []))  # type: ignore[arg-type]
        phase = "APPLIED_RESIDUAL_OLD_ROOTS" if residual_roots else "APPLIED_COMPLETE"
        journal["phase"] = phase
        journal["updated_at"] = _utc_now_iso()
        j_ok, j_err = _save_journal(journal_path, journal)
        if not j_ok:
            return _fail(j_err or "JOURNAL_WRITE_FAILED")

        return {
            "schema": PLAN_SCHEMA_VERSION,
            "status": PASS,
            "reason": "APPLIED_RESIDUAL_OLD_ROOTS" if residual_roots else "APPLIED_COMPLETE",
            "mode": "apply",
            "batch_id": batch_id,
            "phase": phase,
            "migration_complete": not residual_roots,
            "residual_legacy_roots": residual_roots,
            "counts": {
                "moves": len(move_actions),
                "rewrites": len(rewrite_actions),
                "backups": len(backups_map),
            },
            "lock_precheck": lock_payload,
        }, exit_code_for(PASS)

    # ── VERIFY ────────────────────────────────────────────────────────────────
    if mode == "verify":
        if not journal_path.exists():
            return _fail("JOURNAL_MISSING")
        journal, j_err = _load_verified_journal(journal_path, expected_plan_sha256, root)
        if j_err is not None or journal is None:
            return _fail(j_err or "JOURNAL_INVALID")
        if journal.get("helper_version") != __version__:
            return _fail("HELPER_VERSION_MISMATCH")

        phase = str(journal.get("phase", ""))
        move_actions = journal.get("moves", [])
        rewrite_actions = journal.get("rewrites", [])
        if phase not in ("APPLIED_RESIDUAL_OLD_ROOTS", "APPLIED_COMPLETE"):
            return _fail("INTERRUPTED_OR_UNKNOWN_STATE", phase=phase, migration_complete=False)
        for act in move_actions:  # type: ignore[union-attr]
            if act.get("status") != "MOVED_VERIFIED":
                return _fail("INTERRUPTED_OR_UNKNOWN_STATE", phase=phase, migration_complete=False)
        for ract in rewrite_actions:  # type: ignore[union-attr]
            if ract.get("status") != "REWRITTEN_VERIFIED":
                return _fail("INTERRUPTED_OR_UNKNOWN_STATE", phase=phase, migration_complete=False)

        rewritten_after_map = {str(r["target_rel"]): str(r["after_sha256"]) for r in rewrite_actions}  # type: ignore[union-attr]
        for act in move_actions:  # type: ignore[union-attr]
            old_rel = str(act["old_rel"])
            new_rel = str(act["new_rel"])
            exp_sha = rewritten_after_map.get(new_rel, str(act["before_sha256"]))
            if root.joinpath(*old_rel.split("/")).exists():
                return _fail("OLD_FILE_STILL_EXISTS", old_rel=old_rel, migration_complete=False)
            raw, r_err = _read_regular_single_bytes(root.joinpath(*new_rel.split("/")))
            if r_err is not None or raw is None or sha256_bytes(raw) != exp_sha:
                return _fail("CONTENT_HASH_MISMATCH", new_rel=new_rel, migration_complete=False)

        backups_map = journal.get("backups", {})
        for ract in rewrite_actions:  # type: ignore[union-attr]
            old_rel = str(ract["old_rel"])
            target_rel = str(ract["target_rel"])
            raw, r_err = _read_regular_single_bytes(root.joinpath(*target_rel.split("/")))
            if r_err is not None or raw is None or sha256_bytes(raw) != str(ract["after_sha256"]):
                return _fail("CONTENT_HASH_MISMATCH", target_rel=target_rel, migration_complete=False)
            bak_rel = backups_map.get(old_rel) if isinstance(backups_map, dict) else None
            if not isinstance(bak_rel, str):
                return _fail("BACKUP_MISSING", old_rel=old_rel, migration_complete=False)
            braw, b_err = _read_regular_single_bytes(batch_backup_dir.joinpath(*bak_rel.split("/")))
            if b_err is not None or braw is None or sha256_bytes(braw) != str(ract["before_sha256"]):
                return _fail("BACKUP_HASH_MISMATCH", old_rel=old_rel, migration_complete=False)

        # Residual empty legacy roots: transition state (never report migration_complete=True).
        present_legacy: list[str] = []
        for leg_root in plan.get("legacy_roots", []):  # type: ignore[union-attr]
            lp = root.joinpath(*str(leg_root).split("/"))
            if lp.exists() or is_reparse_or_link(lp):
                sub_dirs, c_err = _collect_empty_tree_bottom_up(root, str(leg_root))
                if c_err is not None:
                    return _fail("LEGACY_ROOT_NOT_EMPTY", legacy_root=str(leg_root), migration_complete=False)
                _ = sub_dirs
                present_legacy.append(str(leg_root))

        if present_legacy or phase == "APPLIED_RESIDUAL_OLD_ROOTS":
            return {
                "schema": PLAN_SCHEMA_VERSION,
                "status": WARN,
                "reason": "RESIDUAL_OLD_ROOTS_PENDING_CLEANUP",
                "mode": "verify",
                "batch_id": batch_id,
                "phase": phase,
                "migration_complete": False,
                "residual_legacy_roots": present_legacy,
            }, exit_code_for(WARN)

        det = detect_layout(str(root), requested=LAYOUT_V2)
        if det["status"] != PASS or det.get("entry_ready") is not True:
            return _fail("POST_MIGRATION_LAYOUT_FAILED", detail=det.get("reason"), migration_complete=False)

        lint_report, _lint_code = run_lint(str(root), requested_layout=LAYOUT_V2, today_str=today_str)
        lint_status = str(lint_report.get("status", UNKNOWN))
        lint_summary = {
            "status": lint_status,
            "run_id": lint_report.get("run_id"),
            "report_sha256": lint_report.get("report_sha256"),
            "warn_count": lint_report.get("warn_count"),
            "fail_count": lint_report.get("fail_count"),
            "unknown_count": lint_report.get("unknown_count"),
        }
        if lint_status == PASS:
            return {
                "schema": PLAN_SCHEMA_VERSION,
                "status": PASS,
                "reason": "VERIFIED_COMPLETE",
                "mode": "verify",
                "batch_id": batch_id,
                "phase": phase,
                "migration_complete": True,
                "lint": lint_summary,
            }, exit_code_for(PASS)
        if lint_status == WARN:
            return {
                "schema": PLAN_SCHEMA_VERSION,
                "status": WARN,
                "reason": "POST_MIGRATION_LINT_WARN",
                "mode": "verify",
                "batch_id": batch_id,
                "phase": phase,
                "migration_complete": False,
                "lint": lint_summary,
            }, exit_code_for(WARN)
        return _fail(
            "POST_MIGRATION_LINT_FAILED",
            mode="verify",
            batch_id=batch_id,
            phase=phase,
            migration_complete=False,
            lint=lint_summary,
        )

    # ── ROLLBACK ──────────────────────────────────────────────────────────────
    if not journal_path.exists():
        return _fail("JOURNAL_MISSING")
    journal, j_err = _load_verified_journal(journal_path, expected_plan_sha256, root)
    if j_err is not None or journal is None:
        return _fail(j_err or "JOURNAL_INVALID")

    frozen_conflicts: list[dict[str, object]] = []
    frozen_old_rels: set[str] = set()
    backups_map = journal.get("backups", {}) if isinstance(journal.get("backups"), dict) else {}

    # Recreate retired empty legacy directories if batch 2 had removed them.
    for rel_d in reversed(list(journal.get("retired_legacy_dirs", []))):  # type: ignore[arg-type]
        dp = root.joinpath(*str(rel_d).split("/"))
        if is_reparse_or_link(dp):
            frozen_conflicts.append({"kind": "dir", "path": str(rel_d), "reason": "UNSAFE_LINK_DETECTED"})
            continue
        if dp.exists():
            dst, derr = _stat_no_follow(dp)
            if derr is not None or dst is None or not stat.S_ISDIR(dst.st_mode):
                frozen_conflicts.append({"kind": "dir", "path": str(rel_d), "reason": "OCCUPIED_NON_DIR"})
            continue
        try:
            dp.mkdir(parents=True, exist_ok=True)
        except OSError:
            frozen_conflicts.append({"kind": "dir", "path": str(rel_d), "reason": "DIR_RECREATE_FAILED"})

    # Step 1: Reverse rewrite actions.
    reverted_rewrites = 0
    for ract in reversed(list(journal.get("rewrites", []))):  # type: ignore[arg-type]
        st_name = str(ract.get("status", "PENDING"))
        if st_name not in ("INTENT_REWRITE", "REWRITTEN_VERIFIED"):
            continue
        old_rel = str(ract["old_rel"])
        target_rel = str(ract["target_rel"])
        before_sha = str(ract["before_sha256"])
        after_sha = str(ract["after_sha256"])
        bak_rel = backups_map.get(old_rel)
        bak_fp = batch_backup_dir.joinpath(*str(bak_rel).split("/")) if isinstance(bak_rel, str) else None
        dst_fp = root.joinpath(*target_rel.split("/"))

        cur_raw, cur_err = _read_regular_single_bytes(dst_fp)
        if cur_err is not None or cur_raw is None:
            frozen_old_rels.add(old_rel)
            frozen_conflicts.append({"kind": "rewrite", "target_rel": target_rel, "backup_rel": bak_rel, "reason": cur_err or "UNREADABLE_TARGET"})
            continue
        cur_sha = sha256_bytes(cur_raw)
        if cur_sha == before_sha:
            ract["status"] = "ROLLED_BACK"
            reverted_rewrites += 1
            continue
        if cur_sha != after_sha:
            frozen_old_rels.add(old_rel)
            frozen_conflicts.append({"kind": "rewrite", "target_rel": target_rel, "backup_rel": bak_rel, "reason": "THIRD_PARTY_MODIFIED"})
            continue
        if bak_fp is None:
            frozen_old_rels.add(old_rel)
            frozen_conflicts.append({"kind": "rewrite", "target_rel": target_rel, "backup_rel": None, "reason": "BACKUP_MISSING"})
            continue
        bak_raw, b_err = _read_regular_single_bytes(bak_fp)
        if b_err is not None or bak_raw is None or sha256_bytes(bak_raw) != before_sha:
            frozen_old_rels.add(old_rel)
            frozen_conflicts.append({"kind": "rewrite", "target_rel": target_rel, "backup_rel": bak_rel, "reason": "BACKUP_HASH_MISMATCH"})
            continue
        tmp_rb, stg_err = _write_temp_synced(dst_fp.parent, "rb", bak_raw, "rollback_rewrite")
        if stg_err is not None or tmp_rb is None:
            frozen_old_rels.add(old_rel)
            frozen_conflicts.append({"kind": "rewrite", "target_rel": target_rel, "backup_rel": bak_rel, "reason": stg_err or "ROLLBACK_STAGE_FAILED"})
            continue
        try:
            os.replace(tmp_rb, dst_fp)
        except OSError:
            _remove_quiet(tmp_rb)
            frozen_old_rels.add(old_rel)
            frozen_conflicts.append({"kind": "rewrite", "target_rel": target_rel, "backup_rel": bak_rel, "reason": "ROLLBACK_REPLACE_FAILED"})
            continue
        chk_raw, chk_err = _read_regular_single_bytes(dst_fp)
        if chk_err is not None or chk_raw is None or sha256_bytes(chk_raw) != before_sha:
            frozen_old_rels.add(old_rel)
            frozen_conflicts.append({"kind": "rewrite", "target_rel": target_rel, "backup_rel": bak_rel, "reason": "ROLLBACK_READBACK_MISMATCH"})
            continue
        ract["status"] = "ROLLED_BACK"
        reverted_rewrites += 1

    # Step 2: Reverse move actions.
    reverted_moves = 0
    for act in reversed(list(journal.get("moves", []))):  # type: ignore[arg-type]
        st_name = str(act.get("status", "PENDING"))
        if st_name not in ("INTENT_MOVE", "MOVED_VERIFIED"):
            continue
        old_rel = str(act["old_rel"])
        new_rel = str(act["new_rel"])
        before_sha = str(act["before_sha256"])
        bak_rel = backups_map.get(old_rel)
        if old_rel in frozen_old_rels:
            frozen_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "FROZEN_BY_REWRITE_CONFLICT"})
            continue

        old_fp = root.joinpath(*old_rel.split("/"))
        new_fp = root.joinpath(*new_rel.split("/"))
        old_exists = old_fp.exists() or is_reparse_or_link(old_fp)
        new_exists = new_fp.exists() or is_reparse_or_link(new_fp)

        if not old_exists and not new_exists:
            frozen_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "BOTH_PATHS_MISSING"})
            continue

        if old_exists and new_exists:
            o_raw, o_err = _read_regular_single_bytes(old_fp)
            n_raw, n_err = _read_regular_single_bytes(new_fp)
            if (
                o_err is None
                and o_raw is not None
                and sha256_bytes(o_raw) == before_sha
                and n_err is None
                and n_raw is not None
                and sha256_bytes(n_raw) == before_sha
            ):
                try:
                    new_fp.unlink()
                    act["status"] = "ROLLED_BACK"
                    reverted_moves += 1
                except OSError:
                    frozen_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "REMOVE_NEW_FAILED"})
            else:
                frozen_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "BOTH_PATHS_CONFLICT_PRESERVED"})
            continue

        if old_exists and not new_exists:
            o_raw, o_err = _read_regular_single_bytes(old_fp)
            if o_err is None and o_raw is not None and sha256_bytes(o_raw) == before_sha:
                act["status"] = "ROLLED_BACK"
                reverted_moves += 1
            else:
                frozen_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "OLD_PATH_THIRD_PARTY_MODIFIED"})
            continue

        # Only new_fp exists: verify it still matches before_sha before restoring old_fp.
        n_raw, n_err = _read_regular_single_bytes(new_fp)
        if n_err is not None or n_raw is None or sha256_bytes(n_raw) != before_sha:
            frozen_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "NEW_PATH_THIRD_PARTY_MODIFIED"})
            continue
        old_fp.parent.mkdir(parents=True, exist_ok=True)
        w_ok, w_err = write_new_exclusive(old_fp, n_raw, temp_prefix="rbm")
        if not w_ok:
            frozen_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": w_err or "RESTORE_OLD_FAILED"})
            continue
        try:
            new_fp.unlink()
        except OSError:
            frozen_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "REMOVE_NEW_FAILED"})
            continue
        act["status"] = "ROLLED_BACK"
        reverted_moves += 1

    # Step 3: Remove created V2 directories ONLY if strictly empty (reverse order).
    removed_dirs: list[str] = []
    for rel_d in reversed(list(journal.get("created_dirs", []))):  # type: ignore[arg-type]
        dp = root.joinpath(*str(rel_d).split("/"))
        is_emp, e_err = _is_dir_strictly_empty(dp)
        if e_err is None and is_emp:
            try:
                dp.rmdir()
                removed_dirs.append(str(rel_d))
            except OSError:
                pass

    journal["phase"] = "ROLLBACK_CONFLICTS_FROZEN" if frozen_conflicts else "ROLLED_BACK"
    journal["updated_at"] = _utc_now_iso()
    _save_journal(journal_path, journal)

    if frozen_conflicts:
        return _fail(
            "ROLLBACK_CONFLICTS_FROZEN",
            mode="rollback",
            batch_id=batch_id,
            phase="ROLLBACK_CONFLICTS_FROZEN",
            reverted_moves=reverted_moves,
            reverted_rewrites=reverted_rewrites,
            removed_dirs_count=len(removed_dirs),
            frozen_conflicts=frozen_conflicts,
        )

    return {
        "schema": PLAN_SCHEMA_VERSION,
        "status": PASS,
        "reason": "ROLLED_BACK",
        "mode": "rollback",
        "batch_id": batch_id,
        "phase": "ROLLED_BACK",
        "reverted_moves": reverted_moves,
        "reverted_rewrites": reverted_rewrites,
        "removed_dirs_count": len(removed_dirs),
    }, exit_code_for(PASS)
