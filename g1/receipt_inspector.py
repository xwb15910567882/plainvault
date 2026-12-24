#!/usr/bin/env python3
"""G1 既有同步回执只读核查（Python 3.12 标准库适配版）。

本模块完全只读：显式项目根目录、显式项目相对回执 JSON、显式入口与可选显式路径。
不发现全库、不访问回执中的 Source 路径、不写入、不移动、不删除、不联网、不使用模型。

适配差异：
- 不自动把当前项目根推导为历史 --recorded-root；历史绝对 Target 需要显式
  --recorded-root 才重映射，否则一律标记 recorded_target_not_mapped，避免猜测。
- 保留回执完整性核验：重复 JSON 字段拒绝、SHA-256 与字节数核对、回执行撤回/更正、
  作用域措辞撤回云端证据、同字节不等于发布证据、链接注释/代码/裸 wiki 名不算现行链接。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import posixpath
import re
import sys
from datetime import datetime
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote

ORIGINAL_CLOUD_EVIDENCE_SCOPE = "本机Vault；00—05未与云端逐份比对；对话归档未执行"
SYNC_FIELDS = {"ProtectedFilesUnchanged", "Scope", "VerifiedAt", "OtherDevices", "Files"}
SYNC_ROW_FIELDS = {
    "Source",
    "Target",
    "Status",
    "Bytes",
    "ByteEqual",
    "SourceSHA256",
    "TargetSHA256",
    "Evidence",
    "Authorization",
}
ROLE_TEXT = {
    "已有历史原件/逐字节备份，保持文件名与字节": "recorded_historical_keep",
    "导航修改前逐字节备份": "recorded_navigation_backup_keep",
}
PROJECT_READBACK = {
    "本会话Project来源区下载件，发布后逐字节核验通过",
    "本会话直接发布后来源区下载件与批准原件逐字节一致；此处使用同哈希批准原件",
}
REFERRED_READBACK = "V2.3所载历史用户交接下载回读及验收记录；本地批准原件哈希复核"
SHA = re.compile(r"[0-9A-Fa-f]{64}\Z")
MARKDOWN_LINK = re.compile(
    r"(?<!!)\[[^]\r\n]*\]\(\s*(?:<([^>\r\n]+)>|([^\s)\r\n]+))\s*\)"
)
WIKI_LINK = re.compile(r"(?<!!)\[\[([^]|\r\n]+)(?:\|[^]\r\n]*)?\]\]")
INLINE_CODE = re.compile(r"(?<!\x60)(\x60+)(?!\x60).+?(?<!\x60)\1(?!\x60)")
HIDDEN = re.compile(r"<!--.*?(?:-->|\Z)|%%.*?(?:%%|\Z)", re.S)
FENCE = re.compile(r"^ {0,3}([\x60~]{3,})(.*)$")


def scoped_relative(raw: object) -> str | None:
    """仅接受无盘符、无 ..、无尾点/空格与非法字符的相对路径，返回 POSIX 形式。"""
    if not isinstance(raw, str) or not raw:
        return None
    windows = PureWindowsPath(raw)
    if windows.anchor or not windows.parts:
        return None
    if any(
        part == ".."
        or part[-1] in " ."
        or any(c in part for c in ':*?<>|"\0')
        for part in windows.parts
    ):
        return None
    return windows.as_posix()


def map_target(raw: object, old_root: PureWindowsPath | None) -> str | None:
    rel = scoped_relative(raw)
    if rel is not None:
        return rel
    if not isinstance(raw, str) or old_root is None:
        return None
    recorded = PureWindowsPath(raw)
    if not recorded.is_absolute() or ".." in recorded.parts:
        return None
    try:
        suffix = recorded.relative_to(old_root)
    except ValueError:
        return None
    return scoped_relative(suffix.as_posix())


def exact_file(root: Path, relative: str) -> Path:
    if not relative:
        raise ValueError("not a project-relative file")
    lexical = root.joinpath(*relative.split("/"))
    final = lexical.resolve(strict=True)
    if final != lexical or not final.is_relative_to(root) or not final.is_file():
        raise ValueError("aliased or non-local file")
    return final


def visible(text: str):
    text = HIDDEN.sub(lambda match: "\n" * match.group().count("\n"), text)
    fence = None
    for line in text.splitlines():
        marker = FENCE.match(line)
        if fence:
            if (
                marker
                and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence)
                and not marker[2].strip()
            ):
                fence = None
            yield ""
        elif marker:
            fence = marker[1]
            yield ""
        else:
            yield "" if line.startswith(("    ", "\t")) else INLINE_CODE.sub("", line)


def entry_links(text: str, entry: str) -> dict[str, int]:
    result: dict[str, int] = {}
    for number, line in enumerate(visible(text), 1):
        links = [m[1] or m[2] for m in MARKDOWN_LINK.finditer(line)]
        # 仅接受显式路径的 wiki 链接，不做隐式同名查找。
        links.extend(m[1] for m in WIKI_LINK.finditer(line) if "/" in m[1] or "\\" in m[1])
        for raw in links:
            raw = unquote(raw.split("#", 1)[0]).replace("\\", "/")
            if not raw or raw.startswith("/") or ":" in raw:
                continue
            path = scoped_relative(
                posixpath.normpath(posixpath.join(posixpath.dirname(entry), raw))
            )
            if path:
                result.setdefault(path.casefold(), number)
    return result


def unique_object(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError("duplicate JSON field")
        record[key] = value
    return record


def known_sync_receipt(data: object) -> bool:
    if not isinstance(data, dict) or set(data) != SYNC_FIELDS:
        return False
    scope = data["Scope"]
    if (
        not isinstance(scope, str)
        or scope.split("；", 1)[0] != "本机Vault"
        or not isinstance(data["Files"], list)
        or not isinstance(data["ProtectedFilesUnchanged"], list)
        or not isinstance(data["OtherDevices"], str)
        or not isinstance(data["VerifiedAt"], str)
    ):
        return False
    try:
        return datetime.fromisoformat(data["VerifiedAt"]).tzinfo is not None
    except ValueError:
        return False


def item(path, status: str, reason: str, **values) -> dict:
    return {"path": path, "status": status, "reason": reason, "can_move": False, **values}


def digest_state(file: Path, row: dict) -> dict:
    source, recorded = row.get("SourceSHA256"), row.get("TargetSHA256")
    size = row.get("Bytes")
    if (
        row.get("ByteEqual") is not True
        or not isinstance(source, str)
        or not SHA.fullmatch(source)
        or not isinstance(recorded, str)
        or not SHA.fullmatch(recorded)
        or source.casefold() != recorded.casefold()
        or ("Bytes" in row and (type(size) is not int or size < 0))
    ):
        return {"local_digest": "record_unconfirmed"}
    try:
        with file.open("rb") as readable:
            actual = hashlib.file_digest(readable, "sha256").hexdigest()
        actual_bytes = file.stat().st_size
    except OSError:
        return {"local_digest": "unreadable"}
    matches = actual == recorded.casefold() and (size is None or size == actual_bytes)
    return {
        "local_digest": "match" if matches else "mismatch",
        "recorded_sha256": recorded.lower(),
        "actual_sha256": actual,
        "actual_bytes": actual_bytes,
    }


def release_fact(row: dict, digest: dict) -> str:
    local = digest.get("local_digest")
    if local not in ("match", "mismatch") or row.get("Status") != "新增" or set(row) - SYNC_ROW_FIELDS:
        return "not_established"
    evidence = row.get("Evidence")
    if not isinstance(evidence, str):
        return "not_established"
    if evidence in PROJECT_READBACK and row.get("Authorization") == "用户确认执行同步方案":
        return (
            "recorded_project_readback"
            if local == "match"
            else "recorded_project_readback_different_revision"
        )
    if evidence == REFERRED_READBACK and local == "match":
        return "referenced_not_rechecked"
    return "not_established"


def evaluate(
    root: Path,
    path: str,
    rows: list[tuple[int, dict]],
    entry: str,
    current_links: dict[str, int],
    entry_ok: bool,
    allow_recorded_cloud: bool,
) -> dict:
    if not entry_ok:
        return item(path, "needs_review", "entry_unavailable")
    if len(rows) > 1:
        return item(path, "needs_review", "ambiguous_receipt_target")
    same_as_entry = path.casefold() == entry.casefold()
    link_line = current_links.get(path.casefold())
    if not rows and not same_as_entry and link_line is None:
        return item(path, "needs_review", "not_in_receipt_or_entry")
    try:
        file = exact_file(root, path)
    except FileNotFoundError:
        return item(path, "needs_review", "registered_target_missing", local_digest="missing")
    except (ValueError, OSError, RuntimeError):
        return item(path, "needs_review", "target_unreadable_or_aliased", local_digest="unreadable")
    detail: dict = {}
    digest: dict = {}
    row: dict = {}
    if rows:
        index, row = rows[0]
        digest = digest_state(file, row)
        detail = {
            "receipt_row": index,
            **digest,
            "release_evidence": release_fact(row, digest)
            if allow_recorded_cloud
            else "not_established",
        }
    if same_as_entry:
        return item(path, "protected", "current_entry", **detail)
    if link_line is not None:
        return item(path, "protected", "referenced_by_entry", entry_line=link_line, **detail)
    evidence = row.get("Evidence")
    if digest.get("local_digest") == "match" and isinstance(evidence, str) and evidence in ROLE_TEXT:
        return item(path, "protected", ROLE_TEXT[evidence], **detail)
    reason = "local_bytes_match_no_local_replacement_evidence"
    if digest.get("local_digest") != "match":
        reason = "local_" + str(digest.get("local_digest"))
    return item(path, "needs_review", reason, **detail)


def inspect(
    root: Path,
    receipt: str,
    entry: str,
    old_root: PureWindowsPath | None,
    filters: list[str] | None,
) -> dict:
    summary = {
        "mode": "specified_receipt_only",
        "status": "needs_review",
        "receipt": receipt,
        "entry": entry,
        "can_move": False,
        "full_vault_discovery": False,
        "current_cloud_verified": False,
        "other_devices_verified": False,
        "results": [],
    }
    try:
        record = json.loads(
            exact_file(root, receipt).read_text(encoding="utf-8-sig"),
            object_pairs_hook=unique_object,
        )
    except (OSError, ValueError, RuntimeError):
        return {
            **summary,
            "receipt_format": "unreadable",
            "reason": "receipt_unreadable_or_invalid_json",
        }
    if not known_sync_receipt(record):
        return {**summary, "receipt_format": "unsupported", "reason": "unknown_receipt_shape"}
    summary.update(
        receipt_format="vault_sync_files",
        recorded_scope="local_vault",
        recorded_at=record["VerifiedAt"],
        files_row_count=len(record["Files"]),
    )
    try:
        current = entry_links(
            exact_file(root, entry).read_text(encoding="utf-8-sig"), entry
        )
        entry_ok = True
    except (OSError, ValueError, RuntimeError):
        current, entry_ok = {}, False
        summary["reason"] = "entry_unavailable"
    # 即使同为本机结构，不熟悉的 Scope 措辞也可能撤回云端事实；本地核验保持独立。
    allow_recorded_cloud = record["Scope"] == ORIGINAL_CLOUD_EVIDENCE_SCOPE
    by_target: dict[str, tuple[str, list[tuple[int, dict]]]] = {}
    unbound: list[dict] = []
    for index, row in enumerate(record["Files"], 1):
        path = map_target(row.get("Target"), old_root) if isinstance(row, dict) else None
        if not path:
            unbound.append(item(None, "needs_review", "recorded_target_not_mapped", receipt_row=index))
            continue
        by_target.setdefault(path.casefold(), (path, []))[1].append((index, row))
    if filters:
        for requested in filters:
            path = scoped_relative(requested)
            if not path:
                summary["results"].append(
                    item(requested, "needs_review", "invalid_project_relative_path")
                )
                continue
            canonical, rows = by_target.get(path.casefold(), (path, []))
            summary["results"].append(
                evaluate(
                    root, canonical, rows, entry, current, entry_ok, allow_recorded_cloud
                )
            )
    else:
        summary["results"] = [
            evaluate(
                root, path, rows, entry, current, entry_ok, allow_recorded_cloud
            )
            for path, rows in by_target.values()
        ] + unbound
    summary["unmapped_receipt_rows"] = len(unbound)
    return summary


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--project-root", required=True, type=Path)
    cli.add_argument("--receipt", required=True, help="显式项目相对回执 JSON 路径")
    cli.add_argument("--entry", "--current", default="CURRENT.md", help="项目相对现行入口路径")
    cli.add_argument("--path", action="append", help="只核指定项目相对路径，可重复")
    cli.add_argument(
        "--recorded-root",
        help="回执所用历史 Windows 项目绝对根路径；只在显式提供时重映射 Target，不读取旧根或 Source",
    )
    args = cli.parse_args(argv)
    try:
        root = args.project_root.resolve(strict=True)
        if root != args.project_root.absolute() or not root.is_dir():
            raise ValueError("not an exact project root")
        receipt, entry = scoped_relative(args.receipt), scoped_relative(args.entry)
        if not receipt or not entry:
            raise ValueError("receipt and entry must be project-relative")
        old_root = PureWindowsPath(args.recorded_root) if args.recorded_root else None
        if old_root is not None and (
            not old_root.is_absolute() or ".." in old_root.parts
        ):
            raise ValueError("recorded-root must be an absolute Windows path")
    except (OSError, ValueError, RuntimeError) as exc:
        print(
            json.dumps(
                {"status": "input_error", "reason": str(exc), "can_move": False},
                ensure_ascii=True,
            )
        )
        return 2
    report = inspect(root, receipt, entry, old_root, args.path)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
