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
    validate_vault_relative_path,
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


def _safe_rel_path(base: Path, rel: str) -> tuple[Path | None, str | None]:
    """Validate a relative path lexically and component-by-component without following links."""
    rel_path, rel_err = validate_vault_relative_path(rel)
    if rel_err is not None or rel_path is None:
        return None, rel_err or "PATH_ESCAPE"
    cursor = base
    for idx, seg in enumerate(rel_path.parts):
        cursor = cursor / seg
        is_last = idx == len(rel_path.parts) - 1
        if is_reparse_or_link(cursor):
            return None, "UNSAFE_LINK_DETECTED"
        try:
            st = os.lstat(cursor)
        except FileNotFoundError:
            full = base.joinpath(*rel_path.parts)
            if not is_within_root(base, full):
                return None, "PATH_ESCAPE"
            return full, None
        except OSError:
            return None, "UNREADABLE_FILE"
        if stat.S_ISLNK(st.st_mode):
            return None, "UNSAFE_LINK_DETECTED"
        if not is_last and not stat.S_ISDIR(st.st_mode):
            return None, "NOT_A_DIRECTORY"
    if not is_within_root(base, cursor):
        return None, "PATH_ESCAPE"
    return cursor, None


def _safe_existing_backup_dir(backup_dir: Path, batch_id: str) -> tuple[Path | None, str | None]:
    """Validate `backup_dir / batch_id` safely without following links."""
    rel_path, rel_err = validate_vault_relative_path(batch_id)
    if rel_err is not None or rel_path is None or len(rel_path.parts) != 1:
        return None, "INVALID_BATCH_ID"
    bpath, b_err = _safe_rel_path(backup_dir, batch_id)
    if b_err is not None or bpath is None:
        return None, b_err or "UNSAFE_BACKUP_DIR"
    st, st_err = _stat_no_follow(bpath)
    if st_err == "FILE_MISSING":
        return None, "BACKUP_MISSING"
    if st_err is not None or st is None:
        return None, st_err or "UNSAFE_BACKUP_DIR"
    if not stat.S_ISDIR(st.st_mode):
        return None, "UNSAFE_BACKUP_DIR"
    return bpath, None


def _is_hidden_rel_path(rel_posix: str) -> bool:
    return any(seg.startswith(".") for seg in rel_posix.split("/") if seg)


def apply_known_template_field_conversions(old_rel: str, text: str, source_layout: str) -> str:
    """Apply shared known template field path conversions (used by both init and migrate)."""
    if source_layout == LAYOUT_LEGACY and old_rel.casefold() == "templates/personal-change.md":
        return text.replace("vault/personal/USER.md", "vault/01-Profile-个人档案/USER.md")
    return text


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
    *,
    dir_mapper: Callable[[str], str] | None = None,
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
                            had_trailing_slash = path_part.endswith("/")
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
                                    mapped = move_map_folded.get(old_target_rel.casefold())
                                    if mapped is not None:
                                        new_target_rel = mapped
                                    elif dir_mapper is not None:
                                        new_target_rel = dir_mapper(old_target_rel)
                                    else:
                                        new_target_rel = old_target_rel
                                    if new_target_rel != old_target_rel or new_dir != old_dir:
                                        new_rel_path = posixpath.relpath(new_target_rel, new_dir or ".")
                                        if had_trailing_slash and not new_rel_path.endswith("/"):
                                            new_rel_path += "/"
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


def _extract_vault_local_link_targets(text: str, file_rel: str) -> list[str]:
    """Extract normalized vault-relative targets of inline Markdown links (skipping fences & code)."""
    base_dir = posixpath.dirname(file_rel)
    targets: list[str] = []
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
        n = len(raw_line)
        i = 0
        while i < n:
            ch = raw_line[i]
            if ch == "`":
                j = i
                while j < n and raw_line[j] == "`":
                    j += 1
                tick_len = j - i
                k = j
                close_end = -1
                while k < n:
                    if raw_line[k] != "`":
                        k += 1
                        continue
                    m = k
                    while m < n and raw_line[m] == "`":
                        m += 1
                    if m - k == tick_len:
                        close_end = m
                        break
                    k = m
                i = close_end if close_end != -1 else j
                continue
            if ch == "[" and (i == 0 or raw_line[i - 1] != "!"):
                rb = raw_line.find("]", i + 1)
                if rb != -1 and rb + 1 < n and raw_line[rb + 1] == "(" and "`" not in raw_line[i + 1 : rb]:
                    pos = rb + 2
                    depth = 1
                    in_quote = ""
                    in_angle = False
                    rp = -1
                    while pos < n:
                        c = raw_line[pos]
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
                            if c == "<" and raw_line[rb + 2 : pos].strip() == "":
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
                        parsed = _split_dest_and_title(raw_line[rb + 2 : rp])
                        if parsed is not None:
                            _lead, dest, _tail, _angled, _unused = parsed
                            path_part, _suffix = _split_path_and_suffix(dest)
                            if (
                                path_part
                                and not path_part.startswith(("#", "/", "\\"))
                                and "\\" not in path_part
                                and not _EXTERNAL_SCHEME_RE.match(path_part)
                                and ":" not in path_part
                            ):
                                decoded = unquote(path_part)
                                if decoded and "\\" not in decoded and ":" not in decoded and not decoded.startswith("/"):
                                    resolved = posixpath.normpath(posixpath.join(base_dir, decoded) if base_dir else decoded)
                                    if resolved not in (".", "..") and not resolved.startswith("../"):
                                        targets.append(resolved)
                        i = rp + 1
                        continue
            i += 1
    return targets


def rewrite_markdown_links_for_move(
    text: str,
    old_rel: str,
    new_rel: str,
    move_map_folded: dict[str, str],
    *,
    dir_mapper: Callable[[str], str] | None = None,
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
        new_line, count = _rewrite_link_line(raw_line, old_rel, new_rel, move_map_folded, dir_mapper=dir_mapper)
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
    legacy_roots_blocked: list[dict[str, str]] = []
    blocked_roots_set: set[str] = set()
    retirable_dirs_set: set[str] = set()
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
                retirable_dirs_set.add(ename)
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
                        if se.name.startswith(".") or se.name in _IGNORED_TOP_DIRS:
                            ignored_hidden_dirs.append(rel_p)
                            if ename not in blocked_roots_set:
                                blocked_roots_set.add(ename)
                                legacy_roots_blocked.append({
                                    "root": ename,
                                    "reason": "HIDDEN_ENTRY_UNDER_LEGACY_ROOT",
                                    "path": rel_p,
                                })
                            continue
                        sst, s_err = _stat_no_follow(sp)
                        if s_err == "UNSAFE_LINK_DETECTED":
                            conflicts.append({"code": "UNSAFE_LINK_DETECTED", "path": rel_p})
                            continue
                        if s_err is not None or sst is None:
                            conflicts.append({"code": "UNREADABLE_ENTRY", "path": rel_p})
                            continue
                        if stat.S_ISDIR(sst.st_mode):
                            retirable_dirs_set.add(rel_p)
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
    post_files_folded: set[str] = set()
    post_dirs_folded: set[str] = {d.casefold() for d in V2_ROOTS.values()}

    for fp, old_rel in discovered_files:
        new_rel = map_legacy_rel_to_v2(old_rel, src_layout)
        move_map_folded[old_rel.casefold()] = new_rel
        mapped_entries.append((fp, old_rel, new_rel))
        post_files_folded.add(new_rel.casefold())
        cur_anc = posixpath.dirname(new_rel)
        while cur_anc and cur_anc not in (".", "/"):
            post_dirs_folded.add(cur_anc.casefold())
            cur_anc = posixpath.dirname(cur_anc)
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

    # Only mapped empty dirs are candidates to be materialized on demand when referenced by active links.
    mapped_empty_dirs: dict[str, str] = {}
    for old_d in sorted(retirable_dirs_set):
        if _is_hidden_rel_path(old_d):
            continue
        mapped_d = map_legacy_rel_to_v2(old_d, src_layout)
        mapped_cf = mapped_d.casefold()
        if mapped_cf in post_dirs_folded:
            continue
        if old_d.casefold() in legacy_keys and mapped_cf == old_d.casefold():
            continue
        mapped_empty_dirs[mapped_cf] = mapped_d

    required_link_dirs: set[str] = set()

    def _dir_mapper(rel_dir: str) -> str:
        return map_legacy_rel_to_v2(rel_dir, src_layout)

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
            after_links_text, link_count = rewrite_markdown_links_for_move(
                text,
                old_rel,
                new_rel,
                move_map_folded,
                dir_mapper=_dir_mapper,
            )
            new_text = apply_known_template_field_conversions(old_rel, after_links_text, src_layout)
            field_conv_count = 1 if new_text != after_links_text else 0

            # §3.5: verify every previously-existing local link still resolves after rewrite.
            old_targets = _extract_vault_local_link_targets(text, old_rel)
            new_targets = _extract_vault_local_link_targets(new_text, new_rel)
            if len(old_targets) == len(new_targets):
                for old_t, new_t in zip(old_targets, new_targets):
                    old_abs, old_p_err = _safe_rel_path(root, old_t)
                    if old_p_err is not None or old_abs is None or not old_abs.exists():
                        continue
                    new_t_cf = new_t.casefold()
                    if new_t_cf in post_files_folded or new_t_cf in post_dirs_folded:
                        continue
                    # §3.5: empty directory target referenced by an active link must be materialized explicitly.
                    if new_t_cf in mapped_empty_dirs:
                        target_ldir = mapped_empty_dirs[new_t_cf]
                        ldir_abs, ldir_err = _safe_rel_path(root, target_ldir)
                        if ldir_err is not None or ldir_abs is None:
                            conflicts.append({
                                "code": ldir_err or "UNSAFE_LINK_DETECTED",
                                "source": old_rel,
                                "old_target": old_t,
                                "new_target": new_t,
                            })
                            continue
                        if len(str(ldir_abs)) > max_path_len:
                            conflicts.append({
                                "code": "PATH_TOO_LONG",
                                "old_rel": old_rel,
                                "new_rel": target_ldir,
                            })
                            continue
                        if ldir_abs.exists() or is_reparse_or_link(ldir_abs):
                            lst, lst_err = _stat_no_follow(ldir_abs)
                            if lst_err is not None or lst is None or not stat.S_ISDIR(lst.st_mode):
                                conflicts.append({
                                    "code": "DESTINATION_ALREADY_EXISTS",
                                    "old_rel": old_rel,
                                    "new_rel": target_ldir,
                                })
                                continue
                        required_link_dirs.add(target_ldir)
                        continue
                    # Unmoved non-legacy path that exists on disk.
                    top_seg = new_t.split("/", 1)[0].casefold()
                    if top_seg not in legacy_keys:
                        cand_u, u_err = _safe_rel_path(root, new_t)
                        if u_err is None and cand_u is not None and cand_u.exists():
                            continue
                    conflicts.append({
                        "code": "UNRESOLVED_REWRITTEN_LINK",
                        "source": old_rel,
                        "old_target": old_t,
                        "new_target": new_t,
                    })

            if (link_count > 0 or field_conv_count > 0) and new_text != text:
                new_bytes = (b"\xef\xbb\xbf" if has_bom else b"") + new_text.encode("utf-8")
                rewrites.append({
                    "old_rel": old_rel,
                    "target_rel": new_rel,
                    "before_sha256": before_sha,
                    "after_sha256": sha256_bytes(new_bytes),
                    "rewritten_links": link_count,
                    "field_conversions": field_conv_count,
                })
                rewrite_payloads[new_rel] = new_bytes

    conflicts.sort(key=lambda item: (str(item.get("code", "")), str(item.get("old_rel", item.get("source", item.get("path", ""))))))
    moves.sort(key=lambda item: str(item["old_rel"]))
    rewrites.sort(key=lambda item: str(item["target_rel"]))
    restricted_unapproved.sort(key=lambda item: str(item["old_rel"]))
    legacy_roots_present.sort()
    legacy_roots_blocked.sort(key=lambda item: (item["root"], item["path"]))
    retirable_dirs = sorted(d for d in retirable_dirs_set if not _is_hidden_rel_path(d))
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
        "legacy_roots_blocked": legacy_roots_blocked,
        "retirable_dirs": retirable_dirs,
        "ignored_hidden_dirs": ignored_hidden_dirs,
        "moves": moves,
        "rewrites": rewrites,
        "restricted_unapproved": restricted_unapproved,
        "conflicts": conflicts,
        "apply_ready": apply_ready,
        "required_v2_roots": sorted(V2_ROOTS.values()),
        "required_link_dirs": sorted(required_link_dirs),
    }
    return core, None, rewrite_payloads


def _plan_drift_key(core: dict[str, object]) -> dict[str, object]:
    return {
        "source_layout": core.get("source_layout"),
        "target_layout": core.get("target_layout"),
        "source_root_identity": core.get("source_root_identity"),
        "legacy_roots": core.get("legacy_roots"),
        "legacy_roots_blocked": core.get("legacy_roots_blocked"),
        "retirable_dirs": core.get("retirable_dirs"),
        "required_link_dirs": core.get("required_link_dirs"),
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


def _write_preflight(
    confirm_single_writer: bool,
    confirm_sync_idle: bool,
    confirm_backup_verified: bool,
) -> tuple[dict[str, object] | None, str | None]:
    """Unified confirmation and lock-precheck guard for all mutating modes (§3.6)."""
    if not (confirm_single_writer and confirm_sync_idle and confirm_backup_verified):
        return None, "CONFIRMATIONS_REQUIRED"
    lock_payload, _lock_code = run_check_locks()
    lock_status = lock_payload.get("status")
    if lock_status == WARN:
        return lock_payload, "WATCHED_PROCESS_ACTIVE"
    if lock_status != PASS:
        return lock_payload, "LOCK_STATUS_UNKNOWN_MANUAL_REVIEW"
    return lock_payload, None


def _plan_journal_actions_match(plan: dict[str, object], journal: dict[str, object]) -> bool:
    p_moves = plan.get("moves")
    j_moves = journal.get("moves")
    p_rewrites = plan.get("rewrites")
    j_rewrites = journal.get("rewrites")
    if not (isinstance(p_moves, list) and isinstance(j_moves, list) and isinstance(p_rewrites, list) and isinstance(j_rewrites, list)):
        return False
    if len(p_moves) != len(j_moves) or len(p_rewrites) != len(j_rewrites):
        return False
    for pm, jm in zip(p_moves, j_moves):
        if not (isinstance(pm, dict) and isinstance(jm, dict)):
            return False
        if (
            pm.get("old_rel") != jm.get("old_rel")
            or pm.get("new_rel") != jm.get("new_rel")
            or pm.get("before_sha256") != jm.get("before_sha256")
        ):
            return False
    for pr, jr in zip(p_rewrites, j_rewrites):
        if not (isinstance(pr, dict) and isinstance(jr, dict)):
            return False
        if (
            pr.get("old_rel") != jr.get("old_rel")
            or pr.get("target_rel") != jr.get("target_rel")
            or pr.get("before_sha256") != jr.get("before_sha256")
            or pr.get("after_sha256") != jr.get("after_sha256")
        ):
            return False
    return True


def _verify_batch_evidence(
    root: Path,
    batch_backup_dir: Path,
    plan: dict[str, object],
    journal: dict[str, object],
) -> tuple[str | None, dict[str, object]]:
    """Verify journal vs plan consistency, ALL move+rewrite backups, and live file hashes (§3.1/§3.7)."""
    if not _plan_journal_actions_match(plan, journal):
        return "JOURNAL_PLAN_ACTION_MISMATCH", {}

    move_actions = journal.get("moves", [])
    rewrite_actions = journal.get("rewrites", [])
    for act in move_actions:  # type: ignore[union-attr]
        if act.get("status") != "MOVED_VERIFIED":
            return "INTERRUPTED_OR_UNKNOWN_STATE", {}
    for ract in rewrite_actions:  # type: ignore[union-attr]
        if ract.get("status") != "REWRITTEN_VERIFIED":
            return "INTERRUPTED_OR_UNKNOWN_STATE", {}

    backups_map = journal.get("backups")
    if not isinstance(backups_map, dict):
        return "BACKUP_MISSING", {}

    backup_targets: dict[str, str] = {}
    for m in move_actions:  # type: ignore[union-attr]
        backup_targets[str(m["old_rel"])] = str(m["before_sha256"])
    for r in rewrite_actions:  # type: ignore[union-attr]
        backup_targets[str(r["old_rel"])] = str(r["before_sha256"])

    for old_rel, exp_before_sha in sorted(backup_targets.items()):
        bak_rel = backups_map.get(old_rel)
        if not isinstance(bak_rel, str):
            return "BACKUP_MISSING", {"old_rel": old_rel}
        if bak_rel != old_rel:
            return "JOURNAL_BACKUP_PATH_MISMATCH", {"old_rel": old_rel}
        bak_fp, b_path_err = _safe_rel_path(batch_backup_dir, bak_rel)
        if b_path_err is not None or bak_fp is None:
            return b_path_err or "UNSAFE_BACKUP_DIR", {"old_rel": old_rel}
        braw, b_err = _read_regular_single_bytes(bak_fp)
        if b_err == "FILE_MISSING":
            return "BACKUP_MISSING", {"old_rel": old_rel}
        if b_err is not None or braw is None:
            return b_err or "BACKUP_HASH_MISMATCH", {"old_rel": old_rel}
        if sha256_bytes(braw) != exp_before_sha:
            return "BACKUP_HASH_MISMATCH", {"old_rel": old_rel}

    rewritten_after_map = {str(r["target_rel"]): str(r["after_sha256"]) for r in rewrite_actions}  # type: ignore[union-attr]
    for act in move_actions:  # type: ignore[union-attr]
        old_rel = str(act["old_rel"])
        new_rel = str(act["new_rel"])
        exp_sha = rewritten_after_map.get(new_rel, str(act["before_sha256"]))
        old_fp, o_err = _safe_rel_path(root, old_rel)
        if o_err is not None or old_fp is None:
            return o_err or "PATH_ESCAPE", {"old_rel": old_rel}
        if old_fp.exists() or is_reparse_or_link(old_fp):
            return "OLD_FILE_STILL_EXISTS", {"old_rel": old_rel}
        new_fp, n_err = _safe_rel_path(root, new_rel)
        if n_err is not None or new_fp is None:
            return n_err or "PATH_ESCAPE", {"new_rel": new_rel}
        raw, r_err = _read_regular_single_bytes(new_fp)
        if r_err is not None or raw is None or sha256_bytes(raw) != exp_sha:
            return (r_err if r_err == "UNSAFE_LINK_DETECTED" else "CONTENT_HASH_MISMATCH"), {"new_rel": new_rel}

    for ract in rewrite_actions:  # type: ignore[union-attr]
        target_rel = str(ract["target_rel"])
        dst_fp, d_err = _safe_rel_path(root, target_rel)
        if d_err is not None or dst_fp is None:
            return d_err or "PATH_ESCAPE", {"target_rel": target_rel}
        raw, r_err = _read_regular_single_bytes(dst_fp)
        if r_err is not None or raw is None or sha256_bytes(raw) != str(ract["after_sha256"]):
            return (r_err if r_err == "UNSAFE_LINK_DETECTED" else "CONTENT_HASH_MISMATCH"), {"target_rel": target_rel}

    # §3.5: verify every empty directory required by rewritten active links actually exists on disk.
    for req_ldir in plan.get("required_link_dirs", []):  # type: ignore[union-attr]
        if not isinstance(req_ldir, str):
            return "REQUIRED_LINK_DIR_MISSING", {}
        ld_fp, ld_err = _safe_rel_path(root, req_ldir)
        if ld_err is not None or ld_fp is None:
            return ld_err or "UNSAFE_LINK_DETECTED", {"dir": req_ldir}
        ld_st, lds_err = _stat_no_follow(ld_fp)
        if lds_err == "FILE_MISSING":
            return "REQUIRED_LINK_DIR_MISSING", {"dir": req_ldir}
        if lds_err is not None or ld_st is None or not stat.S_ISDIR(ld_st.st_mode):
            return lds_err or "REQUIRED_LINK_DIR_MISSING", {"dir": req_ldir}

    return None, {}


def _check_retire_tree_against_plan(
    root: Path,
    rel_root: str,
    retirable_set: set[str],
) -> tuple[list[str], list[str], str | None]:
    """Enumerate an empty legacy root strictly against plan['retirable_dirs'] (§3.3/§3.7)."""
    base, b_err = _safe_rel_path(root, rel_root)
    if b_err is not None or base is None:
        return [], [rel_root], b_err or "LEGACY_ROOT_NOT_EMPTY"
    st, err = _stat_no_follow(base)
    if err == "FILE_MISSING":
        return [], [], None
    if err is not None or st is None:
        return [], [rel_root], err or "LEGACY_ROOT_NOT_EMPTY"
    if not stat.S_ISDIR(st.st_mode):
        return [], [rel_root], "LEGACY_ROOT_NOT_EMPTY"

    unexpected: list[str] = []
    collected: list[str] = []
    stack: list[tuple[Path, bool]] = [(base, False)]
    while stack:
        cur, visited = stack.pop()
        cur_rel = cur.relative_to(root).as_posix()
        if visited:
            collected.append(cur_rel)
            continue
        cst, cerr = _stat_no_follow(cur)
        if cerr == "UNSAFE_LINK_DETECTED":
            return [], [cur_rel], "UNSAFE_LINK_DETECTED"
        if cerr is not None or cst is None or not stat.S_ISDIR(cst.st_mode):
            return [], [cur_rel], cerr or "LEGACY_ROOT_NOT_EMPTY"
        if _is_hidden_rel_path(cur_rel) or cur_rel not in retirable_set:
            unexpected.append(cur_rel)
            continue
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            return [], [cur_rel], "UNREADABLE_DIR"
        stack.append((cur, True))
        for entry in entries:
            ep = Path(entry.path)
            rel_p = ep.relative_to(root).as_posix()
            est, eerr = _stat_no_follow(ep)
            if eerr == "UNSAFE_LINK_DETECTED":
                return [], [rel_p], "UNSAFE_LINK_DETECTED"
            if eerr is not None or est is None:
                unexpected.append(rel_p)
                continue
            if entry.name.startswith("."):
                unexpected.append(rel_p)
                continue
            if not stat.S_ISDIR(est.st_mode):
                unexpected.append(rel_p)
                continue
            if rel_p not in retirable_set:
                unexpected.append(rel_p)
                continue
            stack.append((ep, False))

    if unexpected:
        return [], sorted(unexpected), "LEGACY_ROOT_NOT_EMPTY"
    return collected, [], None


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


def _probe_persisted_journal_phase(journal_path: Path, expected_plan_sha: str, root: Path) -> str:
    """Re-read and verify the on-disk journal phase after a save error; return UNKNOWN if unverifiable."""
    loaded, err = _load_verified_journal(journal_path, expected_plan_sha, root)
    if err is not None or loaded is None:
        return UNKNOWN
    phase = loaded.get("phase")
    if isinstance(phase, str) and phase:
        return phase
    return UNKNOWN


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
                "legacy_roots_blocked": len(plan["legacy_roots_blocked"]),  # type: ignore[arg-type]
                "retirable_dirs": len(plan["retirable_dirs"]),  # type: ignore[arg-type]
                "ignored_hidden_dirs": len(plan["ignored_hidden_dirs"]),  # type: ignore[arg-type]
            },
            "conflicts": plan["conflicts"],
            "restricted_unapproved": plan["restricted_unapproved"],
            "legacy_roots": plan["legacy_roots"],
            "legacy_roots_blocked": plan["legacy_roots_blocked"],
            "retirable_dirs": plan["retirable_dirs"],
            "required_link_dirs": plan["required_link_dirs"],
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
        lock_payload, pf_err = _write_preflight(
            confirm_single_writer,
            confirm_sync_idle,
            confirm_backup_verified,
        )
        if pf_err is not None or lock_payload is None:
            extra_pf: dict[str, object] = {}
            if lock_payload is not None:
                extra_pf["lock_precheck"] = lock_payload
            return _fail(pf_err or "CONFIRMATIONS_REQUIRED", **extra_pf)

        # Batch 2: retire verified empty legacy roots under separate explicit flag.
        if retire_empty_legacy_roots:
            if not journal_path.exists():
                return _fail("JOURNAL_MISSING")
            journal, j_err = _load_verified_journal(journal_path, expected_plan_sha256, root)
            if j_err is not None or journal is None:
                return _fail(j_err or "JOURNAL_INVALID")
            cur_phase = journal.get("phase")
            if cur_phase == "RETIRE_IN_PROGRESS":
                return _fail("RETIRE_INTERRUPTED_MANUAL_REVIEW", phase=cur_phase)
            if cur_phase != "APPLIED_RESIDUAL_OLD_ROOTS":
                return _fail("INVALID_JOURNAL_PHASE_FOR_RETIRE", phase=cur_phase)

            batch_bdir, bb_err = _safe_existing_backup_dir(backup_dir, batch_id)
            if bb_err is not None or batch_bdir is None:
                return _fail(bb_err or "UNSAFE_BACKUP_DIR", migration_complete=False)

            # §3.1: re-verify ALL move+rewrite backups and live file hashes before retiring anything.
            ev_err, ev_extra = _verify_batch_evidence(root, batch_bdir, plan, journal)
            if ev_err is not None:
                return _fail(ev_err, migration_complete=False, **ev_extra)

            # §3.3: block retirement if any legacy root had hidden entries at dry-run time
            # or now contains files, links, hidden entries, or unapproved directories.
            blocked_roots = plan.get("legacy_roots_blocked")
            if isinstance(blocked_roots, list) and blocked_roots:
                return _fail(
                    "LEGACY_ROOT_NOT_EMPTY",
                    legacy_roots_blocked=blocked_roots,
                    migration_complete=False,
                )
            retirable_list = plan.get("retirable_dirs")
            if not isinstance(retirable_list, list):
                return _fail("PLAN_RETIRABLE_DIRS_MISSING", migration_complete=False)
            retirable_set = {str(d) for d in retirable_list if isinstance(d, str) and not _is_hidden_rel_path(d)}

            dirs_to_remove: list[str] = []
            for leg_root in plan.get("legacy_roots", []):  # type: ignore[union-attr]
                sub_dirs, unexpected, c_err = _check_retire_tree_against_plan(root, str(leg_root), retirable_set)
                if c_err is not None:
                    extra_r: dict[str, object] = {"legacy_root": str(leg_root), "migration_complete": False}
                    if unexpected:
                        extra_r["unexpected"] = unexpected
                    return _fail(c_err, **extra_r)
                dirs_to_remove.extend(sub_dirs)

            retired_record_path, rr_err = _safe_rel_path(batch_bdir, "retired-legacy-dirs.json")
            if rr_err is not None or retired_record_path is None:
                return _fail(rr_err or "UNSAFE_BACKUP_DIR", migration_complete=False)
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
                return _fail(rec_err or "RETIRE_RECORD_WRITE_FAILED", migration_complete=False)

            # §3.4: persist RETIRE_IN_PROGRESS intent before deleting any directory.
            journal["phase"] = "RETIRE_IN_PROGRESS"
            journal["retire_intended"] = list(dirs_to_remove)
            journal["retired_legacy_dirs"] = []
            journal["lock_precheck"] = lock_payload
            journal["updated_at"] = _utc_now_iso()
            j_ok, jw_err = _save_journal(journal_path, journal)
            if not j_ok:
                return _fail(jw_err or "RETIRE_JOURNAL_WRITE_FAILED", migration_complete=False)

            retired_done: list[str] = []
            for rel_d in dirs_to_remove:
                dp, dp_err = _safe_rel_path(root, rel_d)
                if dp_err is not None or dp is None:
                    return _fail(dp_err or "LEGACY_ROOT_RMDIR_FAILED", retired_count=len(retired_done), migration_complete=False)
                try:
                    dp.rmdir()
                    retired_done.append(rel_d)
                except OSError:
                    journal["retired_legacy_dirs"] = retired_done
                    journal["updated_at"] = _utc_now_iso()
                    rm_j_ok, rm_j_err = _save_journal(journal_path, journal)
                    actual_phase = (
                        str(journal.get("phase", ""))
                        if rm_j_ok
                        else _probe_persisted_journal_phase(journal_path, expected_plan_sha256, root)
                    )
                    extra_rm: dict[str, object] = {
                        "retired_count": len(retired_done),
                        "migration_complete": False,
                        "phase": actual_phase,
                        "persisted_phase": actual_phase,
                        "journal_saved": rm_j_ok,
                    }
                    if not rm_j_ok:
                        extra_rm["journal_error"] = rm_j_err
                    return _fail("LEGACY_ROOT_RMDIR_FAILED", **extra_rm)
                journal["retired_legacy_dirs"] = list(retired_done)
                journal["updated_at"] = _utc_now_iso()
                step_ok, step_err = _save_journal(journal_path, journal)
                if not step_ok:
                    return _fail("RETIRE_JOURNAL_UNVERIFIED", detail=step_err, retired_count=len(retired_done), migration_complete=False)

            journal["phase"] = "APPLIED_COMPLETE"
            journal["updated_at"] = _utc_now_iso()
            j_ok, jw_err = _save_journal(journal_path, journal)
            if not j_ok:
                return _fail("RETIRE_JOURNAL_UNVERIFIED", detail=jw_err, retired_count=len(retired_done), migration_complete=False)
            return {
                "schema": PLAN_SCHEMA_VERSION,
                "status": PASS,
                "reason": "LEGACY_ROOTS_RETIRED",
                "mode": "apply",
                "batch_id": batch_id,
                "phase": "APPLIED_COMPLETE",
                "retired_count": len(retired_done),
                "migration_complete": False,
                "lock_precheck": lock_payload,
            }, exit_code_for(PASS)

        # Batch 1: controlled backup, move, and entry rewrite.
        if plan.get("apply_ready") is not True:
            return _fail("PLAN_NOT_READY")
        if journal_path.exists() or is_reparse_or_link(journal_path):
            return _fail("JOURNAL_ALREADY_EXISTS_INSPECT_OR_ROLLBACK")
        batch_backup_check, bbc_err = _safe_rel_path(backup_dir, batch_id)
        if bbc_err is not None or batch_backup_check is None:
            return _fail(bbc_err or "UNSAFE_BACKUP_DIR")
        batch_backup_dir = batch_backup_check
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
            "retire_intended": [],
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
            src_fp, sp_err = _safe_rel_path(root, old_rel)
            if sp_err is not None or src_fp is None:
                journal["phase"] = "FAILED_BEFORE_MUTATION"
                _save_journal(journal_path, journal)
                return _fail(sp_err or "PATH_ESCAPE", old_rel=old_rel)
            raw, r_err = _read_regular_single_bytes(src_fp)
            if r_err is not None or raw is None or sha256_bytes(raw) != backup_targets[old_rel]:
                journal["phase"] = "FAILED_BEFORE_MUTATION"
                _save_journal(journal_path, journal)
                return _fail("SOURCE_CHANGED_BEFORE_BACKUP", old_rel=old_rel)
            bak_rel = old_rel
            bak_fp, bp_err = _safe_rel_path(batch_backup_dir, bak_rel)
            if bp_err is not None or bak_fp is None:
                journal["phase"] = "FAILED_BEFORE_MUTATION"
                _save_journal(journal_path, journal)
                return _fail(bp_err or "UNSAFE_BACKUP_DIR", old_rel=old_rel)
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

        # Step 2: Ensure V2 required top-level roots and link-referenced empty dirs exist and track them.
        created_dirs: list[str] = []
        for req_dir in plan.get("required_v2_roots", []):  # type: ignore[union-attr]
            d_err = _ensure_dir_tracked(root, str(req_dir), created_dirs)
            if d_err is not None:
                journal["created_dirs"] = created_dirs
                journal["phase"] = "FAILED_PARTIAL"
                _save_journal(journal_path, journal)
                return _fail(d_err)
        for req_ldir in plan.get("required_link_dirs", []):  # type: ignore[union-attr]
            d_err = _ensure_dir_tracked(root, str(req_ldir), created_dirs)
            if d_err is not None:
                journal["created_dirs"] = created_dirs
                journal["phase"] = "FAILED_PARTIAL"
                _save_journal(journal_path, journal)
                return _fail(d_err)
        journal["created_dirs"] = created_dirs
        j_ok, j_err = _save_journal(journal_path, journal)
        if not j_ok:
            return _fail(j_err or "JOURNAL_WRITE_FAILED")

        # Step 3: Controlled moves (copy exclusively -> readback SHA -> remove old).
        for act in move_actions:
            old_rel = str(act["old_rel"])
            new_rel = str(act["new_rel"])
            exp_sha = str(act["before_sha256"])
            src_fp, sp_err = _safe_rel_path(root, old_rel)
            dst_fp, dp_err = _safe_rel_path(root, new_rel)
            if sp_err is not None or src_fp is None or dp_err is not None or dst_fp is None:
                journal["phase"] = "FAILED_PARTIAL"
                _save_journal(journal_path, journal)
                return _fail(sp_err or dp_err or "PATH_ESCAPE", old_rel=old_rel)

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
            dst_fp, dp_err = _safe_rel_path(root, target_rel)
            if dp_err is not None or dst_fp is None:
                journal["phase"] = "FAILED_PARTIAL"
                _save_journal(journal_path, journal)
                return _fail(dp_err or "PATH_ESCAPE", target_rel=target_rel)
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
            return _fail(j_err or "JOURNAL_WRITE_FAILED", migration_complete=False)

        return {
            "schema": PLAN_SCHEMA_VERSION,
            "status": PASS,
            "reason": "APPLIED_RESIDUAL_OLD_ROOTS" if residual_roots else "APPLIED_COMPLETE",
            "mode": "apply",
            "batch_id": batch_id,
            "phase": phase,
            "migration_complete": False,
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
        if phase not in ("APPLIED_RESIDUAL_OLD_ROOTS", "APPLIED_COMPLETE"):
            return _fail("INTERRUPTED_OR_UNKNOWN_STATE", phase=phase, migration_complete=False)

        batch_bdir, bb_err = _safe_existing_backup_dir(backup_dir, batch_id)
        if bb_err is not None or batch_bdir is None:
            return _fail(bb_err or "UNSAFE_BACKUP_DIR", migration_complete=False)

        ev_err, ev_extra = _verify_batch_evidence(root, batch_bdir, plan, journal)
        if ev_err is not None:
            return _fail(ev_err, migration_complete=False, **ev_extra)

        # Residual empty legacy roots: transition state (never report migration_complete=True).
        present_legacy: list[str] = []
        for leg_root in plan.get("legacy_roots", []):  # type: ignore[union-attr]
            lp, lp_err = _safe_rel_path(root, str(leg_root))
            if lp_err is not None or lp is None:
                return _fail(lp_err or "LEGACY_ROOT_NOT_EMPTY", legacy_root=str(leg_root), migration_complete=False)
            if lp.exists() or is_reparse_or_link(lp):
                _sub_dirs, c_err = _collect_empty_tree_bottom_up(root, str(leg_root))
                if c_err is not None:
                    return _fail("LEGACY_ROOT_NOT_EMPTY", legacy_root=str(leg_root), migration_complete=False)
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

    # ── ROLLBACK (two-phase: full conflict preflight with ZERO mutation before execute) ──
    lock_payload, pf_err = _write_preflight(
        confirm_single_writer,
        confirm_sync_idle,
        confirm_backup_verified,
    )
    if pf_err is not None or lock_payload is None:
        extra_rb_pf: dict[str, object] = {}
        if lock_payload is not None:
            extra_rb_pf["lock_precheck"] = lock_payload
        return _fail(pf_err or "CONFIRMATIONS_REQUIRED", **extra_rb_pf)

    if not journal_path.exists():
        return _fail("JOURNAL_MISSING", lock_precheck=lock_payload)
    journal, j_err = _load_verified_journal(journal_path, expected_plan_sha256, root)
    if j_err is not None or journal is None:
        return _fail(j_err or "JOURNAL_INVALID", lock_precheck=lock_payload)
    if not _plan_journal_actions_match(plan, journal):
        return _fail("JOURNAL_PLAN_ACTION_MISMATCH", lock_precheck=lock_payload)
    orig_journal_phase = str(journal.get("phase", ""))

    batch_bdir, bb_err = _safe_existing_backup_dir(backup_dir, batch_id)
    if bb_err is not None or batch_bdir is None:
        return _fail(bb_err or "UNSAFE_BACKUP_DIR", lock_precheck=lock_payload)

    backups_map = journal.get("backups", {}) if isinstance(journal.get("backups"), dict) else {}
    plan_retirable_set = {
        str(d) for d in plan.get("retirable_dirs", [])  # type: ignore[union-attr]
        if isinstance(d, str) and not _is_hidden_rel_path(d)
    }

    # Build full union of directories that may need recreation after batch 2 or crash.
    dirs_to_recreate_set: set[str] = set()
    for d in list(journal.get("retired_legacy_dirs", [])):  # type: ignore[arg-type]
        if isinstance(d, str):
            dirs_to_recreate_set.add(d)
    for d in list(journal.get("retire_intended", [])):  # type: ignore[arg-type]
        if isinstance(d, str):
            dirs_to_recreate_set.add(d)
    retired_rec_fp, rr_err = _safe_rel_path(batch_bdir, "retired-legacy-dirs.json")
    if rr_err is None and retired_rec_fp is not None and retired_rec_fp.exists():
        rec_data, rec_load_err = _load_json_strict(retired_rec_fp)
        if rec_load_err is not None or rec_data is None:
            return _fail("RETIRE_RECORD_INVALID", lock_precheck=lock_payload)
        if rec_data.get("batch_id") != batch_id or rec_data.get("plan_sha256") != plan["plan_sha256"]:
            return _fail("RETIRE_RECORD_MISMATCH", lock_precheck=lock_payload)
        for d in rec_data.get("retired_dirs", []):  # type: ignore[union-attr]
            if isinstance(d, str):
                dirs_to_recreate_set.add(d)
    dirs_to_recreate = sorted(dirs_to_recreate_set, key=lambda p: (p.count("/"), p))

    # Phase 1: Full read-only conflict preflight (ANY conflict -> freeze whole batch, ZERO writes).
    preflight_conflicts: list[dict[str, object]] = []
    if rr_err is not None:
        preflight_conflicts.append({"kind": "dir", "path": "retired-legacy-dirs.json", "reason": rr_err})

    for rel_d in dirs_to_recreate:
        if _is_hidden_rel_path(rel_d) or rel_d not in plan_retirable_set:
            preflight_conflicts.append({"kind": "dir", "path": rel_d, "reason": "UNAUTHORIZED_RETIRE_DIR"})
            continue
        dp, dp_err = _safe_rel_path(root, rel_d)
        if dp_err is not None or dp is None:
            preflight_conflicts.append({"kind": "dir", "path": rel_d, "reason": dp_err or "UNSAFE_LINK_DETECTED"})
            continue
        if dp.exists() or is_reparse_or_link(dp):
            dst, derr = _stat_no_follow(dp)
            if derr is not None or dst is None or not stat.S_ISDIR(dst.st_mode):
                preflight_conflicts.append({"kind": "dir", "path": rel_d, "reason": derr or "OCCUPIED_NON_DIR"})

    active_rewrite_by_target: dict[str, tuple[str, str]] = {}
    for ract in reversed(list(journal.get("rewrites", []))):  # type: ignore[arg-type]
        st_name = str(ract.get("status", "PENDING"))
        if st_name not in ("INTENT_REWRITE", "REWRITTEN_VERIFIED"):
            continue
        old_rel = str(ract["old_rel"])
        target_rel = str(ract["target_rel"])
        before_sha = str(ract["before_sha256"])
        after_sha = str(ract["after_sha256"])
        active_rewrite_by_target[target_rel] = (before_sha, after_sha)

        bak_rel = backups_map.get(old_rel)
        if not isinstance(bak_rel, str) or bak_rel != old_rel:
            preflight_conflicts.append({"kind": "rewrite", "target_rel": target_rel, "backup_rel": bak_rel, "reason": "BACKUP_MISSING"})
            continue
        bak_fp, bp_err = _safe_rel_path(batch_bdir, bak_rel)
        if bp_err is not None or bak_fp is None:
            preflight_conflicts.append({"kind": "rewrite", "target_rel": target_rel, "backup_rel": bak_rel, "reason": bp_err or "UNSAFE_BACKUP_DIR"})
            continue
        braw, b_err = _read_regular_single_bytes(bak_fp)
        if b_err is not None or braw is None or sha256_bytes(braw) != before_sha:
            preflight_conflicts.append({"kind": "rewrite", "target_rel": target_rel, "backup_rel": bak_rel, "reason": "BACKUP_HASH_MISMATCH"})
            continue

        dst_fp, d_err = _safe_rel_path(root, target_rel)
        if d_err is not None or dst_fp is None:
            preflight_conflicts.append({"kind": "rewrite", "target_rel": target_rel, "backup_rel": bak_rel, "reason": d_err or "UNSAFE_LINK_DETECTED"})
            continue
        cur_raw, cur_err = _read_regular_single_bytes(dst_fp)
        if cur_err is not None or cur_raw is None:
            preflight_conflicts.append({"kind": "rewrite", "target_rel": target_rel, "backup_rel": bak_rel, "reason": cur_err or "UNREADABLE_TARGET"})
            continue
        cur_sha = sha256_bytes(cur_raw)
        if cur_sha not in (before_sha, after_sha):
            preflight_conflicts.append({"kind": "rewrite", "target_rel": target_rel, "backup_rel": bak_rel, "reason": "THIRD_PARTY_MODIFIED"})

    for act in reversed(list(journal.get("moves", []))):  # type: ignore[arg-type]
        st_name = str(act.get("status", "PENDING"))
        if st_name not in ("INTENT_MOVE", "MOVED_VERIFIED", "ROLLBACK_MOVE_INTENT"):
            continue
        old_rel = str(act["old_rel"])
        new_rel = str(act["new_rel"])
        before_sha = str(act["before_sha256"])
        bak_rel = backups_map.get(old_rel)
        if not isinstance(bak_rel, str) or bak_rel != old_rel:
            preflight_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "BACKUP_MISSING"})
            continue
        bak_fp, bp_err = _safe_rel_path(batch_bdir, bak_rel)
        if bp_err is not None or bak_fp is None:
            preflight_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": bp_err or "UNSAFE_BACKUP_DIR"})
            continue
        braw, b_err = _read_regular_single_bytes(bak_fp)
        if b_err is not None or braw is None or sha256_bytes(braw) != before_sha:
            preflight_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "BACKUP_HASH_MISMATCH"})
            continue

        old_fp, o_err = _safe_rel_path(root, old_rel)
        new_fp, n_err = _safe_rel_path(root, new_rel)
        if o_err is not None or old_fp is None:
            preflight_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": o_err or "UNSAFE_LINK_DETECTED"})
            continue
        if n_err is not None or new_fp is None:
            preflight_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": n_err or "UNSAFE_LINK_DETECTED"})
            continue

        allowed_new_shas = {before_sha}
        if new_rel in active_rewrite_by_target:
            allowed_new_shas.add(active_rewrite_by_target[new_rel][1])

        old_exists = old_fp.exists() or is_reparse_or_link(old_fp)
        new_exists = new_fp.exists() or is_reparse_or_link(new_fp)
        allow_old_reoccupy = st_name in ("INTENT_MOVE", "ROLLBACK_MOVE_INTENT")
        if not old_exists and not new_exists:
            preflight_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "BOTH_PATHS_MISSING"})
            continue
        if old_exists and not allow_old_reoccupy:
            preflight_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "OLD_PATH_REOCCUPIED_CONFLICT"})
            continue
        if old_exists and new_exists:
            o_raw, o_rerr = _read_regular_single_bytes(old_fp)
            n_raw, n_rerr = _read_regular_single_bytes(new_fp)
            if (
                o_rerr is not None
                or o_raw is None
                or sha256_bytes(o_raw) != before_sha
                or n_rerr is not None
                or n_raw is None
                or sha256_bytes(n_raw) not in allowed_new_shas
            ):
                preflight_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "BOTH_PATHS_CONFLICT_PRESERVED"})
            continue
        if old_exists:
            o_raw, o_rerr = _read_regular_single_bytes(old_fp)
            if o_rerr is not None or o_raw is None or sha256_bytes(o_raw) != before_sha:
                preflight_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "OLD_PATH_THIRD_PARTY_MODIFIED"})
            continue
        n_raw, n_rerr = _read_regular_single_bytes(new_fp)
        if n_rerr is not None or n_raw is None or sha256_bytes(n_raw) not in allowed_new_shas:
            preflight_conflicts.append({"kind": "move", "old_rel": old_rel, "new_rel": new_rel, "backup_rel": bak_rel, "reason": "NEW_PATH_THIRD_PARTY_MODIFIED"})

    if preflight_conflicts:
        attempted_phase = "ROLLBACK_BLOCKED_CONFLICTS"
        journal["phase"] = attempted_phase
        journal["lock_precheck"] = lock_payload
        journal["updated_at"] = _utc_now_iso()
        blk_ok, blk_err = _save_journal(journal_path, journal)
        actual_persisted = (
            attempted_phase
            if blk_ok
            else _probe_persisted_journal_phase(journal_path, expected_plan_sha256, root)
        )
        extra_blk: dict[str, object] = {
            "mode": "rollback",
            "batch_id": batch_id,
            "phase": actual_persisted,
            "attempted_phase": attempted_phase,
            "persisted_phase": actual_persisted,
            "journal_saved": blk_ok,
            "reverted_moves": 0,
            "reverted_rewrites": 0,
            "removed_dirs_count": 0,
            "frozen_conflicts": preflight_conflicts,
            "lock_precheck": lock_payload,
        }
        if not blk_ok:
            extra_blk["journal_error"] = blk_err
        return _fail("ROLLBACK_CONFLICTS_FROZEN", **extra_blk)

    # Phase 2: Execute rollback (persist ROLLBACK_IN_PROGRESS before ANY vault mutation).
    journal["phase"] = "ROLLBACK_IN_PROGRESS"
    journal["lock_precheck"] = lock_payload
    journal["updated_at"] = _utc_now_iso()
    j_ok, j_err = _save_journal(journal_path, journal)
    if not j_ok:
        return _fail("ROLLBACK_JOURNAL_WRITE_FAILED", detail=j_err, lock_precheck=lock_payload)

    for rel_d in dirs_to_recreate:
        dp, dp_err = _safe_rel_path(root, rel_d)
        if dp_err is not None or dp is None:
            return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", detail=dp_err or "UNSAFE_LINK_DETECTED", lock_precheck=lock_payload)
        if not dp.exists():
            try:
                dp.mkdir(parents=True, exist_ok=True)
            except OSError:
                return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", detail="DIR_RECREATE_FAILED", lock_precheck=lock_payload)

    reverted_rewrites = 0
    for ract in reversed(list(journal.get("rewrites", []))):  # type: ignore[arg-type]
        st_name = str(ract.get("status", "PENDING"))
        if st_name not in ("INTENT_REWRITE", "REWRITTEN_VERIFIED"):
            continue
        old_rel = str(ract["old_rel"])
        target_rel = str(ract["target_rel"])
        before_sha = str(ract["before_sha256"])
        after_sha = str(ract["after_sha256"])
        bak_fp, bp_err = _safe_rel_path(batch_bdir, str(backups_map[old_rel]))
        dst_fp, dp_err = _safe_rel_path(root, target_rel)
        if bp_err is not None or bak_fp is None or dp_err is not None or dst_fp is None:
            return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", target_rel=target_rel, lock_precheck=lock_payload)
        cur_raw, cur_err = _read_regular_single_bytes(dst_fp)
        if cur_err is not None or cur_raw is None:
            return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", target_rel=target_rel, lock_precheck=lock_payload)
        cur_sha = sha256_bytes(cur_raw)
        if cur_sha == before_sha:
            ract["status"] = "ROLLED_BACK"
            reverted_rewrites += 1
        elif cur_sha == after_sha:
            bak_raw, b_err = _read_regular_single_bytes(bak_fp)
            if b_err is not None or bak_raw is None or sha256_bytes(bak_raw) != before_sha:
                return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", target_rel=target_rel, lock_precheck=lock_payload)
            tmp_rb, stg_err = _write_temp_synced(dst_fp.parent, "rb", bak_raw, "rollback_rewrite")
            if stg_err is not None or tmp_rb is None:
                return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", target_rel=target_rel, lock_precheck=lock_payload)
            try:
                os.replace(tmp_rb, dst_fp)
            except OSError:
                _remove_quiet(tmp_rb)
                return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", target_rel=target_rel, lock_precheck=lock_payload)
            chk_raw, chk_err = _read_regular_single_bytes(dst_fp)
            if chk_err is not None or chk_raw is None or sha256_bytes(chk_raw) != before_sha:
                return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", target_rel=target_rel, lock_precheck=lock_payload)
            ract["status"] = "ROLLED_BACK"
            reverted_rewrites += 1
        else:
            return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", target_rel=target_rel, lock_precheck=lock_payload)
        journal["updated_at"] = _utc_now_iso()
        s_ok, s_err = _save_journal(journal_path, journal)
        if not s_ok:
            return _fail("ROLLBACK_JOURNAL_UNVERIFIED", detail=s_err, reverted_rewrites=reverted_rewrites, lock_precheck=lock_payload)

    reverted_moves = 0
    for act in reversed(list(journal.get("moves", []))):  # type: ignore[arg-type]
        st_name = str(act.get("status", "PENDING"))
        if st_name not in ("INTENT_MOVE", "MOVED_VERIFIED", "ROLLBACK_MOVE_INTENT"):
            continue
        old_rel = str(act["old_rel"])
        new_rel = str(act["new_rel"])
        before_sha = str(act["before_sha256"])
        old_fp, o_err = _safe_rel_path(root, old_rel)
        new_fp, n_err = _safe_rel_path(root, new_rel)
        if o_err is not None or old_fp is None or n_err is not None or new_fp is None:
            return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", old_rel=old_rel, lock_precheck=lock_payload)

        old_exists = old_fp.exists() or is_reparse_or_link(old_fp)
        new_exists = new_fp.exists() or is_reparse_or_link(new_fp)
        allow_old_reoccupy = st_name in ("INTENT_MOVE", "ROLLBACK_MOVE_INTENT")
        if old_exists and not allow_old_reoccupy:
            return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", detail="OLD_PATH_REOCCUPIED_CONFLICT", old_rel=old_rel, lock_precheck=lock_payload)
        if st_name == "MOVED_VERIFIED":
            act["status"] = "ROLLBACK_MOVE_INTENT"
            journal["updated_at"] = _utc_now_iso()
            mi_ok, mi_err = _save_journal(journal_path, journal)
            if not mi_ok:
                return _fail(
                    "ROLLBACK_JOURNAL_UNVERIFIED",
                    detail=mi_err,
                    old_rel=old_rel,
                    reverted_moves=reverted_moves,
                    reverted_rewrites=reverted_rewrites,
                    lock_precheck=lock_payload,
                )
        if old_exists and new_exists:
            o_raw, o_rerr = _read_regular_single_bytes(old_fp)
            n_raw, n_rerr = _read_regular_single_bytes(new_fp)
            if (
                o_rerr is not None
                or o_raw is None
                or sha256_bytes(o_raw) != before_sha
                or n_rerr is not None
                or n_raw is None
                or sha256_bytes(n_raw) != before_sha
            ):
                return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", old_rel=old_rel, lock_precheck=lock_payload)
            try:
                new_fp.unlink()
            except OSError:
                return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", old_rel=old_rel, lock_precheck=lock_payload)
        elif old_exists and not new_exists:
            o_raw, o_rerr = _read_regular_single_bytes(old_fp)
            if o_rerr is not None or o_raw is None or sha256_bytes(o_raw) != before_sha:
                return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", old_rel=old_rel, lock_precheck=lock_payload)
        elif not old_exists and new_exists:
            n_raw, n_rerr = _read_regular_single_bytes(new_fp)
            if n_rerr is not None or n_raw is None or sha256_bytes(n_raw) != before_sha:
                return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", old_rel=old_rel, lock_precheck=lock_payload)
            old_fp.parent.mkdir(parents=True, exist_ok=True)
            w_ok, w_err = write_new_exclusive(old_fp, n_raw, temp_prefix="rbm")
            if not w_ok:
                return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", detail=w_err, old_rel=old_rel, lock_precheck=lock_payload)
            try:
                new_fp.unlink()
            except OSError:
                return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", old_rel=old_rel, lock_precheck=lock_payload)
        else:
            return _fail("ROLLBACK_INTERRUPTED_MANUAL_REVIEW", old_rel=old_rel, lock_precheck=lock_payload)

        act["status"] = "ROLLED_BACK"
        reverted_moves += 1
        journal["updated_at"] = _utc_now_iso()
        s_ok, s_err = _save_journal(journal_path, journal)
        if not s_ok:
            return _fail(
                "ROLLBACK_JOURNAL_UNVERIFIED",
                detail=s_err,
                reverted_moves=reverted_moves,
                reverted_rewrites=reverted_rewrites,
                lock_precheck=lock_payload,
            )

    removed_dirs: list[str] = []
    for rel_d in reversed(list(journal.get("created_dirs", []))):  # type: ignore[arg-type]
        dp, dp_err = _safe_rel_path(root, str(rel_d))
        if dp_err is not None or dp is None:
            continue
        is_emp, e_err = _is_dir_strictly_empty(dp)
        if e_err is None and is_emp:
            try:
                dp.rmdir()
                removed_dirs.append(str(rel_d))
            except OSError:
                pass

    journal["phase"] = "ROLLED_BACK"
    journal["updated_at"] = _utc_now_iso()
    j_ok, j_err = _save_journal(journal_path, journal)
    if not j_ok:
        return _fail(
            "ROLLBACK_JOURNAL_UNVERIFIED",
            detail=j_err,
            reverted_moves=reverted_moves,
            reverted_rewrites=reverted_rewrites,
            removed_dirs_count=len(removed_dirs),
            lock_precheck=lock_payload,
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
        "lock_precheck": lock_payload,
    }, exit_code_for(PASS)
