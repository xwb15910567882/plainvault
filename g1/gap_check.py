#!/usr/bin/env python3
"""G1 正式发布查漏（Python 3.12 标准库适配版，只读）。

本模块完全只读且无副作用：显式知识库根目录、显式日期、显式既有基线 JSON。
只检查已登记项目（AI-INDEX 中显式登记的项目入口）的现行版本链接与本机可信基线，
不遍历正式库、不扫描未知文件、不生成模型任务、不改项目、不自动归档、不写本机状态、
不运行其他脚本、不联网、不发送通知。

适配差异：
- 去掉按脚本位置自动寻找 Obsidian/Obsidian-Vault 根与 LOCALAPPDATA 状态写入；
  所有根目录、基线与日期由调用者显式提供；输出中给出 next_state，由调用方决定是否保存。
- 去掉 runpy 动态加载只读提名模块；改为模块内只读预检守卫，两端共享批准规则。
- 保留通用 `G1通用发布` 回执格式；特定项目一次性 `G1发布` 专用格式不移植。
- 保留旧基线保护：缺回执、来源不明、镜像冲突、文件族变化、锚点消失、项目移除或重新
  加入均不静默重置基线；成功基线更新只在报告 next_state 中体现。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from datetime import date
from pathlib import Path

if __package__:
    from .approval import approval_line
else:
    from approval import approval_line

V = re.compile(r"(?<![A-Za-z0-9])V\d+(?:\.\d+){1,5}(?!\d|\.\d)", re.I)
HEAD = re.compile(r"^(?:\*\*现行(?:接力|依据)(?:（[^*\r\n]{1,40}）)?｜|- \*\*现行依据\*\*[：:])")
LINK = re.compile(r"\[([^\]\r\n]+)\]\((?:<([^<>\r\n]+)>|([^()\r\n]+))\)")
PROJECT = r"\]\(<?{folder}/([^/\\<>()\r\n]+)/README\.md>?\)"
ID = re.compile(r"^Sentinel_[A-Za-z0-9_-]{6,100}$")
COMMUNITY_ID = re.compile(r"D-[0-9]{3,8}")
V2_ID = re.compile(r"^(?:Sentinel_[A-Za-z0-9_-]{6,100}|D-[0-9]{3,8})$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_READ = 2097152

_LAYOUT_CONFIG: dict[str, tuple[str, re.Pattern[str]]] = {
    "classic": ("10-项目", ID),
    "community": ("projects", COMMUNITY_ID),
    "legacy-public": ("projects", COMMUNITY_ID),
    "v2": ("02-Projects-项目", V2_ID),
}
_ALL_PROJECT_ROOTS = ("10-项目", "projects", "02-Projects-项目")


def _normalize_layout(layout: str) -> str:
    if not isinstance(layout, str):
        raise ValueError("未知项目布局")
    low = layout.strip().casefold()
    if low == "legacy":
        return "legacy-public"
    if low in _LAYOUT_CONFIG:
        return low
    raise ValueError("未知项目布局")


def _validate_vault_layout(v: Path, canon_layout: str, expected_folder: str, index_text: str) -> None:
    targets = {name.casefold() if os.name == "nt" else name: name for name in _ALL_PROJECT_ROOTS}
    found: list[str] = []
    try:
        with os.scandir(v) as it:
            for entry in it:
                key = entry.name.casefold() if os.name == "nt" else entry.name
                if key in targets:
                    try:
                        st = os.lstat(entry.path)
                    except OSError:
                        require(False, "VAULT_UNREADABLE: 无法读取项目根目录属性")
                    reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                    require(
                        stat.S_ISDIR(st.st_mode)
                        and not stat.S_ISLNK(st.st_mode)
                        and not (reparse_attr and ((getattr(st, "st_file_attributes", 0) or 0) & reparse_attr)),
                        "UNSAFE_LINK_DETECTED: 项目根目录存在重定向或非目录项",
                    )
                    found.append(entry.name)
    except OSError:
        raise ValueError("VAULT_UNREADABLE: 无法枚举知识库根目录") from None

    require(len(found) <= 1, "DUAL_PROJECT_ROOTS: 检测到新旧项目根并存，阻断检查")
    require(len(found) == 1, f"LAYOUT_ROOT_MISSING: 缺少指定布局的项目根目录 {expected_folder}")
    exp_key = expected_folder.casefold() if os.name == "nt" else expected_folder
    found_key = found[0].casefold() if os.name == "nt" else found[0]
    require(found_key == exp_key, f"LAYOUT_MISMATCH: 请求布局 {canon_layout} 需要 {expected_folder}，但检测到 {found[0]}")


def _parse_optional_title(line: str, pos: int) -> tuple[bool, int]:
    n = len(line)
    close = line.find(")", pos)
    fail_next = close + 1 if close != -1 else n
    if pos >= n:
        return False, fail_next
    opener = line[pos]
    if opener in ('"', "'"):
        closer = opener
    elif opener == "(":
        closer = ")"
    else:
        return False, fail_next
    k = pos + 1
    while k < n:
        ch = line[k]
        if ch == "\\":
            k += 2
            continue
        if opener == "(" and ch == "(":
            return False, fail_next
        if ch == closer:
            break
        k += 1
    if k >= n or line[k] != closer:
        return False, fail_next
    r = k + 1
    while r < n and line[r] in (" ", "\t"):
        r += 1
    if r < n and line[r] == ")":
        return True, r + 1
    end_close = line.find(")", r)
    return False, end_close + 1 if end_close != -1 else n


def _iter_index_links(line: str) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []
    n = len(line)
    i = 0
    while i < n:
        rb = line.find("](", i)
        if rb == -1:
            break
        if "[" not in line[i:rb]:
            i = rb + 2
            continue
        p = rb + 2
        while p < n and line[p] in (" ", "\t"):
            p += 1
        if p >= n:
            break
        if line[p] == "<":
            k = p + 1
            gt = -1
            while k < n:
                ch = line[k]
                if ch == "<":
                    break
                if ch == ">":
                    gt = k
                    break
                k += 1
            if gt == -1:
                end_i = line.find(")", p + 1)
                raw_dest = line[p + 1 : end_i if end_i != -1 else n].strip()
                out.append((raw_dest, True))
                i = end_i + 1 if end_i != -1 else n
                continue
            dest = line[p + 1 : gt].strip()
            after = gt + 1
        else:
            k = p
            depth = 0
            while k < n:
                ch = line[k]
                if ch in (" ", "\t"):
                    break
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    if depth == 0:
                        break
                    depth -= 1
                k += 1
            if depth != 0:
                end_i = line.find(")", p)
                raw_dest = line[p : end_i if end_i != -1 else n].strip()
                out.append((raw_dest, True))
                i = end_i + 1 if end_i != -1 else n
                continue
            dest = line[p:k]
            after = k
        q = after
        while q < n and line[q] in (" ", "\t"):
            q += 1
        if q < n and line[q] == ")":
            out.append((dest, False))
            i = q + 1
        elif q < n and q > after:
            ok_title, next_i = _parse_optional_title(line, q)
            out.append((dest, not ok_title))
            i = next_i
        else:
            close = line.find(")", q)
            out.append((dest, True))
            i = close + 1 if close != -1 else n
    return out


def parse_registered_projects(index_text: str, expected_folder: str) -> list[str]:
    """Single normalized non-fence Markdown link pass for layout validation and split project extraction."""
    targets = {name.casefold() if os.name == "nt" else name: name for name in _ALL_PROJECT_ROOTS}
    exp_key = expected_folder.casefold() if os.name == "nt" else expected_folder
    names: list[str] = []
    seen: set[str] = set()
    fence = ""
    for raw_line in index_text.splitlines():
        stripped = raw_line.strip()
        if fence:
            if re.fullmatch(re.escape(fence[0]) + "{" + str(len(fence)) + r",}[ \t]*", stripped):
                fence = ""
            continue
        m_fence = re.match(r"^(`{3,}|~{3,})(.*)$", stripped)
        if m_fence:
            marker, info = m_fence.group(1), m_fence.group(2)
            if marker[0] != "`" or "`" not in info:
                fence = marker
                continue
        for raw_t, malformed in _iter_index_links(raw_line):
            cleaned = raw_t.split("#", 1)[0].split("?", 1)[0].strip().replace("%20", " ")
            if not cleaned or cleaned.startswith("#"):
                continue
            low_t = cleaned.casefold()
            if low_t.startswith(("http:", "https:", "mailto:")):
                continue
            while cleaned.startswith("./"):
                cleaned = cleaned[2:]
            if "/" not in cleaned:
                continue
            raw_parts = cleaned.split("/")
            parts = [seg for seg in raw_parts if seg != "."]
            if not parts:
                continue
            seg0 = parts[0]
            seg0_key = seg0.casefold() if os.name == "nt" else seg0
            if seg0_key in targets and seg0_key != exp_key:
                require(False, f"INDEX_LAYOUT_MISMATCH: AI-INDEX.md 指向非当前布局目录 {seg0}")
            if seg0_key == exp_key:
                if (
                    not malformed
                    and len(parts) == 3
                    and parts[2] == "README.md"
                    and parts[1]
                    and '"' not in cleaned
                    and "'" not in cleaned
                ):
                    if parts[1] not in seen:
                        seen.add(parts[1])
                        names.append(parts[1])
                elif malformed or "readme.md" in parts[-1].casefold() or '"' in cleaned or "'" in cleaned:
                    require(False, "INDEX_PROJECT_LINK_UNRECOGNIZED: AI-INDEX.md 包含无法可靠解析的项目入口链接")
    return names


def parse_iso_date(value: object) -> date:
    if not isinstance(value, str) or not DATE_RE.fullmatch(value):
        raise ValueError("日期格式必须为 YYYY-MM-DD")
    return date.fromisoformat(value)


def require(b: object, msg: str) -> None:
    if not b:
        raise ValueError(msg)


def safe(root: Path, path: object) -> Path:
    require(
        isinstance(path, str)
        and not path.startswith("/")
        and not any(x in path for x in ("\\", ":", "?", "#", "%", "\0")),
        "路径不明确",
    )
    require(all(x not in ("", ".", "..") for x in path.split("/")), "相对路径越界")
    p = root.joinpath(*path.split("/"))
    require(p.is_relative_to(root) and p.resolve(strict=True) == p, "对象不存在或路径重定向")
    return p


def read(p: Path, limit: int = MAX_READ, head: bool = False) -> str:
    require(p.resolve(strict=True) == p, "路径重定向")
    require(
        not any(
            getattr(x.lstat(), "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            for x in (p, *p.parents)
        ),
        "重解析点",
    )
    a = p.lstat()
    require(stat.S_ISREG(a.st_mode) and a.st_nlink == 1, "非普通独立文件")
    require(head or a.st_size <= limit, "入口超出约定大小")
    with p.open("rb") as f:
        b = os.fstat(f.fileno())
        raw = f.read(limit + 1)
        c = os.fstat(f.fileno())
    require(
        os.path.samestat(a, b)
        and b.st_mtime_ns == c.st_mtime_ns
        and (head or len(raw) == b.st_size),
        "读取期间发生变化",
    )
    if head and len(raw) > limit:
        raw = raw[:limit].rsplit(b"\n", 1)[0]
    return raw.decode("utf-8-sig")


def key(path: str) -> tuple[str, str]:
    p = Path(path)
    m = list(V.finditer(p.name))
    require(len(m) == 1, "版本文件名不明确")
    return str(p.parent).replace("\\", "/") + "/" + V.sub("{version}", p.name), m[0].group()


def meta(s: str) -> str | None:
    x = re.findall(r"(?m)^current_spec:\s*([vV]\d+(?:\.\d+){1,5})\s*$", s)
    require(len(x) <= 1, "版本字段不唯一")
    return x[0] if x else None


def snapshot(root: Path) -> dict | None:
    cur = read(safe(root, "CURRENT.md"))
    readme = read(safe(root, "README.md"))
    rows = [line for line in cur.splitlines() if HEAD.match(line)]
    if not rows:
        return None
    require(len(rows) == 1, "现行依据行不唯一")
    row = rows[0]
    links = [(label, a or b) for label, a, b in LINK.findall(row)]
    versions: dict[str, dict] = {}
    records: list[str] = []
    m1, m2 = meta(cur), meta(readme)
    require(not (m1 and m2 and m1 != m2), "MIRROR_CONFLICT: CURRENT 与 README 版本字段不一致")
    for label, path in links:
        # 历史整改回读链接不是现行版本入口，跳过。
        if re.fullmatch(r"整改回读 V\d+(?:\.\d+){1,5}", label):
            continue
        if "#" in path or not path.endswith(".md"):
            continue
        if path == "DECISIONS.md" or re.fullmatch(
            r"04-阶段性决策记录-V\d+(?:\.\d+){1,5}\.md", path
        ):
            records.append(path)
        if not V.search(Path(path).name):
            continue
        fam, ver = key(path)
        require(fam not in versions, "同族现行版本不唯一")
        target = safe(root, path)
        h = read(target, limit=8192, head=True)
        require(
            [l.strip() for l in h.splitlines()[:20] if l.strip().startswith("version:")] == ["version: " + ver],
            "文档内部版本或格式未核：" + path,
        )
        versions[fam] = {"file": path, "version": ver}
    if not versions:
        return None
    if m1 or m2:
        require(
            (m1 or m2) in [x["version"] for x in versions.values()],
            "MIRROR_CONFLICT: 现行链接与版本字段不一致",
        )
    # 只认指定现行行链接的稳定批准记录，不向历史版本漫游。
    require(len(records) <= 1, "批准入口不唯一")
    if records and (m1 or m2):
        decision_meta = meta(read(safe(root, records[0])))
        require(
            not decision_meta or decision_meta == (m1 or m2),
            "MIRROR_CONFLICT: 决策入口版本字段不同步",
        )
    return {"versions": versions, "record": records[0] if records else None}


def receipt_index(lines):
    outgoing, incoming = {}, {}
    section = []
    for position, line in enumerate(lines):
        t = line.strip()
        if t.startswith("## "):
            section = []
        if not t.startswith("- G1通用发布｜"):
            section.append(t)
            continue
        parts = t.split("｜")
        if len(parts) < 5:
            continue
        _, bid, dt, target, source = parts[:5]
        complete = len(parts) >= 6 and parts[5] == "完整接替"
        proof = approval_line(section, bid, source, target) if complete else None
        if proof and approval_line(lines, bid, source, target) != proof:
            proof = None
        outgoing.setdefault(source, []).append((target, bid, dt, proof, t, position))
        incoming[target] = incoming.get(target, 0) + 1
    return outgoing, incoming


def receipt_chain(root, record, old, new, today, approval_id):
    if not record:
        return []
    outgoing, incoming = receipt_index(read(safe(root, record)).splitlines())
    chain, batches = [], set()
    family, version = key(old)
    cursor = old
    last = date.min
    previous_position = -1
    while cursor != new:
        edges = outgoing.get(cursor, [])
        if not edges:
            return []
        require(len(edges) == 1, "接替分叉或重复")
        target, bid, dt, proof, receipt, position = edges[0]
        require(position > previous_position, "回执逆序")
        previous_position = position
        require(incoming[target] == 1, "前版不唯一")
        require(approval_id.fullmatch(bid) and proof, "批准证据不足")
        require(bid not in batches, "同批重复接替")
        batches.add(bid)
        effective = parse_iso_date(dt)
        require(last <= effective <= today, "生效日逆序或未来")
        target_family, next_version = key(target)
        require(family == target_family and _version_key(version) < _version_key(next_version),
                "版本逆序或跨族")
        header = read(safe(root, cursor), limit=8192, head=True)
        require([x.strip() for x in header.splitlines()[:20] if x.strip().startswith("version:")]
                == ["version: " + version], "前版原件身份未核")
        # 记录自身换版时，中间版必须独立证明它生效时的那一步。
        if new == record and target != record:
            archived, counts = receipt_index(read(safe(root, target)).splitlines())
            matches = archived.get(cursor, [])
            require(len(matches) == 1 and counts.get(target) == 1,
                    "历史批准记录缺回执或接替不唯一")
            _, _, _, original_proof, original_receipt, _ = matches[0]
            require((original_receipt, original_proof) == (receipt, proof),
                    "历史回执或批准证明与现行记录不一致")
        chain.append((cursor, target, version, next_version, bid, dt))
        cursor, version, last = target, next_version, effective
    require(new not in outgoing, "现行指针后仍有接替记录")
    return chain


def _version_key(v: object) -> tuple[int, ...]:
    require(isinstance(v, str) and bool(V.fullmatch(v)), "版本格式不明")
    return tuple(int(x) for x in v[1:].split("."))


def readonly_guard(event: dict, today: date) -> dict:
    """模块内只读预检守卫：确认本次直接接替事件证据齐全且不可移出。"""
    require(isinstance(event, dict) and event.get("readback") is True, "只读预检要求回读标记")
    entries = event.get("versions")
    require(
        isinstance(entries, list)
        and len(entries) == 2
        and all(isinstance(x, dict) for x in entries),
        "只读预检版本链不完整",
    )
    new, old = entries
    require(event.get("entry_evidence") and event.get("approval_evidence"), "缺现行入口或批准证据")
    require(new.get("version") == event.get("active"), "现行版与版本链不一致")
    require(
        new.get("formal") is True
        and new.get("full_replacement") is True
        and new.get("batch_final") is True,
        "新版未确认完整接替",
    )
    require(new.get("predecessor") == old.get("version"), "直接前版不一致")
    require(_version_key(new.get("version")) > _version_key(old.get("version")), "版本顺序冲突")
    require(old.get("identity_verified") is True, "旧原件身份未核")
    require(
        all(
            isinstance(new.get(k), str) and new.get(k, "").strip()
            for k in ("release_evidence", "release_batch", "batch_evidence")
        ),
        "缺发布批次证据",
    )
    require(
        DATE_RE.fullmatch(str(new.get("effective_on", "")))
        and date.fromisoformat(new["effective_on"]) <= today,
        "生效日期不明或尚未到达",
    )
    return {"只读": True, "可移出": False, "状态": "已确认只读预检"}


def issue_key(x: object) -> str:
    return json.dumps(x, ensure_ascii=True, sort_keys=True)


def inspect(
    v: Path,
    previous: dict | None,
    *,
    init: bool = False,
    enroll: str | None = None,
    today: date,
    layout: str = "classic",
):
    v = Path(v).resolve(strict=True)
    require(v.is_dir(), "知识库根目录不存在")
    canon_layout = _normalize_layout(layout)
    folder, approval_id = _LAYOUT_CONFIG[canon_layout]
    read(v / "AI-POLICY.md")
    index = read(v / "AI-INDEX.md")
    _validate_vault_layout(v, canon_layout, folder, index)
    names = parse_registered_projects(index, folder)
    require(len(names) <= 64, "登记项目过多，定向范围待核")
    if init:
        require(previous is None, "已有基线，不重新初始化覆盖")
    else:
        require(
            isinstance(previous, dict)
            and previous.get("schema") == 2
            and isinstance(previous.get("trusted"), dict),
            "缺可信本机基线，先按明确授权初始化",
        )
    require(init or _normalize_layout(previous.get("layout", "classic")) == canon_layout, "基线布局不匹配")
    trusted: dict = {} if init else json.loads(json.dumps(previous["trusted"]))
    old_alerts = set() if init else set(previous.get("alerts", []))
    known: set[str] = set() if init else set(previous.get("known", []))
    require(init or isinstance(previous.get("known"), list), "缺本机项目范围，不能自动重置")
    require(
        enroll is None
        or (not init and enroll in names and enroll not in trusted),
        "仅允许对已登记、尚无可信基线的项目显式补接入",
    )
    enrolled: list[str] = []
    issues: list[dict] = []
    changes: list[dict] = []
    unsupported: list[str] = []
    covered: list[str] = []
    for name in names:
        try:
            root = safe(v, folder + "/" + name + "/CURRENT.md").parent
            cur = snapshot(root)
            if cur is None:
                if name in trusted:
                    issues.append(
                        {
                            "project": name,
                            "kind": "ANCHOR_LOST",
                            "detail": "既有现行入口消失，不重置",
                        }
                    )
                else:
                    unsupported.append(name)
                    known.add(name)
                if name == enroll:
                    issues.append(
                        {
                            "project": name,
                            "kind": "NEW_SCOPE",
                            "detail": "固定文件名或入口不识别，不能强行初始化",
                        }
                    )
                continue
            covered.append(name)
        except (ValueError, OSError, UnicodeError) as exc:
            msg = str(exc)
            issues.append(
                {
                    "project": name,
                    "kind": "MIRROR_CONFLICT" if "MIRROR_CONFLICT" in msg else "SOURCE_UNVERIFIED",
                    "detail": msg,
                }
            )
            continue
        if init:
            trusted[name] = cur
            known.add(name)
            continue
        if name not in trusted:
            if name in known and name != enroll:
                issues.append(
                    {
                        "project": name,
                        "kind": "NEW_SCOPE",
                        "detail": "曾非适用项目现在有版本入口，需明确补接入，不假定历史",
                    }
                )
                continue
            try:
                require(cur["record"] is not None, "新项目没有明确批准记录入口")
                read(safe(root, cur["record"]))
            except (ValueError, OSError, UnicodeError) as exc:
                issues.append({"project": name, "kind": "NEW_SCOPE", "detail": str(exc)})
                continue
            trusted[name] = cur
            known.add(name)
            enrolled.append(name)
            continue
        prev = trusted[name]
        oldmap, newmap = prev["versions"], cur["versions"]
        if set(oldmap) != set(newmap):
            issues.append(
                {
                    "project": name,
                    "kind": "FAMILY_SCOPE_CHANGED",
                    "detail": "文件族新增/移除或改名，保持旧基线，人工确认范围",
                }
            )
            continue
        local_issues: list[dict] = []
        local_changes: list[dict] = []
        for fam, o in oldmap.items():
            n = newmap[fam]
            if o == n:
                continue
            try:
                old, new = o["file"], n["file"]
                safe(root, old)
                safe(root, new)
                evidence = receipt_chain(root, cur["record"], old, new, today, approval_id)
                if not evidence:
                    local_issues.append(
                        {
                            "project": name,
                            "kind": "MISSING_RECEIPT",
                            "old": old,
                            "new": new,
                            "detail": "未核到完整接替链及同节批准；不更新基线",
                        }
                    )
                    continue
                for old, new, ov, nv, bid, dt in evidence:
                    event = {
                        "project": name,
                        "family": fam,
                        "active": nv,
                        "entry_evidence": "CURRENT 唯一现行依据行",
                        "approval_evidence": cur["record"] + " " + bid,
                        "readback": True,
                        "versions": [
                            {
                                "version": nv,
                                "predecessor": ov,
                                "formal": True,
                                "full_replacement": True,
                                "effective_on": dt,
                                "release_evidence": cur["record"],
                                "release_batch": bid,
                                "batch_evidence": cur["record"] + " " + bid,
                                "batch_final": True,
                            },
                            {
                                "version": ov,
                                "identity_verified": True,
                                "hard_keep": None,
                                "rollback_open": None,
                                "reference_reviewed": False,
                                "references": [],
                            },
                        ],
                    }
                    guard = readonly_guard(event, today)
                    require(guard.get("可移出") is False, "G1 未确认只读")
                    local_changes.append(
                        {"project": name, "old": old, "new": new, "G1": guard}
                    )
            except (ValueError, OSError, UnicodeError) as exc:
                local_issues.append(
                    {"project": name, "kind": "CHANGE_UNVERIFIED", "detail": str(exc)}
                )
        if local_issues:
            issues.extend(local_issues)
        else:
            trusted[name] = cur
            changes.extend(local_changes)
    if not init:
        for name in set(trusted) - set(names):
            issues.append(
                {
                    "project": name,
                    "kind": "PROJECT_NOT_REGISTERED",
                    "detail": "原项目登记不见，保持旧基线",
                }
            )
    alert_keys = sorted(set(issue_key(i) for i in issues))
    state = {
        "schema": 2,
        "trusted": trusted,
        "known": sorted(known),
        "alerts": alert_keys,
    }
    if canon_layout != "classic":
        state["layout"] = canon_layout
    report = {
        "status": "BASELINE" if init else ("WARN" if issues else "CHECKED"),
        "covered": covered,
        "unsupported": unsupported,
        "enrolled": enrolled,
        "issues": issues,
        "new_alert": bool(set(alert_keys) - old_alerts),
        "changes": changes,
        "read_only_vault": True,
        "state_written": False,
        "no_model": True,
        "boundary": "仅认可显式 CURRENT 版本入口及逐级批准链；未核、改名、固定名不自动处理；无移出权限；未变问题仍保留显示；本模块不写状态文件。",
        "next_state": state,
    }
    return report


def load_baseline(path: Path) -> dict:
    exact = path.resolve(strict=True)
    require(exact.is_file(), "基线路径不可核")
    require(exact.stat().st_size <= MAX_READ, "基线文件过大")
    return json.loads(exact.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("--root", required=True, type=Path, help="显式知识库根目录（含 AI-POLICY.md、AI-INDEX.md）")
    a.add_argument("--today", required=True, help="显式复核日 YYYY-MM-DD（自然日，由调用者给出）")
    a.add_argument("--baseline", type=Path, help="既有本机基线 JSON；非 --init/--probe 时必填")
    a.add_argument("--init", action="store_true", help="只读建立首次候选基线（不写文件）")
    a.add_argument("--probe", action="store_true", help="只读查看覆盖范围，不要求基线")
    a.add_argument("--enroll", help="显式补接入曾不适用但现在有可信现行版本的已登记项目")
    a.add_argument("--layout", choices=("classic", "community", "legacy", "legacy-public", "v2"), default="classic")
    z = a.parse_args(argv)
    try:
        require(sum((z.init, z.probe, bool(z.enroll))) <= 1, "选项互斥")
        today = parse_iso_date(z.today)
        v = z.root.resolve(strict=True)
        if z.probe:
            out = inspect(v, None, layout=z.layout, init=True, enroll=None, today=today)
            out["status"] = "PROBE_ONLY"
        elif z.init:
            require(z.baseline is None, "--init 不接受已有基线")
            out = inspect(v, None, layout=z.layout, init=True, enroll=None, today=today)
        else:
            require(z.baseline is not None, "需要显式 --baseline 或 --init/--probe")
            prev = load_baseline(z.baseline)
            out = inspect(v, prev, layout=z.layout, init=False, enroll=z.enroll, today=today)
    except (KeyError, ValueError, OSError, UnicodeError) as exc:
        print(json.dumps({"status": "STOP", "reason": str(exc), "read_only_vault": True}, ensure_ascii=True))
        return 2
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 1 if out["issues"] else 0


if __name__ == "__main__":
    sys.exit(main())
