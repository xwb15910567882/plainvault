#!/usr/bin/env python3
"""G1 通用正式换版预检与事务启用（Python 3.12 标准库适配版）。

默认只读预检：显式项目根目录 + 显式请求 JSON + 显式日期，输出检查计划，绝不写文件。
只有同时满足以下“完整证据”条件时才提供 --apply 安全启用路径：
- 显式项目根目录（不自动查找 Vault、不读取环境变量、不扫描其他目录）；
- 显式批准编号、批准原句、批准记录文件；原句唯一且明确批准、无否定措辞；
- 每个文件族均为同目录、同族、已存在的新旧独立 Markdown 文件，新版号更高且内部版本头一致；
- 显式入口锚点（CURRENT/README 必须作为真实现行链接命中每个文件族，元数据仅限 current_spec）；
- 显式预期 SHA-256 指纹覆盖全部将被修改/读取的文件，校验期间源文件变化即停；
- --apply 必须显式提供位于项目之外的库外备份目录；先备份并回读，再暂存并回读；
- 批准记录先写、CURRENT 最后写；任何一步失败按本次已写字节事务回退并回读；
- 不移动、不删除、不改历史文件、不执行移出、不联网、不使用模型。

适配差异：
- 去掉按脚本位置寻找唯一 Vault 与 AI-POLICY/AI-INDEX 依赖，改为显式项目根目录；
- 批准记录仍限定既有入口文件，不另造台账；
- 去掉 runpy 动态加载提名脚本，改为模块内只读预检守卫；
- 日期由调用者 --today 显式提供，便于审计与可重复测试。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import uuid
from datetime import date
from pathlib import Path

if __package__:
    from .approval import approved
else:
    from approval import approved

ENTRY = {"CURRENT.md", "README.md", "DECISIONS.md", "06-任务与成果索引.md", "RESOURCE_INDEX.md"}
APPROVAL_ID = re.compile(r"^Sentinel_[A-Za-z0-9_-]{6,100}$")
VERS = re.compile(r"(?<![A-Za-z0-9])V\d+(?:\.\d+){1,5}(?!\d|\.\d)", re.I)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_DOC = 2097152
MAX_REQUEST = 1048576


def digest(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def check(cond: object, why: str) -> None:
    if not cond:
        raise ValueError(why)


def parse_iso_date(value: object) -> date:
    check(isinstance(value, str) and DATE_RE.fullmatch(value), "日期格式必须为 YYYY-MM-DD")
    return date.fromisoformat(value)


def regular(p: Path) -> bytes:
    check(p.resolve(strict=True) == p, "路径重定向")
    check(
        not any(
            getattr(x.lstat(), "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            for x in (p, *p.parents)
        ),
        "重解析点",
    )
    a = p.lstat()
    check(
        stat.S_ISREG(a.st_mode) and a.st_nlink == 1 and a.st_size <= MAX_DOC,
        "非普通文档/硬链接/文件过大",
    )
    with p.open("rb") as f:
        b = os.fstat(f.fileno())
        raw = f.read(MAX_DOC + 1)
        c = os.fstat(f.fileno())
    check(
        os.path.samestat(a, b) and len(raw) == b.st_size and c.st_mtime_ns == b.st_mtime_ns,
        "读取期间变化",
    )
    return raw


def rel(root: Path, s: object) -> Path:
    check(
        isinstance(s, str)
        and s.endswith(".md")
        and not any(x in s for x in ("\\", ":", "\0", "#", "?", "%")),
        "只接受项目相对 Markdown 路径",
    )
    check(not s.startswith("/") and all(x not in ("", ".", "..") for x in s.split("/")), "路径越界")
    p = root.joinpath(*s.split("/"))
    try:
        resolved = p.resolve(strict=True)
    except OSError:
        raise ValueError("路径不存在或不可解析：" + s) from None
    check(p.is_relative_to(root) and resolved == p, "路径不在项目内/重定向")
    return p


def txt(raw: bytes) -> str:
    return raw.decode("utf-8-sig")


def enc(s: str, raw: bytes) -> bytes:
    return (b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b"") + s.encode("utf-8")


def version_name(path: Path, ver: str) -> str:
    matches = list(VERS.finditer(path.name))
    check(len(matches) == 1 and matches[0].group() == ver, "文件名和版本不一致或存在歧义")
    return VERS.sub("{version}", path.name)


def version_tuple(s: object) -> tuple[int, ...]:
    check(isinstance(s, str) and bool(VERS.fullmatch(s)), "版本格式不明")
    return tuple(map(int, s[1:].split(".")))


def match_line(text: str, before: object, after: str) -> str:
    check(
        isinstance(before, str) and bool(before) and "\r" not in before and "\n" not in before,
        "锚点不是单行",
    )
    rows = text.splitlines(keepends=True)
    idx = [i for i, line in enumerate(rows) if line.rstrip("\r\n") == before]
    check(len(idx) == 1, "指定现行锚点缺失、重复或变化")
    j = idx[0]
    end = rows[j][len(before):]
    rows[j] = after + end
    return "".join(rows)


def change_anchor(before: str, kind: str, old: str, new: str, ov: str, nv: str) -> str:
    if kind == "metadata":
        check(before == "current_spec: " + ov, "只允许明确版本字段")
        return "current_spec: " + nv
    check(kind == "link", "不认识的入口格式")
    rg = re.compile(r"\[([^\]\r\n]+)\]\((<)?" + re.escape(old) + r"(?(2)>)\)")
    matches = list(rg.finditer(before))
    check(len(matches) == 1, "指定旧版链接不唯一或缺失")
    m = matches[0]
    label = m.group(1)
    # 只替换指定链接及该链接标签中的版本号，保留同一行其他正文。
    label = re.sub(r"(?<![A-Za-z0-9])" + re.escape(ov) + r"(?!\d|\.\d)", nv, label)
    target = "<" + new + ">" if m.group(2) else new
    return before[: m.start()] + "[" + label + "](" + target + ")" + before[m.end():]


def readonly_preview(event: dict, today: date) -> dict:
    """模块内只读预检守卫；永不授权移出或归档。"""
    check(isinstance(event, dict) and event.get("readback") is True, "G1 只读预检缺回读标记")
    check(
        isinstance(event.get("entry_evidence"), str)
        and event["entry_evidence"].strip()
        and isinstance(event.get("approval_evidence"), str)
        and event["approval_evidence"].strip(),
        "G1 只读预检缺现行入口或批准证据",
    )
    entries = event.get("versions")
    check(
        isinstance(entries, list)
        and len(entries) == 2
        and all(isinstance(x, dict) for x in entries),
        "G1 只读预检版本链不完整",
    )
    new, old = entries
    check(new.get("version") == event.get("active"), "G1 现行版不一致")
    check(
        new.get("formal") is True
        and new.get("full_replacement") is True
        and new.get("batch_final") is True,
        "G1 新版未确认完整接替",
    )
    check(old.get("version") == new.get("predecessor"), "G1 直接前版不一致")
    check(version_tuple(new.get("version")) > version_tuple(old.get("version")), "G1 版本顺序冲突")
    check(old.get("identity_verified") is True, "G1 旧原件身份未核")
    check(
        all(
            isinstance(new.get(k), str) and new.get(k, "").strip()
            for k in ("release_evidence", "release_batch", "batch_evidence")
        ),
        "G1 缺发布批次证据",
    )
    try:
        effective = date.fromisoformat(str(new.get("effective_on", "")))
    except ValueError:
        raise ValueError("G1 生效日期不明") from None
    check(effective <= today, "G1 生效日期尚未到达")
    return {"只读": True, "可移出": False, "状态": "预检只读"}


def publish(
    root: Path | str,
    p: object,
    apply: bool = False,
    backup_root: Path | str | None = None,
    today: date | None = None,
) -> dict:
    check(isinstance(today, date), "today must be a date")
    root = Path(root).resolve(strict=True)
    check(root.is_dir(), "项目根目录不明")
    check(type(p) is dict, "请求必须是 JSON 对象")
    raw_layout = p.get("layout", "classic")
    check(isinstance(raw_layout, str), "未知项目布局")
    layout = "legacy-public" if raw_layout.strip().casefold() == "legacy" else raw_layout.strip().casefold()
    check(layout in ("classic", "community", "legacy-public", "v2"), "未知项目布局")
    strict_entry = layout in ("community", "legacy-public", "v2")
    if layout in ("community", "legacy-public"):
        approval_pattern = re.compile(r"D-[0-9]{3,8}")
    elif layout == "v2":
        approval_pattern = re.compile(r"^(?:Sentinel_[A-Za-z0-9_-]{6,100}|D-[0-9]{3,8})$")
    else:
        approval_pattern = APPROVAL_ID
    approval = p.get("approval_id")
    aline = p.get("approval_line")
    af = p.get("approval_file")
    check(isinstance(approval, str) and bool(approval_pattern.fullmatch(approval)), "批准编号格式不明")
    check(
        isinstance(aline, str)
        and "\r" not in aline
        and "\n" not in aline,
        "需要已核真实批准原文对应记录",
    )
    check(
        isinstance(af, str)
        and (
            af in ("DECISIONS.md", "README.md", "06-任务与成果索引.md")
            or bool(re.fullmatch(r"04-阶段性决策记录-V\d+(?:\.\d+){1,5}\.md", af))
        ),
        "批准回执格式未适配；不另造台账",
    )
    frozen: dict[str, bytes] = {}
    paths: dict[str, Path] = {}
    expected = p.get("expected")
    check(isinstance(expected, dict), "缺预期指纹")

    def read(s: str) -> bytes:
        path = rel(root, s)
        raw = regular(path)
        check(expected.get(s) == digest(raw), "文件指纹变化或没有预期值：" + s)
        if s in frozen:
            check(frozen[s] == raw, "核验期间变化：" + s)
        frozen[s] = raw
        paths[s] = path
        return raw

    check(not strict_entry or af == "DECISIONS.md", "社区/V2模板仅使用决策入口")
    original = read(af)
    approval_text = txt(original)
    check(approval_text.splitlines().count(aline) == 1, "批准记录不唯一或缺失")
    check(
        not any(line.startswith("- G1通用发布｜" + approval + "｜") for line in approval_text.splitlines()),
        "本批已登记或中途状态待查，不重复发布",
    )
    changes = p.get("changes")
    anchors = p.get("anchors")
    check(
        isinstance(changes, list)
        and 1 <= len(changes) <= 8
        and isinstance(anchors, list)
        and 1 <= len(anchors) <= 24,
        "文件族/入口范围不明确",
    )
    pairs: list[tuple[str, str, str, str]] = []
    all_docpaths: set[str] = set()
    for x in changes:
        check(isinstance(x, dict), "变更项格式不明")
        old, new, ov, nv = (x.get(k) for k in ("old", "new", "old_version", "new_version"))
        check(version_tuple(nv) > version_tuple(ov), "新版必须高于直接前版")
        a, b = rel(root, old), rel(root, new)
        check(
            a != b and a.parent == b.parent and version_name(a, ov) == version_name(b, nv),
            "非同族独立新版（含稳定文件名/移位/改名）；停在人工核对",
        )
        check(old not in all_docpaths and new not in all_docpaths, "文件族重复")
        check(approved([aline], approval, old, new) and approved(approval_text.splitlines(), approval, old, new), "批准记录未明确本次完整接替文件")
        for path, ver in ((old, ov), (new, nv)):
            raw = read(path)
            check(
                [line.strip() for line in txt(raw).splitlines()[:20] if line.strip().startswith("version:")] == ["version: " + ver],
                "正式文档内部版本字段不一致",
            )
        all_docpaths.update((old, new))
        pairs.append((old, new, ov, nv))
    payload: dict[str, str] = {}
    chosen: set[int] = set()
    used_links: set[int] = set()
    seen: set[tuple[str, str]] = set()
    for a in anchors:
        check(isinstance(a, dict), "入口项格式不明")
        f, kind, idx, before = (a.get(k) for k in ("file", "kind", "family", "before"))
        check(
            f in ({"CURRENT.md", "README.md", "DECISIONS.md"} if strict_entry else ENTRY)
            and f not in all_docpaths
            and isinstance(idx, int)
            and not isinstance(idx, bool)
            and 0 <= idx < len(pairs),
            "入口或文件族不明确",
        )
        check((f, before) not in seen, "入口锚点重复")
        seen.add((f, before))
        raw = read(f)
        s = payload.get(f, txt(raw))
        after = change_anchor(before, kind, *pairs[idx])
        payload[f] = match_line(s, before, after)
        if kind == "link":
            used_links.add(idx)
        if kind == "link" and f in ("CURRENT.md", "README.md"):
            chosen.add(idx)
    check(
        chosen == set(range(len(pairs))) and used_links == chosen,
        "每个文件族都需要真实的现行CURRENT/README链接；不从文件头猜",
    )
    # 不改批准原句或历史其他部分；仅在既有批准记录追加一次本批回执。
    ap = payload.get(af, approval_text)
    check(ap.splitlines().count(aline) == 1, "批准原句不得被更改")
    lines = [
        f"- G1通用发布｜{approval}｜{today.isoformat()}｜{new}｜{old}｜完整接替｜仅现行入口回读一致时生效"
        for old, new, ov, nv in pairs
    ]
    rows = ap.splitlines(keepends=True)
    index = ap.splitlines().index(aline)
    end = rows[index][len(aline):] or "\n"
    rows[index] = end.join([aline, *lines]) + end
    payload[af] = "".join(rows)
    preview: list[dict] = []
    for old, new, ov, nv in pairs:
        event = {
            "project": p.get("project", root.name),
            "family": new,
            "active": nv,
            "entry_evidence": "已指定并检查唯一现行入口",
            "approval_evidence": af + " " + approval,
            "readback": True,
            "versions": [
                {
                    "version": nv,
                    "predecessor": ov,
                    "formal": True,
                    "full_replacement": True,
                    "effective_on": today.isoformat(),
                    "release_evidence": af,
                    "release_batch": approval,
                    "batch_evidence": af + " " + approval,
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
        x = readonly_preview(event, today)
        check(type(x) is dict and x.get("可移出") is False, "G1只读安全预览异常")
        preview.append(x)
    check(
        all(regular(paths[k]) == raw for k, raw in frozen.items()),
        "检查中源文件改变",
    )
    plan = {
        "status": "CHECKED",
        "files": list(payload),
        "G1_preview": preview,
        "warning": "执行人须已核批准、受影响的所有入口与原位保留；未知结构拒绝，不做全库扫描或移出；预检不等于正式生效",
    }
    if not apply:
        return plan

    check(backup_root is not None, "启用需要显式的库外备份目录")
    raw_backup = Path(backup_root)
    br = raw_backup.resolve(strict=True)
    check(br == raw_backup.absolute(), "备份路径必须为已存在目录的规范路径且不可为别名")
    check(br.is_dir(), "库外备份位置无效")
    check(not br.is_relative_to(root) and not root.is_relative_to(br), "备份目录必须位于项目根目录之外")
    safe_dir = br / "G1-通用发布"
    safe_dir.mkdir(exist_ok=True)
    check(safe_dir.resolve(strict=True) == safe_dir, "备份路径重定向")
    lock = safe_dir / "正在发布.lock"
    with lock.open("xb") as f:
        f.write(approval.encode("ascii"))
    stages: dict[str, Path] = {}
    done: list[str] = []
    new_bytes = {s: enc(t, frozen[s]) for s, t in payload.items()}
    saved = safe_dir / (today.isoformat() + "-" + uuid.uuid4().hex)
    try:
        saved.mkdir()
        for i, s in enumerate(payload):
            bkp = saved / (str(i) + "-" + paths[s].name)
            bkp.write_bytes(frozen[s])
            check(bkp.read_bytes() == frozen[s], "备份回读失败")
            tmp = paths[s].parent / (".g1-release-" + uuid.uuid4().hex + ".tmp")
            with tmp.open("xb") as f:
                f.write(new_bytes[s])
                f.flush()
                os.fsync(f.fileno())
            check(regular(tmp) == new_bytes[s], "暂存回读失败")
            stages[s] = tmp
        # 批准记录先写、CURRENT 最后写；绝不静默解决并发写入者。
        order = sorted(payload, key=lambda s: 0 if s == af else 2 if s == "CURRENT.md" else 1)
        try:
            for s in order:
                check(
                    all(
                        regular(paths[k]) == (new_bytes[k] if k in done else raw)
                        for k, raw in frozen.items()
                    ),
                    "发布期间源或入口变化",
                )
                os.replace(stages[s], paths[s])
                done.append(s)
                check(regular(paths[s]) == new_bytes[s], "提交后入口回读不一致")
            check(
                all(
                    regular(paths[k]) == (new_bytes[k] if k in done else raw)
                    for k, raw in frozen.items()
                ),
                "发布后检查失败",
            )
        except BaseException:
            # 只回滚本次已写且仍等于本次写入字节的文件，不覆盖第三方更新。
            skipped_third_party: list[str] = []
            try:
                for s in reversed(done):
                    if regular(paths[s]) == new_bytes[s]:
                        tmp = paths[s].parent / (".g1-rollback-" + uuid.uuid4().hex + ".tmp")
                        try:
                            with tmp.open("xb") as f:
                                f.write(frozen[s])
                                f.flush()
                                os.fsync(f.fileno())
                            if regular(paths[s]) != new_bytes[s]:
                                skipped_third_party.append(s)
                                continue
                            os.replace(tmp, paths[s])
                            check(regular(paths[s]) == frozen[s], "回退回读失败，人工核对备份")
                        finally:
                            if tmp.exists():
                                tmp.unlink()
                    else:
                        skipped_third_party.append(s)
            except Exception as rollback_error:
                raise ValueError(
                    "回退失败：" + str(rollback_error) + "；人工核对备份"
                ) from rollback_error
            if skipped_third_party:
                raise ValueError(
                    "检测到第三方更新，未覆盖以下目标，列为人工恢复项："
                    + ", ".join(sorted(skipped_third_party))
                )
            raise
        return dict(
            plan,
            status="PUBLISHED",
            backup=str(saved),
            warning="本机回读通过；各设备接收另验；G1只读无移出许可",
        )
    finally:
        for tmp in stages.values():
            if tmp.exists():
                tmp.unlink()
        if lock.exists():
            lock.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path, help="显式项目根目录")
    parser.add_argument("--request", required=True, type=Path, help="显式请求 JSON 文件")
    parser.add_argument("--today", required=True, help="显式生效日 YYYY-MM-DD")
    parser.add_argument("--apply", action="store_true", help="具备完整证据时执行事务写入（默认只读预检）")
    parser.add_argument("--backup-root", type=Path, help="--apply 时必须显式提供的项目外备份目录")
    args = parser.parse_args(argv)
    try:
        today = parse_iso_date(args.today)
        check(not args.apply or args.backup_root is not None, "--apply 需要显式 --backup-root")
        req = args.request.absolute()
        check(req.is_file() and req.stat().st_size <= MAX_REQUEST, "请求文件不存在或过大")
        p = json.loads(regular(req).decode("utf-8-sig"))
        result = publish(
            args.root, p, apply=args.apply, backup_root=args.backup_root, today=today
        )
    except (OSError, ValueError, TypeError, KeyError, UnicodeError) as exc:
        print(
            json.dumps(
                {
                    "status": "STOP",
                    "reason": str(exc),
                    "note": "如提交期间失败，按备份和现值复核；不自动重跑，不声称生效。",
                },
                ensure_ascii=True,
            )
        )
        return 2
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
