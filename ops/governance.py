"""P1 governance checks (`triage-preview`, `conflicts`, `check-skills`, `init`).

All commands except `init` are strictly read-only. Outputs contain only stable
ids, status/reason codes, and integer counts — never file bodies, absolute
paths, host drive letters, or private filenames.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path
from urllib.parse import unquote

from . import (
    FAIL,
    PASS,
    UNKNOWN,
    WARN,
    check_no_links_up_to,
    exit_code_for,
    has_control_chars,
    is_reparse_or_link,
    is_unc_or_device_path,
    is_unsupported_windows_path_form,
    validate_safe_dir,
    validate_safe_file,
)
from .brief import _has_private_path_in_body
from .layout import LAYOUT_LEGACY, LAYOUT_V2
from .refactor import (
    V2_INIT_EXTRA_DIRS,
    _is_history_verbatim,
    apply_known_template_field_conversions,
    map_legacy_rel_to_v2,
    rewrite_markdown_links_for_move,
)

_MAX_READ_BYTES = 2 * 1024 * 1024
_SHA64_RE = re.compile(r"^[0-9A-Fa-f]{64}$")
_CONFLICT_MARKER = "sync-conflict"

# Deterministic L3 credential indicators (aid only; NOT a security guarantee).
_L3_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bFAKE_TOKEN_[A-Za-z0-9_-]+\b"),
    re.compile(r"(?i)\b(?:api_key|apikey|access_token|secret_key|password)\s*[:=]\s*['\"]?[^\s'\"]{6,}"),
)

_SKILL_HEAD_RE = re.compile(r"^##\s+(.+?)\s*$")
_SKILL_KV_RE = re.compile(r"^-\s+([a-z_]+)\s*:\s*(.*?)\s*$")
_SKILL_PATH_RE = re.compile(r"^skills/([A-Za-z0-9][A-Za-z0-9._-]{0,63})/SKILL\.md$")
_REQUIRED_SKILL_KEYS = ("name", "version", "license", "path", "checksum")

# Explicit frozen per-file starter allowlist for `ops init --target DIR`.
_INIT_MANIFEST: tuple[str, ...] = (
    "SKILLS-INDEX.md",
    "skills/knowledge-system-workflow/SKILL.md",
    "skills/project-governance-workflow/SKILL.md",
    "vault/AGENTS.md",
    "vault/AI-INDEX.md",
    "vault/AI-POLICY.md",
    "vault/CLAUDE.md",
    "vault/COPY_TO_YOUR_AGENT.md",
    "vault/inbox/README.md",
    "vault/inbox/quick-notes.md",
    "vault/inbox/triage-demo.md",
    "vault/personal/USER.md",
    "vault/projects/community/CURRENT.md",
    "vault/projects/community/DECISIONS.md",
    "vault/projects/community/README.md",
    "vault/projects/community/docs/registration-v0.1.md",
    "vault/projects/community/docs/registration-v0.2.md",
    "vault/projects/community/drafts/deadline-check-draft.md",
    "vault/projects/reading-plan.md",
    "vault/templates/decision.md",
    "vault/templates/learning-note.md",
    "vault/templates/personal-change.md",
    "vault/templates/project-current.md",
    "vault/templates/project-readme.md",
    "vault/templates/project-single.md",
    "vault/templates/reference-excerpt.md",
    "vault/templates/weekly-review.md",
)


def _lexical_path_error(path_str: str) -> str | None:
    if is_unc_or_device_path(path_str):
        return "UNC_PATH_REJECTED"
    if is_unsupported_windows_path_form(path_str):
        return "UNSUPPORTED_PATH_FORM"
    return None


def _preflight_paths(paths: list[str]) -> str | None:
    for p in paths:
        err = _lexical_path_error(p)
        if err is not None:
            return err
    return None


def _fail(reason: str, **extra: object) -> tuple[dict, int]:
    payload: dict[str, object] = {"schema": 1, "status": FAIL, "reason": reason}
    payload.update(extra)
    return payload, exit_code_for(FAIL)


def _validate_rel_inside_vault(rel_str: str, *, allow_personal: bool = False) -> tuple[Path | None, str | None]:
    if not isinstance(rel_str, str) or not rel_str.strip():
        return None, "INVALID_REL_PATH"
    if is_unc_or_device_path(rel_str):
        return None, "UNC_PATH_REJECTED"
    if has_control_chars(rel_str):
        return None, "INVALID_REL_PATH"
    if any(ch in rel_str for ch in ("\\", ":", "%", "#", "?")):
        return None, "INVALID_REL_PATH"
    if rel_str.startswith("/"):
        return None, "INVALID_REL_PATH"
    parts = rel_str.split("/")
    if any(seg in ("", ".", "..") for seg in parts):
        return None, "INVALID_REL_PATH"
    if not allow_personal and any(seg.casefold() in ("personal", "01-profile-个人档案") for seg in parts):
        return None, "PERSONAL_DIR_FORBIDDEN"
    return Path(*parts), None


def _read_regular_bytes(path: Path) -> tuple[bytes | None, str | None]:
    if is_reparse_or_link(path):
        return None, "UNSAFE_LINK_DETECTED"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, "FILE_MISSING"
    except OSError:
        return None, "UNREADABLE_FILE"
    if not stat.S_ISREG(st.st_mode):
        return None, "UNSAFE_FILE_TYPE"
    if st.st_size > _MAX_READ_BYTES:
        return None, "FILE_TOO_LARGE"
    try:
        return path.read_bytes(), None
    except OSError:
        return None, "UNREADABLE_FILE"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def _is_sensitive_content(text: str) -> bool:
    if _has_private_path_in_body(text):
        return True
    for pat in _L3_PATTERNS:
        if pat.search(text):
            return True
    return False


def run_triage_preview(
    root_str: str,
    *,
    inbox_rel: str = "inbox",
    target_dir_rel: str | None = None,
    ref_scope_rels: list[str] | None = None,
) -> tuple[dict, int]:
    """Read-only G2 inbox triage preview. Never moves files or edits links."""
    lex_err = _preflight_paths([root_str])
    if lex_err is not None:
        return _fail(lex_err, can_move=False)

    inbox_path_rel, inbox_err = _validate_rel_inside_vault(inbox_rel)
    if inbox_err is not None or inbox_path_rel is None:
        return _fail(inbox_err or "INVALID_REL_PATH", can_move=False)

    target_path_rel: Path | None = None
    if target_dir_rel is not None:
        target_path_rel, t_err = _validate_rel_inside_vault(target_dir_rel)
        if t_err is not None or target_path_rel is None:
            return _fail(t_err or "INVALID_REL_PATH", can_move=False)

    scope_rels: list[Path] = []
    if ref_scope_rels:
        for raw_rel in ref_scope_rels:
            sr, sr_err = _validate_rel_inside_vault(raw_rel)
            if sr_err is not None or sr is None:
                return _fail(sr_err or "INVALID_REL_PATH", can_move=False)
            scope_rels.append(sr)

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        return _fail(root_err or "INVALID_DIRECTORY", can_move=False)

    inbox_abs = root / inbox_path_rel
    link_err = check_no_links_up_to(root, inbox_abs)
    if link_err is not None:
        return _fail(link_err, can_move=False)
    try:
        if not inbox_abs.exists():
            return _fail("INBOX_MISSING", can_move=False)
        if not inbox_abs.is_dir():
            return _fail("NOT_A_DIRECTORY", can_move=False)
    except OSError:
        return {"schema": 1, "status": UNKNOWN, "reason": "UNREADABLE_DIR", "can_move": False}, exit_code_for(UNKNOWN)

    target_names_folded: set[str] | None = None
    if target_path_rel is not None:
        target_abs = root / target_path_rel
        t_link_err = check_no_links_up_to(root, target_abs)
        if t_link_err is not None:
            return _fail(t_link_err, can_move=False)
        try:
            if not target_abs.exists() or not target_abs.is_dir():
                return _fail("TARGET_DIR_MISSING", can_move=False)
            target_names_folded = set()
            with os.scandir(target_abs) as entries:
                for entry in entries:
                    if is_reparse_or_link(Path(entry.path)):
                        return _fail("UNSAFE_LINK_DETECTED", can_move=False)
                    target_names_folded.add(entry.name.casefold())
        except OSError:
            return {"schema": 1, "status": UNKNOWN, "reason": "UNREADABLE_DIR", "can_move": False}, exit_code_for(UNKNOWN)

    # Read declared reference scope files (never recurse unknown directories or personal/).
    ref_search_forms: list[tuple[str, str, str]] = []
    if scope_rels:
        for sr in scope_rels:
            ref_abs = root / sr
            r_link_err = check_no_links_up_to(root, ref_abs)
            if r_link_err is not None:
                return _fail(r_link_err, can_move=False)
            raw_ref, ref_err = _read_regular_bytes(ref_abs)
            if ref_err == "UNSAFE_LINK_DETECTED":
                return _fail("UNSAFE_LINK_DETECTED", can_move=False)
            if ref_err is not None or raw_ref is None:
                return {"schema": 1, "status": UNKNOWN, "reason": "REF_SCOPE_UNREADABLE", "can_move": False}, exit_code_for(UNKNOWN)
            try:
                rt = raw_ref.decode("utf-8-sig")
            except UnicodeDecodeError:
                return {"schema": 1, "status": UNKNOWN, "reason": "REF_SCOPE_UNREADABLE", "can_move": False}, exit_code_for(UNKNOWN)
            rt_fold = rt.casefold()
            rt_unq_fold = unquote(rt).casefold()
            rt_slash_fold = rt_unq_fold.replace("\\", "/")
            ref_search_forms.append((rt_fold, rt_unq_fold, rt_slash_fold))

    inbox_entries: list[tuple[str, Path]] = []
    try:
        with os.scandir(inbox_abs) as entries:
            for entry in entries:
                if entry.name == "README.md":
                    continue
                ep = Path(entry.path)
                if is_reparse_or_link(ep):
                    return _fail("UNSAFE_LINK_DETECTED", can_move=False)
                st = os.lstat(ep)
                if stat.S_ISREG(st.st_mode):
                    inbox_entries.append((entry.name, ep))
    except OSError:
        return {"schema": 1, "status": UNKNOWN, "reason": "UNREADABLE_DIR", "can_move": False}, exit_code_for(UNKNOWN)

    inbox_entries.sort(key=lambda pair: pair[0])
    items: list[dict[str, object]] = []
    hold_count = 0
    candidate_count = 0
    unreadable_count = 0

    for idx, (fname, fpath) in enumerate(inbox_entries, start=1):
        item_id = f"item_{idx}"
        raw, read_err = _read_regular_bytes(fpath)
        if read_err == "UNSAFE_LINK_DETECTED":
            return _fail("UNSAFE_LINK_DETECTED", can_move=False)
        if read_err is not None or raw is None:
            unreadable_count += 1
            hold_count += 1
            items.append({"id": item_id, "decision": "HOLD", "reason": "UNREADABLE_FILE", "can_move": False})
            continue
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            unreadable_count += 1
            hold_count += 1
            items.append({"id": item_id, "decision": "HOLD", "reason": "UNREADABLE_FILE", "can_move": False})
            continue

        if _is_sensitive_content(text):
            hold_count += 1
            items.append({"id": item_id, "decision": "HOLD", "reason": "SENSITIVE_CONTENT", "can_move": False})
            continue
        if target_names_folded is None:
            hold_count += 1
            items.append({"id": item_id, "decision": "HOLD", "reason": "DESTINATION_UNKNOWN", "can_move": False})
            continue
        fname_fold = fname.casefold()
        if fname_fold in target_names_folded:
            hold_count += 1
            items.append({"id": item_id, "decision": "HOLD", "reason": "NAME_CONFLICT", "can_move": False})
            continue
        if not scope_rels:
            hold_count += 1
            items.append({"id": item_id, "decision": "HOLD", "reason": "REF_SCOPE_INCOMPLETE", "can_move": False})
            continue
        rel_item_posix = (inbox_path_rel / fname).as_posix()
        rel_fold = rel_item_posix.casefold()
        referenced = False
        wiki_tokens: tuple[str, ...] = ()
        if fname_fold.endswith(".md"):
            stem = fname_fold[:-3]
            rel_stem = rel_fold[:-3]
            wiki_tokens = (
                f"[[{stem}]]",
                f"[[{stem}|",
                f"[[{stem}#",
                f"[[{rel_stem}]]",
                f"[[{rel_stem}|",
                f"[[{rel_stem}#",
            )
        for rt_fold, rt_unq_fold, rt_slash_fold in ref_search_forms:
            if (
                fname_fold in rt_fold
                or rel_fold in rt_fold
                or fname_fold in rt_unq_fold
                or rel_fold in rt_unq_fold
                or fname_fold in rt_slash_fold
                or rel_fold in rt_slash_fold
                or any(tok in rt_slash_fold for tok in wiki_tokens)
            ):
                referenced = True
                break
        if referenced:
            hold_count += 1
            items.append({"id": item_id, "decision": "HOLD", "reason": "REFERENCED_IN_SCOPE", "can_move": False})
            continue

        candidate_count += 1
        items.append({"id": item_id, "decision": "REVIEW_CANDIDATE", "reason": "READY_FOR_HUMAN_REVIEW", "can_move": False})

    counts = {
        "total": len(items),
        "hold": hold_count,
        "review_candidate": candidate_count,
        "unreadable": unreadable_count,
    }
    if unreadable_count:
        status, reason = UNKNOWN, "UNREADABLE_FILE"
    elif hold_count:
        status, reason = WARN, "HOLD_ITEMS_PRESENT"
    else:
        status, reason = PASS, "OK"

    return {
        "schema": 1,
        "status": status,
        "reason": reason,
        "can_move": False,
        "counts": counts,
        "items": items,
        "note": "Read-only preview; never moves files or modifies links. Rule checks are aids only.",
    }, exit_code_for(status)


def run_conflicts(root_str: str, *, ignore_file: str | None = None) -> tuple[dict, int]:
    """Scan filenames under --root for sync-conflict markers without reading bodies."""
    paths_to_check = [root_str] + ([ignore_file] if ignore_file is not None else [])
    lex_err = _preflight_paths(paths_to_check)
    if lex_err is not None:
        return _fail(lex_err)

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        return _fail(root_err or "INVALID_DIRECTORY")

    ignored: set[str] = set()
    if ignore_file is not None:
        ig_path, ig_err = validate_safe_file(ignore_file)
        if ig_err is not None or ig_path is None:
            return _fail(ig_err or "INVALID_IGNORE_FILE")
        if ig_path == root or ig_path.is_relative_to(root):
            return _fail("UNSAFE_IGNORE_FILE")
        raw_ig, read_err = _read_regular_bytes(ig_path)
        if read_err is not None or raw_ig is None:
            return {"schema": 1, "status": UNKNOWN, "reason": "UNREADABLE_IGNORE_FILE"}, exit_code_for(UNKNOWN)
        try:
            for line in raw_ig.decode("utf-8-sig").splitlines():
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    ignored.add(stripped.replace("\\", "/"))
        except UnicodeDecodeError:
            return {"schema": 1, "status": UNKNOWN, "reason": "UNREADABLE_IGNORE_FILE"}, exit_code_for(UNKNOWN)

    known_count = 0
    new_count = 0
    unreadable_dirs = 0
    scanned_files = 0
    stack: list[Path] = [root]

    while stack:
        current = stack.pop()
        if is_reparse_or_link(current):
            return _fail("UNSAFE_LINK_DETECTED")
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    ep = Path(entry.path)
                    if is_reparse_or_link(ep):
                        return _fail("UNSAFE_LINK_DETECTED")
                    try:
                        st = os.lstat(ep)
                    except OSError:
                        unreadable_dirs += 1
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(ep)
                    elif stat.S_ISREG(st.st_mode):
                        scanned_files += 1
                        if _CONFLICT_MARKER in entry.name.lower():
                            rel = ep.relative_to(root).as_posix()
                            if rel in ignored:
                                known_count += 1
                            else:
                                new_count += 1
        except OSError:
            unreadable_dirs += 1

    counts = {
        "scanned_files": scanned_files,
        "known_historical": known_count,
        "new_conflicts": new_count,
        "unreadable_dirs": unreadable_dirs,
    }
    note = "No conflicts detected in declared scope does not prove cross-device sync is complete."
    if unreadable_dirs:
        return {"schema": 1, "status": UNKNOWN, "reason": "UNREADABLE_DIR", "counts": counts, "note": note}, exit_code_for(UNKNOWN)
    if new_count:
        return {"schema": 1, "status": WARN, "reason": "SYNC_CONFLICT_DETECTED", "counts": counts, "note": note}, exit_code_for(WARN)
    return {"schema": 1, "status": PASS, "reason": "NO_CONFLICTS_IN_SCOPE", "counts": counts, "note": note}, exit_code_for(PASS)


def _parse_skills_index(text: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        m_head = _SKILL_HEAD_RE.match(line)
        if m_head:
            if current is not None:
                entries.append(current)
            current = {"_section": m_head.group(1)}
            continue
        if current is None:
            continue
        m_kv = _SKILL_KV_RE.match(line)
        if m_kv:
            current[m_kv.group(1)] = m_kv.group(2)
    if current is not None:
        entries.append(current)
    return entries


def run_check_skills(root_str: str) -> tuple[dict, int]:
    """Verify SKILLS-INDEX.md metadata and SHA-256 checksums without claiming client load."""
    lex_err = _preflight_paths([root_str])
    if lex_err is not None:
        return _fail(lex_err, placement_verified=False, loaded_in_client=UNKNOWN, permissions_granted=UNKNOWN)

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        return _fail(root_err or "INVALID_DIRECTORY", placement_verified=False, loaded_in_client=UNKNOWN, permissions_granted=UNKNOWN)

    index_path = root / "SKILLS-INDEX.md"
    link_err = check_no_links_up_to(root, index_path)
    if link_err is not None:
        return _fail(link_err, placement_verified=False, loaded_in_client=UNKNOWN, permissions_granted=UNKNOWN)
    raw_idx, read_err = _read_regular_bytes(index_path)
    if read_err == "FILE_MISSING":
        return _fail("SKILLS_INDEX_MISSING", placement_verified=False, loaded_in_client=UNKNOWN, permissions_granted=UNKNOWN)
    if read_err is not None or raw_idx is None:
        return {"schema": 1, "status": UNKNOWN, "reason": "UNREADABLE_FILE", "placement_verified": False, "loaded_in_client": UNKNOWN, "permissions_granted": UNKNOWN}, exit_code_for(UNKNOWN)
    try:
        entries = _parse_skills_index(raw_idx.decode("utf-8-sig"))
    except UnicodeDecodeError:
        return {"schema": 1, "status": UNKNOWN, "reason": "UNREADABLE_FILE", "placement_verified": False, "loaded_in_client": UNKNOWN, "permissions_granted": UNKNOWN}, exit_code_for(UNKNOWN)

    if not entries:
        return _fail("SKILLS_INDEX_EMPTY", placement_verified=False, loaded_in_client=UNKNOWN, permissions_granted=UNKNOWN)

    verified = 0
    missing = 0
    mismatch = 0
    incomplete = 0
    unsafe = 0
    unreadable = 0
    invalid_path = 0
    name_mismatch = 0
    duplicate = 0
    seen_names: set[str] = set()
    seen_paths: set[str] = set()

    for entry in entries:
        if any(not entry.get(k, "").strip() for k in _REQUIRED_SKILL_KEYS) or not _SHA64_RE.fullmatch(entry["checksum"]):
            incomplete += 1
            continue
        rel_str = entry["path"]
        rel_path, rel_err = _validate_rel_inside_vault(rel_str, allow_personal=False)
        if rel_err is not None or rel_path is None:
            unsafe += 1
            continue
        m_skill = _SKILL_PATH_RE.fullmatch(rel_str)
        if m_skill is None:
            invalid_path += 1
            continue
        skill_dir = m_skill.group(1)
        if entry["name"] != skill_dir or entry.get("_section") != skill_dir:
            name_mismatch += 1
            continue
        name_key = entry["name"].casefold()
        path_key = rel_str.casefold()
        if name_key in seen_names or path_key in seen_paths:
            duplicate += 1
            continue
        seen_names.add(name_key)
        seen_paths.add(path_key)

        skill_abs = root / rel_path
        s_link_err = check_no_links_up_to(root, skill_abs)
        if s_link_err is not None:
            unsafe += 1
            continue
        raw_skill, s_err = _read_regular_bytes(skill_abs)
        if s_err == "FILE_MISSING":
            missing += 1
            continue
        if s_err == "UNSAFE_LINK_DETECTED" or s_err == "UNSAFE_FILE_TYPE":
            unsafe += 1
            continue
        if s_err is not None or raw_skill is None:
            unreadable += 1
            continue
        if _sha256_bytes(raw_skill) != entry["checksum"].upper():
            mismatch += 1
            continue
        verified += 1

    counts = {
        "total": len(entries),
        "verified": verified,
        "missing": missing,
        "mismatch": mismatch,
        "incomplete": incomplete,
        "unsafe": unsafe,
        "unreadable": unreadable,
        "invalid_path": invalid_path,
        "name_mismatch": name_mismatch,
        "duplicate": duplicate,
    }
    placement_verified = (verified == len(entries) and len(entries) > 0)
    if unsafe:
        status, reason = FAIL, "UNSAFE_LINK_DETECTED"
    elif duplicate:
        status, reason = FAIL, "SKILL_DUPLICATE_ENTRY"
    elif invalid_path:
        status, reason = FAIL, "SKILL_PATH_INVALID"
    elif name_mismatch:
        status, reason = FAIL, "SKILL_NAME_MISMATCH"
    elif incomplete:
        status, reason = FAIL, "SKILL_METADATA_INCOMPLETE"
    elif missing:
        status, reason = FAIL, "SKILL_FILE_MISSING"
    elif mismatch:
        status, reason = FAIL, "SKILL_CHECKSUM_MISMATCH"
    elif unreadable:
        status, reason = UNKNOWN, "UNREADABLE_FILE"
    else:
        status, reason = PASS, "OK"

    return {
        "schema": 1,
        "status": status,
        "reason": reason,
        "placement_verified": placement_verified,
        "loaded_in_client": UNKNOWN,
        "permissions_granted": UNKNOWN,
        "counts": counts,
    }, exit_code_for(status)


def _load_init_manifest(
    package_root: Path,
    *,
    canon_layout: str = LAYOUT_LEGACY,
) -> tuple[list[tuple[Path, bytes, str]], str | None]:
    raw_items: list[tuple[str, bytes]] = []
    for rel_str in _INIT_MANIFEST:
        rel_path = Path(*rel_str.split("/"))
        src = package_root / rel_path
        link_err = check_no_links_up_to(package_root, src)
        if link_err is not None:
            return [], link_err
        data, err = _read_regular_bytes(src)
        if err == "FILE_MISSING":
            return [], "SOURCE_TEMPLATE_MISSING"
        if err in ("UNSAFE_LINK_DETECTED", "UNSAFE_FILE_TYPE"):
            return [], err
        if err is not None or data is None:
            return [], "SOURCE_TEMPLATE_UNREADABLE"
        if rel_str == "vault/AGENTS.md":
            # The full download has a docs/workflow.md sibling, but an init
            # target is deliberately only a data/skill starter. Keep the
            # source template untouched and use local navigation in both
            # layouts without giving lint access beyond the vault.
            data = data.replace(
                "[../docs/workflow.md](../docs/workflow.md)".encode("utf-8"),
                (
                    "[本地治理规则](AI-POLICY.md) 与 [通用入口提示词](COPY_TO_YOUR_AGENT.md)。"
                    "本初始副本仅含资料模板与技能；完整手册 \x60docs/workflow.md\x60、"
                    "ops 和可选工具仍在原始下载工具包，未复制到本副本。需要时从原工具包打开或运行；"
                    "无法访问时按本入口直读，不自动查找上级目录。"
                ).encode("utf-8"),
            )
        raw_items.append((rel_str, data))

    if canon_layout != LAYOUT_V2:
        return [
            (Path(*rel_str.split("/")), data, _sha256_bytes(data))
            for rel_str, data in raw_items
        ], None

    move_map_folded: dict[str, str] = {}
    for rel_str, _data in raw_items:
        if rel_str.startswith("vault/"):
            old_vrel = rel_str[len("vault/"):]
            move_map_folded[old_vrel.casefold()] = map_legacy_rel_to_v2(old_vrel, LAYOUT_LEGACY)

    _v2_rewrite_entries = frozenset({
        "agents.md",
        "ai-policy.md",
        "ai-index.md",
        "claude.md",
        "copy_to_your_agent.md",
        "inbox/readme.md",
        "projects/community/readme.md",
        "projects/community/current.md",
        "projects/reading-plan.md",
    })
    loaded: list[tuple[Path, bytes, str]] = []
    for rel_str, data in raw_items:
        if not rel_str.startswith("vault/"):
            loaded.append((Path(*rel_str.split("/")), data, _sha256_bytes(data)))
            continue
        old_vrel = rel_str[len("vault/"):]
        new_vrel = move_map_folded[old_vrel.casefold()]
        out_bytes = data
        old_cf = old_vrel.casefold()
        should_rewrite = (
            not _is_history_verbatim(old_vrel)
            and (
                old_cf in _v2_rewrite_entries
                or (old_cf.startswith("templates/") and old_cf.endswith(".md"))
            )
        )
        if should_rewrite:
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                return [], "SOURCE_TEMPLATE_UNREADABLE"
            has_bom = data.startswith(b"\xef\xbb\xbf")
            new_text, _count = rewrite_markdown_links_for_move(
                text,
                old_vrel,
                new_vrel,
                move_map_folded,
                dir_mapper=lambda r: map_legacy_rel_to_v2(r, LAYOUT_LEGACY),
            )
            new_text = apply_known_template_field_conversions(old_vrel, new_text, LAYOUT_LEGACY)
            out_bytes = (b"\xef\xbb\xbf" if has_bom else b"") + new_text.encode("utf-8")
        dst_rel = f"vault/{new_vrel}"
        loaded.append((Path(*dst_rel.split("/")), out_bytes, _sha256_bytes(out_bytes)))
    return loaded, None


def run_init(
    target_str: str,
    *,
    layout: str = "legacy",
    package_root: Path | None = None,
) -> tuple[dict, int]:
    """Initialize a fresh empty directory with the explicit per-file starter manifest."""
    if not isinstance(layout, str):
        return _fail("UNSUPPORTED_INIT_LAYOUT", counts={"files_created": 0, "verified": 0}, partial_state="CLEAN")
    norm_lay = layout.strip().casefold()
    if norm_lay in ("legacy", LAYOUT_LEGACY):
        canon_layout = LAYOUT_LEGACY
    elif norm_lay == LAYOUT_V2:
        canon_layout = LAYOUT_V2
    else:
        return _fail("UNSUPPORTED_INIT_LAYOUT", counts={"files_created": 0, "verified": 0}, partial_state="CLEAN")

    lex_err = _preflight_paths([target_str])
    if lex_err is not None:
        return _fail(lex_err, counts={"files_created": 0, "verified": 0}, partial_state="CLEAN")

    target, target_err = validate_safe_dir(target_str)
    if target_err is not None or target is None:
        return _fail(target_err or "INVALID_DIRECTORY", counts={"files_created": 0, "verified": 0}, partial_state="CLEAN")

    try:
        pkg_root = (package_root if package_root is not None else Path(__file__).resolve().parents[1]).resolve(strict=True)
    except OSError:
        return _fail("SOURCE_TEMPLATE_UNREADABLE", counts={"files_created": 0, "verified": 0}, partial_state="CLEAN")

    if target == pkg_root or target.is_relative_to(pkg_root) or pkg_root.is_relative_to(target):
        return _fail("UNSAFE_TARGET_DIR", counts={"files_created": 0, "verified": 0}, partial_state="CLEAN")

    try:
        with os.scandir(target) as entries:
            if any(True for _ in entries):
                return _fail("TARGET_NOT_EMPTY", counts={"files_created": 0, "verified": 0}, partial_state="CLEAN")
    except OSError:
        return {"schema": 1, "status": UNKNOWN, "reason": "UNREADABLE_DIR", "counts": {"files_created": 0, "verified": 0}, "partial_state": "CLEAN"}, exit_code_for(UNKNOWN)

    manifest_items, collect_err = _load_init_manifest(pkg_root, canon_layout=canon_layout)
    if collect_err is not None:
        return _fail(collect_err, counts={"files_created": 0, "verified": 0}, partial_state="CLEAN")

    created = 0
    verified = 0
    partial_note = "Partial files created before failure are left untouched for manual inspection; no automatic overwrite or rollback."
    try:
        for rel_path, data, expected in manifest_items:
            dst_path = target / rel_path
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            with dst_path.open("xb") as handle:
                created += 1
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            rb, rb_err = _read_regular_bytes(dst_path)
            if rb_err is not None or rb is None or _sha256_bytes(rb) != expected:
                return _fail(
                    "READBACK_MISMATCH",
                    counts={"files_created": created, "verified": verified},
                    partial_state="MANUAL_CLEANUP_REQUIRED",
                    note=partial_note,
                )
            verified += 1
        if canon_layout == LAYOUT_V2:
            for extra_dir in V2_INIT_EXTRA_DIRS:
                (target / "vault").joinpath(*extra_dir.split("/")).mkdir(parents=True, exist_ok=True)
    except FileExistsError:
        return _fail(
            "TARGET_NOT_EMPTY",
            counts={"files_created": created, "verified": verified},
            partial_state=("MANUAL_CLEANUP_REQUIRED" if created else "CLEAN"),
            note=(partial_note if created else "No files were created."),
        )
    except OSError:
        return _fail(
            "INIT_WRITE_FAILED",
            counts={"files_created": created, "verified": verified},
            partial_state=("MANUAL_CLEANUP_REQUIRED" if created else "CLEAN"),
            note=(partial_note if created else "No files were created."),
        )

    return {
        "schema": 1,
        "status": PASS,
        "reason": "INITIALIZED",
        "layout": canon_layout,
        "counts": {"files_created": created, "verified": verified},
        "partial_state": "NONE",
    }, exit_code_for(PASS)
