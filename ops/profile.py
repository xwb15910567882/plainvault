"""Restricted single-profile reader (`python -B -m ops read-user`, A07/B04/R2/R5).

Protection rules:
- Only reads the single `USER.md` declared by the detected layout (classic layout
  declares none and is rejected without guessing a personal directory).
- Without `--section`, returns ONLY the approved L1 heading map (no body text).
- With `--section TITLE`, requires exact match against BOTH the frozen allowlist
  (`APPROVED_L1_SECTIONS`) AND the file's unique `## L1 标题地图` section (ignoring
  fenced code blocks; rejecting duplicate or unapproved/unknown map entries).
- Rejects prefix/substring matching, missing/duplicate declared headings and maps,
  nested/ambiguous map entries, hidden pseudo-declarations and restricted ancestors.
- Rejects a selected body with explicit L2/L3 markers, nested restricted or
  other profile headings, or ambiguous section boundaries. This is a structural
  guard, not a general personal-information or secret classifier; the owner
  remains responsible for declaring only non-sensitive L1 sections.
- Never echoes host paths or body outside the exact declared, allowed section.
"""

from __future__ import annotations

import re

from . import (
    FAIL,
    PASS,
    exit_code_for,
    has_control_chars,
    is_unc_or_device_path,
    is_unsupported_windows_path_form,
    validate_safe_dir,
)
from .layout import detect_layout
from .safe_io import read_restricted_bytes

# Fixed, closed vocabulary. A title still needs the owner's exact declaration
# inside this particular USER.md; extending this set does not migrate old maps.
APPROVED_L1_SECTIONS = frozenset({
    "工作语言与输出偏好", "常用工作节奏", "长期关注主题",
    "非敏感个人背景", "AI使用习惯", "工作方式与协作偏好",
})
_MAX_USER_BYTES = 2 * 1024 * 1024
_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_LIST_ITEM_RE = re.compile(r"^[-*+]\s+(.+?)\s*$")
_NESTED_ESCALATION_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])L[23](?![0-9])|敏感|凭据|隐私|内部|secret|restricted|private|password|token|api[_\s-]?key)",
    re.IGNORECASE,
)
_BODY_LEVEL_ESCALATION_RE = re.compile(
    r"(?:L2\s*敏感分区|(?<![A-Za-z0-9])L[23](?![0-9]))",
    re.IGNORECASE,
)


def _fail(reason: str, **extra: object) -> tuple[dict[str, object], int]:
    payload: dict[str, object] = {"schema": 1, "status": FAIL, "reason": reason}
    payload.update(extra)
    return payload, exit_code_for(FAIL)


def _strip_atx_closing_hashes(title: str) -> str:
    return re.sub(r"\s+#+$", "", title.strip())


def _indented_code(raw_line: str) -> bool:
    leading = raw_line[:len(raw_line) - len(raw_line.lstrip(" \t"))]
    return "\t" in leading or len(leading) >= 4


def _restricted_heading(title: str) -> bool:
    # "非敏感" is intentionally an approved low-sensitivity heading qualifier;
    # do not let it mask any separately declared high-sensitivity marker.
    return bool(_NESTED_ESCALATION_RE.search(title.replace("非敏感", "")))


def _parse_level2_sections(text: str) -> list[tuple[str, list[str], bool]]:
    """Read only real ATX level-2 sections; retain restricted level-1 ancestry."""
    sections: list[tuple[str, list[str], bool]] = []
    cur_title: str | None = None
    cur_lines: list[str] = []
    restricted_parent = False
    cur_restricted = False
    active_fence: tuple[str, int] | None = None
    previous_plain: str | None = None
    in_comment = False

    def flush() -> None:
        nonlocal cur_title, cur_lines
        if cur_title is not None:
            sections.append((cur_title, cur_lines, cur_restricted))
        cur_title, cur_lines = None, []

    raw_lines = text.splitlines()
    # Obsidian YAML frontmatter is metadata, not the owner's visible heading
    # declaration. An ambiguous/unclosed initial metadata block is not read.
    if raw_lines and raw_lines[0] == "---":
        closing = next((i for i in range(1, len(raw_lines)) if raw_lines[i] in ("---", "...")), None)
        if closing is None:
            return []
        raw_lines = raw_lines[closing + 1:]
    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if active_fence is not None:
            fence_char, fence_len = active_fence
            if re.match(rf"^{re.escape(fence_char)}{{{fence_len},}}\s*$", stripped):
                active_fence = None
            if cur_title is not None:
                cur_lines.append(raw_line)
            previous_plain = None
            continue

        # Do not interpret hidden HTML comments as heading/map declarations.
        # Mark a surrounding visible section ambiguous if a comment may cross
        # its apparent boundary; never silently emit hidden comment material.
        if in_comment or "<!--" in raw_line or "-->" in raw_line:
            if cur_title is not None:
                cur_restricted = True
            last_start, last_end = raw_line.rfind("<!--"), raw_line.rfind("-->")
            if last_start >= 0 or last_end >= 0:
                in_comment = last_start > last_end
            previous_plain = None
            continue

        m_fence = _FENCE_OPEN_RE.match(stripped)
        if m_fence:
            marker, info = m_fence.group(1), m_fence.group(2)
            if marker[0] != "`" or "`" not in info:
                active_fence = (marker[0], len(marker))
                if cur_title is not None:
                    cur_lines.append(raw_line)
                previous_plain = None
                continue

        # Setext level-1 titles can be ancestors of later ATX headings;
        # Setext level-2 titles can begin a sibling. Neither is an approved
        # L1 declaration in our fixed ATX format. Refuse an ambiguous selected
        # section rather than accidentally consume the sibling's body.
        if previous_plain is not None and not _indented_code(raw_line) and re.fullmatch(r"(?:=+|-+)", stripped):
            if cur_title is not None and cur_lines and cur_lines[-1].strip() == previous_plain:
                cur_lines.pop()
            if stripped.startswith("-"):
                if cur_title is not None:
                    cur_restricted = True
                flush()
                if previous_plain in APPROVED_L1_SECTIONS or previous_plain == "L1 标题地图":
                    sections.append((previous_plain, [], True))
            else:
                flush()
                restricted_parent = _restricted_heading(previous_plain)
            previous_plain = None
            continue

        m_head = None if _indented_code(raw_line) else _HEADING_RE.match(stripped)
        if m_head:
            level = len(m_head.group(1))
            title = _strip_atx_closing_hashes(m_head.group(2))
            if level <= 2:
                flush()
                if level == 1:
                    restricted_parent = _restricted_heading(title)
                else:
                    cur_title = title
                    cur_restricted = restricted_parent
                previous_plain = None
                continue

        if cur_title is not None:
            cur_lines.append(raw_line)
        previous_plain = (stripped if stripped and not m_head and not _indented_code(raw_line)
                          and not _LIST_ITEM_RE.match(stripped) else None)

    flush()
    return sections


def _extract_map_titles(body_lines: list[str]) -> tuple[list[str], str | None]:
    """Extract unique approved L1 map entries while skipping fenced code blocks."""
    titles: list[str] = []
    seen: set[str] = set()
    active_fence: tuple[str, int] | None = None

    for raw_line in body_lines:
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

        if _HEADING_RE.match(stripped):
            return [], "USER_L1_MAP_AMBIGUOUS"
        m = _LIST_ITEM_RE.match(stripped)
        if not m:
            continue
        if raw_line != raw_line.lstrip():
            return [], "USER_L1_MAP_AMBIGUOUS"
        item = m.group(1).strip()
        if len(item) >= 2 and item[0] == "`" and item[-1] == "`":
            item = item[1:-1].strip()
        if not item:
            continue
        if item not in APPROVED_L1_SECTIONS:
            return [], "USER_L1_MAP_UNAPPROVED_ENTRY"
        if item in seen:
            return [], "USER_L1_MAP_DUPLICATE"
        seen.add(item)
        titles.append(item)

    if active_fence is not None:
        return [], "USER_L1_MAP_AMBIGUOUS"
    if not titles:
        return [], "USER_L1_MAP_EMPTY"
    return titles, None


def _has_nested_escalation(body_lines: list[str]) -> bool:
    active_fence: tuple[str, int] | None = None
    for raw_line in body_lines:
        stripped = raw_line.strip()
        if _BODY_LEVEL_ESCALATION_RE.search(raw_line):
            return True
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
        if m_head and len(m_head.group(1)) >= 3:
            sub_title = _strip_atx_closing_hashes(m_head.group(2))
            if sub_title in APPROVED_L1_SECTIONS or sub_title == "L1 标题地图" or _restricted_heading(sub_title):
                return True
    # Unclosed code fences may swallow later sections; never guess their extent.
    return active_fence is not None


def run_read_user(
    root_str: str,
    *,
    section: str | None = None,
    requested_layout: str = "auto",
    legacy_only: bool = False,
) -> tuple[dict[str, object], int]:
    """Read approved L1 heading map or one exact approved L1 section from USER.md."""
    if is_unc_or_device_path(root_str):
        return _fail("UNC_PATH_REJECTED")
    if is_unsupported_windows_path_form(root_str):
        return _fail("UNSUPPORTED_PATH_FORM")
    if section is not None and (not isinstance(section, str) or not section.strip() or has_control_chars(section)):
        return _fail("INVALID_SECTION")

    layout_res = detect_layout(root_str, requested=requested_layout, legacy_only=legacy_only)
    if layout_res["status"] != PASS:
        status = str(layout_res["status"])
        return {
            "schema": 1,
            "status": status,
            "reason": str(layout_res["reason"]),
        }, exit_code_for(status)

    user_file = layout_res.get("user_file")
    if not isinstance(user_file, str) or not user_file:
        return _fail("USER_FILE_NOT_DECLARED")

    root, root_err = validate_safe_dir(root_str)
    if root_err is not None or root is None:
        return _fail(root_err or "INVALID_DIRECTORY")

    raw, _norm_rel, read_err = read_restricted_bytes(
        root,
        user_file,
        allowed_zones=frozenset({"personal"}),
        max_bytes=_MAX_USER_BYTES,
    )
    if read_err is not None or raw is None:
        return _fail(read_err or "UNREADABLE_FILE")

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _fail("UNREADABLE_FILE")

    l2_sections = _parse_level2_sections(text)
    maps = [(lines, restricted) for title, lines, restricted in l2_sections if title == "L1 标题地图"]
    if len(maps) != 1 or maps[0][1]:
        return _fail("USER_L1_MAP_INVALID")

    map_titles, map_err = _extract_map_titles(maps[0][0])
    if map_err is not None:
        return _fail(map_err)

    target_title = section.strip() if section is not None else None
    if target_title is not None and (target_title not in APPROVED_L1_SECTIONS or target_title not in map_titles):
        return _fail("SECTION_NOT_ALLOWED")

    declared_sections: dict[str, list[str]] = {}
    for title in map_titles:
        matches = [(lines, restricted) for heading, lines, restricted in l2_sections if heading == title]
        if not matches:
            return _fail("HEADING_NOT_FOUND")
        if len(matches) > 1:
            return _fail("DUPLICATE_HEADING")
        if matches[0][1]:
            return _fail("NESTED_SECTION_ESCALATION_REJECTED")
        declared_sections[title] = matches[0][0]

    allowed_in_file = sorted(declared_sections)
    if target_title is None:
        return {
            "schema": 1,
            "status": PASS,
            "reason": "OK",
            "layout": layout_res["layout"],
            "l1_map": allowed_in_file,
        }, exit_code_for(PASS)

    body_lines = declared_sections[target_title]
    if _has_nested_escalation(body_lines):
        return _fail("NESTED_SECTION_ESCALATION_REJECTED")

    return {
        "schema": 1,
        "status": PASS,
        "reason": "OK",
        "layout": layout_res["layout"],
        "section": target_title,
        "content": "\n".join(body_lines).strip() + "\n",
    }, exit_code_for(PASS)
