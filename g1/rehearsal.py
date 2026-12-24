#!/usr/bin/env python3
"""G1 合成恢复/离库副本完整性预检（Python 3.12 标准库适配版，只读）。

本模块只评估隔离虚构目录中的版本链、回执、引用与离库副本指纹，不写入、不移动、
不删除、不联网、不使用模型；任何结果都带 can_move=False，CANDIDATE 也只是人工复核候选。

适配差异：
- 返回结构化 JSON 字典（status/reason/can_move），保留原判定语义；
- 入口/回执/引用文件名可由参数显式指定，默认沿用来源中的约定名；
- 日期不参与计算，全部由项目内回执与当前文件内容决定。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

LINK = r"\[[^\[\]\r\n]+\]\(<([^<>\r\n]+)>\)"
HASH = r"([a-f0-9]{64})"
MAX_DOC = 65536


def digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def assess(
    root: Path | str,
    target: str,
    copy: Path | str,
    *,
    scope_confirmed: bool,
    entry: str = "CURRENT.md",
    receipt: str = "发布回执.md",
    references: str = "索引/回查.md",
) -> dict:
    def result(status: str, reason: str) -> dict:
        return {"status": status, "reason": reason, "can_move": False}

    try:
        base = Path(root).resolve(strict=True)
        copy_path = Path(copy)

        def checked(p: Path) -> Path:
            if not p.is_relative_to(base) or p.suffix != ".md":
                raise ValueError("outside_document_scope")
            try:
                rel_parts = p.relative_to(base).parts
            except ValueError:
                raise ValueError("outside_document_scope") from None
            if not rel_parts or any(part in ("", ".", "..") for part in rel_parts):
                raise ValueError("outside_document_scope")
            at = base
            for part in rel_parts:
                at = at / part
                if at.is_symlink() or getattr(at.lstat(), "st_file_attributes", 0) & 1024:
                    raise ValueError("link_or_junction")
            if not p.is_file() or p.stat().st_size > MAX_DOC:
                raise ValueError("unsupported_document")
            return p

        def path(raw: str, source: Path) -> Path:
            rel = raw.partition("#")[0]
            if not rel or any(c in rel for c in "\x00\\:%?") or rel.startswith("/"):
                raise ValueError("unsupported_link")
            stack = list(source.parent.relative_to(base).parts)
            for part in rel.split("/"):
                if part == "..":
                    if not stack:
                        raise ValueError("outside_document_scope")
                    stack.pop()
                elif part in ("", "."):
                    raise ValueError("ambiguous_link")
                else:
                    stack.append(part)
            return checked(base.joinpath(*stack))

        def read(doc: Path) -> str:
            text = checked(doc).read_text(encoding="utf-8-sig")
            if any(marker in text for marker in ("\x60", "<!--", "%%", "~~~", "[[")):
                raise ValueError("unsupported_markup")
            return text

        entry_path, receipt_path = checked(base / entry), checked(base / receipt)
        record = read(receipt_path).splitlines()
        active_match = re.fullmatch(r"现行：" + LINK, read(entry_path).strip())
        if not active_match:
            return result("REVIEW", "unique_current_missing")
        active = path(active_match[1], entry_path)
        approvals, readbacks, successors = set(), {}, {}
        for line in record:
            if m := re.fullmatch(r"批准：" + LINK, line):
                f = path(m[1], receipt_path)
                if f in approvals:
                    raise ValueError("duplicate_approval")
                approvals.add(f)
            elif m := re.fullmatch(r"已回读：" + LINK + "；SHA256=" + HASH, line):
                f = path(m[1], receipt_path)
                if f not in approvals or f in readbacks or digest(f) != m[2]:
                    raise ValueError("readback_unconfirmed")
                readbacks[f] = m[2]
            elif m := re.fullmatch(r"完整接替：" + LINK + " → " + LINK, line):
                old, new = (path(x, receipt_path) for x in m.groups())
                if (
                    old in successors
                    or new in successors.values()
                    or old not in readbacks
                    or new not in readbacks
                ):
                    raise ValueError("replacement_conflict")
                successors[old] = new
            else:
                raise ValueError("release_statement_unconfirmed")
        if active in successors or active not in readbacks:
            return result("REVIEW", "current_readback_missing")
        prev = {v: k for k, v in successors.items()}
        chain = [active]
        while chain[-1] in prev:
            last = prev[chain[-1]]
            if last in chain:
                raise ValueError("replacement_cycle")
            chain.append(last)
        item = path(target, entry_path)
        if item in chain[:3]:
            return result("KEEP", "recent_confirmed")
        if item not in chain:
            return result("REVIEW", "replacement_unconfirmed")
        evidence = base / references
        for line in read(evidence).splitlines():
            if line.startswith("## "):
                continue
            m = re.fullmatch(r"(仍作为失败回退|历史留档|依赖尚未核实)：" + LINK, line)
            if not m:
                return result("REVIEW", "reference_unclassified")
            kind, dest = m.groups()
            f = path(dest, evidence)
            if f == item and kind == "仍作为失败回退":
                return result("KEEP", "active_fallback")
            if f == item and kind == "依赖尚未核实":
                return result("REVIEW", "unresolved_reference")
        if not scope_confirmed:
            return result("REVIEW", "partial_scope")
        if (
            copy_path.is_symlink()
            or not copy_path.is_file()
            or copy_path.resolve(strict=True).is_relative_to(base)
            or copy_path.stat().st_size > MAX_DOC
            or digest(copy_path) != digest(item)
        ):
            return result("REVIEW", "copy_unconfirmed")
        return result("CANDIDATE", "synthetic_human_review_only")
    except (ValueError, OSError, RuntimeError) as exc:
        return result("REVIEW", str(exc))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path, help="显式虚构项目根目录")
    parser.add_argument("--target", required=True, help="项目相对待核版本 Markdown 路径")
    parser.add_argument("--copy", required=True, type=Path, help="项目外的独立副本文件")
    parser.add_argument("--scope-confirmed", action="store_true", help="显式确认本次范围已核对")
    parser.add_argument("--entry", default="CURRENT.md")
    parser.add_argument("--receipt", default="发布回执.md")
    parser.add_argument("--references", default="索引/回查.md")
    args = parser.parse_args(argv)
    try:
        out = assess(
            args.root,
            args.target,
            args.copy,
            scope_confirmed=args.scope_confirmed,
            entry=args.entry,
            receipt=args.receipt,
            references=args.references,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({"status": "REVIEW", "reason": str(exc), "can_move": False}, ensure_ascii=True))
        return 0
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
