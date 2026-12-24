#!/usr/bin/env python3
"""G1 临时任务卡到期只读检查（Python 3.12 标准库适配版）。

本模块完全只读：显式项目根目录、显式既有回执 Markdown 列表、显式日期作为输入。
不扫描目录、不写入、不移动、不删除、不联网、不使用模型、不发送任何通知（含本机消息）。

适配差异（详见 g1/README.md）：
- 去掉 COMPUTERNAME/platform.node 的宿主猜测与 --owner-machine 跳过逻辑；
- 去掉 msg.exe/定时任务等发送与调度路径，仅输出只读复核候选；
- 日期必须由 --as-of 显式提供，不读取本机时钟。

规则要点：
- 只读取指定项目内既有回执 Markdown 的可见行，忽略代码块与注释。
- 旧卡自直接新版接手日起满 30 天才复核；接替日与首次核实日分开；未知来源不推断。
- 冲突记录、环、反向日期、未来日期、路径越界或目标缺失均给出问题并按输入异常/待核处理。
- 通知送达行（已送达/待核/已失败）只用于抑制重复候选；本模块绝不实际发送。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

TAG = "临时卡接替"
NOTICE = "临时卡通知"
DELIVERED = "已送达"
PENDING = "待核"
FAILED = "已失败"
SEP = "｜"
KINDS = {"接替日", "首次核实日"}
LIMIT = 1024 * 1024
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
BAD_PATH_CHARS = re.compile(r"[:*?<>|\x00-\x1f]")


def parse_iso_date(value: object) -> date:
    if not isinstance(value, str) or not DATE_RE.fullmatch(value):
        raise ValueError("bad_date_format")
    return date.fromisoformat(value)


def file_in(root: Path, name: str) -> Path:
    """严格解析项目相对 Markdown 文件，拒绝绝对路径、越界、别名与非法字符。"""
    if not isinstance(name, str):
        raise ValueError("invalid_relative_path")
    raw = name.replace("\\", "/")
    parts = raw.split("/")
    if not raw or any(p in ("", ".", "..") for p in parts) or BAD_PATH_CHARS.search(raw):
        raise ValueError("invalid_relative_path")
    lexical = root.joinpath(*parts)
    if lexical.suffix.lower() != ".md":
        raise ValueError("not_markdown")
    real = lexical.resolve(strict=True)
    if real != lexical or not real.is_relative_to(root) or not real.is_file():
        raise ValueError("redirected_or_not_file")
    return real


def visible(lines: list[str]):
    """产出可见的 临时卡接替/临时卡通知 行；忽略围栏代码块与注释。"""
    fence = ""
    comment = False
    for n, line in enumerate(lines, 1):
        if fence:
            close = re.fullmatch(
                r"[ ]{0,3}(" + re.escape(fence[0]) + r"{" + str(len(fence)) + r",})[ \t]*",
                line,
            )
            if close:
                fence = ""
            continue
        if comment or "<!--" in line:
            if "-->" not in line:
                comment = True
            else:
                comment = False
            continue
        marker = re.match(r"^ {0,3}([~]{3,}|[\x60]{3,})", line)
        if marker:
            fence = marker[1]
            continue
        if line.startswith(
            tuple(prefix + tag for prefix in ("- ", "* ") for tag in (TAG, NOTICE))
        ):
            yield n, [item.strip() for item in line[2:].split(SEP)]


def inspect(root: Path, receipts: list[str], today: date) -> tuple[dict, int]:
    groups: dict[str, list[tuple[str, str, date, str, dict]]] = defaultdict(list)
    issues: list[dict] = []
    bad: set[str] = set()
    shown: set[str] = set()
    processed = 0
    notices: dict[str, set[str]] = defaultdict(set)
    notice_error = False

    for arg in receipts:
        try:
            receipt = file_in(root, arg)
            rel = receipt.relative_to(root).as_posix()
            if rel.casefold() in shown:
                continue
            shown.add(rel.casefold())
            with receipt.open("rb") as f:
                data = f.read(LIMIT + 1)
            if len(data) > LIMIT:
                raise ValueError("receipt_too_large")
            lines = data.decode("utf-8-sig").splitlines()
        except (OSError, ValueError, RuntimeError) as exc:
            return {
                "status": "input_error",
                "due": [],
                "issues": [{"receipt": arg, "reason": str(exc)}],
                "records": 0,
            }, 2

        for n, fields in visible(lines):
            where = {"receipt": rel, "line": n}
            if fields and fields[0].startswith(NOTICE):
                if (
                    len(fields) != 3
                    or fields[0] != NOTICE
                    or fields[1] not in (DELIVERED, PENDING, FAILED)
                ):
                    notice_error = True
                    issues.append(dict(where, reason="malformed_notification_row"))
                    continue
                # 历史回执可仍指向已归档卡；只做路径合法性校验，不重新打开该卡。
                name = fields[2].replace("\\", "/")
                if (
                    any(part in ("", ".", "..") for part in name.split("/"))
                    or BAD_PATH_CHARS.search(name)
                    or Path(name).suffix.lower() != ".md"
                ):
                    notice_error = True
                    issues.append(dict(where, reason="invalid_notification_path"))
                    continue
                notices[name.casefold()].add(fields[1])
                continue
            if not fields:
                continue
            processed += 1
            oldkey = None
            old = None
            try:
                if len(fields) > 3:
                    old = file_in(root, fields[3])
                    oldrel = old.relative_to(root).as_posix()
                    oldkey = oldrel.casefold()
                if len(fields) != 5 or fields[0] != TAG or fields[1] not in KINDS:
                    raise ValueError("malformed_receipt_row")
                if not DATE_RE.fullmatch(fields[2]):
                    raise ValueError("bad_date_format")
                start = date.fromisoformat(fields[2])
                if start > today:
                    raise ValueError("future_date")
                new = file_in(root, fields[4])
                newrel = new.relative_to(root).as_posix()
                if oldkey == newrel.casefold() or old == receipt or new == receipt:
                    raise ValueError("self_or_receipt_pair")
                groups[oldkey].append((oldrel, newrel, start, fields[1], where))
            except (OSError, ValueError, RuntimeError) as exc:
                if oldkey:
                    bad.add(oldkey)
                issues.append(dict(where, reason=str(exc)))

    edges: dict[str, str] = {}
    for k, rows in groups.items():
        if len({(q[1].casefold(), q[2], q[3]) for q in rows}) != 1 or k in bad:
            issues.append(
                dict(rows[0][4], reason="conflicting_records", old=rows[0][0])
            )
            bad.add(k)
        else:
            edges[k] = rows[0][1].casefold()

    exact_date = "接替日"
    for k, successor in edges.items():
        if successor not in edges:
            continue
        _, _, start, basis, where = groups[k][0]
        _, _, next_start, next_basis, _ = groups[successor][0]
        if basis == next_basis == exact_date and next_start < start:
            bad.update((k, successor))
            issues.append(
                dict(where, reason="reversed_replacement_dates", old=groups[k][0][0])
            )

    due: list[dict] = []
    to_notify: list[dict] = []
    for k in sorted(edges):
        chain: set[str] = set()
        t = k
        while t in edges and t not in chain and t not in bad:
            chain.add(t)
            t = edges[t]
        a, b, start, kind, w = groups[k][0]
        if t in chain or t in bad:
            issues.append(dict(w, reason="cyclic_or_unresolved_chain", old=a))
            continue
        if start > date.max - timedelta(days=30):
            issues.append(dict(w, reason="date_out_of_range", old=a))
            continue
        end = start + timedelta(days=30)
        if today >= end:
            candidate = dict(
                w,
                old=a,
                successor=b,
                start_on=str(start),
                start_basis=kind,
                eligible_on=str(end),
                action="review_only",
            )
            due.append(candidate)
            states = notices.get(k, set())
            if len(states) > 1:
                issues.append(dict(w, reason="conflicting_notification_rows", old=a))
            elif not states or states == {FAILED}:
                to_notify.append(candidate)
    return {
        "status": "review_input" if issues else ("ok" if processed else "no_data"),
        "due": due,
        "to_notify": [] if notice_error else to_notify,
        "issues": issues,
        "records": processed,
    }, 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument(
        "--receipt",
        required=True,
        action="append",
        help="显式项目相对 .md 回执路径，可重复，最多 12 份",
    )
    parser.add_argument("--as-of", required=True, help="显式复核日 YYYY-MM-DD")
    args = parser.parse_args(argv)
    today: date | None = None
    try:
        today = parse_iso_date(args.as_of)
        root = args.project_root.resolve(strict=True)
        if not root.is_dir() or not 1 <= len(args.receipt) <= 12:
            raise ValueError("invalid_root_or_receipt_count")
        payload, rc = inspect(root, args.receipt, today)
    except (OSError, ValueError, RuntimeError) as exc:
        payload, rc = {
            "status": "input_error",
            "due": [],
            "issues": [{"reason": str(exc)}],
            "records": 0,
        }, 2
    payload.setdefault("to_notify", [])
    payload["can_move"] = False
    payload["notify_sent"] = False
    payload["as_of"] = today.isoformat() if today else None
    print(json.dumps(payload, ensure_ascii=True))
    return rc


if __name__ == "__main__":
    sys.exit(main())
