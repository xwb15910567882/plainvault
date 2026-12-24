#!/usr/bin/env python3
"""G1 正式换版只读提名（Python 3.12 标准库适配版）。

本模块完全只读：显式 JSON 事实文件 + 显式日期作为输入，只在标准输出打印 JSON。
不访问知识库、不扫描目录、不写入文件、不移动或删除文件、不联网、不使用模型。

核心规则：
- 当前版、现行依赖、原位保留或回退开放者保留（KEEP）。
- 后续正式版必须形成连续的独立正式发布批次，且直接接替批次底部为已核最终生效版。
- 档位：后续独立正式批次 >=3 满 30 天；恰好 2 满 60 天；恰好 1 满 90 天。
- 从直接接替批次的最终正式生效日起算；同批中间版、部分吸收、草稿、旁支不计。
- 来源、引用角色、日期、身份或批次证据有缺口的按待核（WAIT）处理，不提前缩短缓冲期。
- 任何情况下“可移出”均为 false；本模块只输出提名，不执行移出。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path

WAIT = "待核"
KEEP = "保留"
QUEUE = "归档复核候选"
AGE = {1: 90, 2: 60, 3: 30}
ROLES = {"现行依赖", "历史追溯", "疑似漏改", "用途未知"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
VERSION_RE = re.compile(r"^V\d+(?:\.\d+){1,5}$", re.I)
MAX_INPUT_BYTES = 1048576


def parse_iso_date(value: object) -> date:
    """严格解析 YYYY-MM-DD 自然日，拒绝时间戳与紧凑写法。"""
    if not isinstance(value, str) or not DATE_RE.fullmatch(value):
        raise ValueError("date not confirmed")
    return date.fromisoformat(value)


def valid_version(v: object) -> bool:
    return isinstance(v, str) and bool(VERSION_RE.fullmatch(v))


def version_key(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v[1:].split("."))


def evidence(x: object) -> bool:
    return isinstance(x, str) and bool(x.strip())


def verified_batches(successors: list[dict], dates: list[date]):
    """由新到旧分组；每批首个（最新）版本必须是该批已核最终生效版。"""
    groups: list[dict] = []
    seen_ids: set[str] = set()
    seen_sources: set[str] = set()
    for item, effective_on in zip(successors, dates):
        bid = item.get("release_batch")
        source = item.get("batch_evidence")
        final = item.get("batch_final")
        if not evidence(bid) or not evidence(source) or type(final) is not bool:
            return None, "缺发布批次、已核发布记录或最终生效版标记"
        bid, source = bid.strip(), source.strip()
        if groups and groups[-1]["id"] == bid:
            if final or groups[-1]["source"] != source:
                return None, "同批出现两个最终生效版或批准来源冲突"
        else:
            if not final or bid in seen_ids or source in seen_sources:
                return None, "发布批次不连续、未见最终生效版或独立批准依据重复"
            groups.append({"id": bid, "source": source, "final_effective": effective_on})
            seen_ids.add(bid)
            seen_sources.add(source)
    return groups, None


def evaluate(e: object, today: date) -> dict:
    """只读评估一个文件族的发布事实；today 必须由调用者显式给出。"""
    if not isinstance(today, date):
        raise ValueError("today must be a date")
    if not isinstance(e, dict):
        raise ValueError("object required")
    entries = e.get("versions")
    active = e.get("active")
    if (
        not isinstance(entries, list)
        or not 1 <= len(entries) <= 64
        or not all(isinstance(k, dict) for k in entries)
    ):
        raise ValueError("invalid release group")
    v = [k.get("version") for k in entries]
    if not all(valid_version(k) for k in v):
        raise ValueError("invalid version")
    if len({version_key(k) for k in v}) != len(v):
        raise ValueError("duplicate version")

    output = {
        "项目": e.get("project"),
        "文件族": e.get("family"),
        "快照日": today.isoformat(),
        "只读": True,
        "可移出": False,
        "输出": [],
    }
    head_ok = bool(
        e.get("readback") is True
        and active == v[0]
        and evidence(e.get("entry_evidence"))
        and evidence(e.get("approval_evidence"))
    )
    head_ok = head_ok and all(
        version_key(a) > version_key(b) and entries[i].get("predecessor") == b
        for i, (a, b) in enumerate(zip(v, v[1:]))
    )

    def set_row(r: dict, status: str, *why: str) -> None:
        r["状态"] = status
        r["原因"] = list(why)
        output["输出"].append(r)

    for i, k in enumerate(entries):
        row = {
            "版本": v[i],
            "状态": WAIT,
            "后续正式版数": None,
            "后续正式发布批次数": None,
            "门槛天": None,
            "复核日": None,
            "可移出": False,
        }
        if not head_ok:
            set_row(row, WAIT, "现行入口、正式批准、当前回读或接替链无法互证")
            continue
        if i == 0:
            set_row(row, KEEP, "仍是现行版")
            continue
        if k.get("hard_keep") is True or k.get("rollback_open") is True:
            set_row(row, KEEP, "明确原位保留或回退尚开放")
            continue
        refs = k.get("references", None)
        if not isinstance(refs, list) or any(
            not isinstance(x, dict) or x.get("role") not in ROLES or not evidence(x.get("where"))
            for x in refs
        ):
            set_row(row, WAIT, "缺引用位置或用途")
            continue
        row["引用"] = refs
        if any(x["role"] == "现行依赖" for x in refs):
            set_row(row, KEEP, "现行任务仍依赖该版")
            continue
        if any(x["role"] in ("疑似漏改", "用途未知") for x in refs):
            set_row(row, WAIT, "只核所列冲突或用途未明的链接，不自动修链")
            continue
        if k.get("reference_reviewed") is not True:
            set_row(row, WAIT, "尚未核对本次受影响入口与引用范围")
            continue
        if k.get("hard_keep") is not False or k.get("rollback_open") is not False:
            set_row(row, WAIT, "原位保留／回退状态未核")
            continue
        if k.get("identity_verified") is not True:
            set_row(row, WAIT, "旧原件身份未核")
            continue

        # 只统计有链接、完整替代、已批准且已生效的后续正式版。
        # 历史年月或文件修改时间不能当作正式发布日；未来日期按待核处理。
        pub: list[date] = []
        holes = False
        for successor in entries[:i]:
            if (
                successor.get("formal") is not True
                or successor.get("full_replacement") is not True
                or not evidence(successor.get("release_evidence"))
            ):
                holes = True
                break
            try:
                d = parse_iso_date(successor.get("effective_on"))
            except (ValueError, TypeError):
                holes = True
                break
            if d > today:
                holes = True
                break
            pub.append(d)
        if holes or len(pub) != i or pub != sorted(pub, reverse=True):
            set_row(row, WAIT, "后续正式版本、直接接替日期或完整替代未证")
            continue

        batches, problem = verified_batches(entries[:i], pub)
        row["后续正式版数"] = i
        row["直接接替生效日"] = pub[-1].isoformat()
        if problem or batches is None:
            set_row(row, WAIT, (problem or "批次证据不明") + "；不按版号猜，也不提前缩短缓冲期")
            continue
        count = len(batches)
        required = AGE[min(3, count)]
        # 使用直接接替批次的最终生效日，而非该批内部中间版日期。
        start = batches[-1]["final_effective"]
        eligible = start + timedelta(days=required)
        row.update(
            {
                "后续正式发布批次数": count,
                "门槛天": required,
                "直接接替批次最终生效日": start.isoformat(),
                "复核日": eligible.isoformat(),
            }
        )
        if today < eligible:
            set_row(row, KEEP, "缓冲期未满")
            continue
        set_row(row, QUEUE, "期限届满且无已知阻挡；历史追溯不拦提名，真移出前另核找回入口和恢复")
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="显式 JSON 事实文件")
    parser.add_argument("--today", required=True, help="显式快照日 YYYY-MM-DD")
    args = parser.parse_args(argv)
    try:
        today = parse_iso_date(args.today)
        source = args.input
        if not source.is_file():
            raise ValueError("输入文件不存在")
        if source.stat().st_size > MAX_INPUT_BYTES:
            raise ValueError("release facts too large")
        data = json.loads(source.read_text(encoding="utf-8-sig"))
        result = evaluate(data, today)
    except (OSError, ValueError, TypeError, UnicodeError) as exc:
        print(
            json.dumps(
                {"状态": "停止", "原因": str(exc), "只读": True, "可移出": False},
                ensure_ascii=True,
            )
        )
        return 2
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
