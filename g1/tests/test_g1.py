#!/usr/bin/env python3
"""G1 适配模块测试（Python 3.12 标准库 unittest）。

运行方式（临时目录必须位于当前包目录内，并在结束后清理）：
  python -B -X utf8 g1/tests/test_g1.py --workdir tmp/g1-test-run

所有样例均为独立虚构数据；测试不联网、不安装、不启动服务、不访问真实知识库。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tokenize
import unittest
import uuid
from datetime import date, timedelta
from pathlib import Path, PureWindowsPath
from unittest import mock

HERE = Path(__file__).resolve().parent
G1_DIR = HERE.parent
REPO_ROOT = G1_DIR.parent
sys.path.insert(0, str(G1_DIR))

import gap_check  # noqa: E402
import guard_state  # noqa: E402
import nomination  # noqa: E402
import receipt_inspector  # noqa: E402
import rehearsal  # noqa: E402
import release_apply  # noqa: E402
import temp_cards  # noqa: E402

WORKDIR: Path | None = None
CLI = [sys.executable, "-B", "-X", "utf8"]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot(root: Path) -> dict[str, tuple[int, bytes]]:
    return {
        p.relative_to(root).as_posix(): (p.stat().st_mtime_ns, p.read_bytes())
        for p in root.rglob("*")
        if p.is_file()
    }


def contents(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def run_cli(script: str, *args: object) -> subprocess.CompletedProcess:
    return subprocess.run(
        CLI + [str(G1_DIR / script), *[str(a) for a in args]],
        capture_output=True,
        encoding="utf-8",
    )


class IsolatedCase(unittest.TestCase):
    def setUp(self):
        assert WORKDIR is not None
        # 不使用 tempfile.mkdtemp：Windows 下其受限 ACL 会阻止后续子目录创建。
        self.work = WORKDIR / ("case-" + uuid.uuid4().hex[:12])
        self.work.mkdir()
        self.addCleanup(self.cleanup)

    def cleanup(self):
        resolved = self.work.resolve(strict=True)
        assert WORKDIR is not None
        if resolved.parent != WORKDIR or not resolved.name.startswith("case-"):
            self.fail("Refusing cleanup outside the explicit test workdir")
        shutil.rmtree(resolved)

    def write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


class NominationTests(IsolatedCase):
    base_day = date(2027, 1, 1)

    def event(self, n: int, age: int) -> dict:
        d = self.base_day
        rows = []
        for i in range(n + 1):
            vnum = n - i
            rows.append(
                {
                    "version": "V1." + str(vnum),
                    "predecessor": "V1." + str(vnum - 1) if vnum > 0 else "无",
                    "formal": True,
                    "full_replacement": True,
                    "release_evidence": "04:10",
                    "release_batch": "B" + str(i),
                    "batch_evidence": "04:" + str(100 + i),
                    "batch_final": True,
                    "effective_on": (d - timedelta(days=age)).isoformat(),
                    "references": [],
                    "reference_reviewed": True,
                    "hard_keep": False,
                    "rollback_open": False,
                    "identity_verified": True,
                }
            )
        return {
            "project": "虚构演练",
            "family": "虚构文档",
            "active": rows[0]["version"],
            "entry_evidence": "CURRENT:1",
            "approval_evidence": "04:10",
            "readback": True,
            "versions": rows,
        }

    def out(self, e: dict, day: date | None = None) -> dict:
        return nomination.evaluate(e, day or self.base_day)["输出"][-1]

    def test_tiers_30_60_90_and_date_boundaries(self):
        for n, limit in ((1, 90), (2, 60), (3, 30), (4, 30)):
            with self.subTest(n=n, limit=limit):
                self.assertEqual(self.out(self.event(n, limit - 1))["状态"], nomination.KEEP)
                self.assertEqual(self.out(self.event(n, limit))["状态"], nomination.QUEUE)
        self.assertEqual(self.out(self.event(0, 500))["状态"], nomination.KEEP)
        result = nomination.evaluate(self.event(4, 90), self.base_day)
        self.assertFalse(result["可移出"])
        self.assertFalse(any(r["可移出"] for r in result["输出"]))

    def test_roles_keep_flags_and_head_fail_closed(self):
        for role, target in (
            ("现行依赖", nomination.KEEP),
            ("历史追溯", nomination.QUEUE),
            ("疑似漏改", nomination.WAIT),
            ("用途未知", nomination.WAIT),
        ):
            e = self.event(1, 90)
            e["versions"][-1]["references"] = [{"role": role, "where": "README:17"}]
            self.assertEqual(self.out(e)["状态"], target)
        for field, value, target in (
            ("hard_keep", True, nomination.KEEP),
            ("rollback_open", True, nomination.KEEP),
            ("rollback_open", None, nomination.WAIT),
            ("hard_keep", None, nomination.WAIT),
            ("reference_reviewed", False, nomination.WAIT),
            ("identity_verified", False, nomination.WAIT),
        ):
            e = self.event(1, 100)
            e["versions"][-1][field] = value
            self.assertEqual(self.out(e)["状态"], target)
        e = self.event(1, 90)
        e["readback"] = False
        self.assertEqual(self.out(e)["状态"], nomination.WAIT)
        e = self.event(2, 90)
        e["active"] = "V1.99"
        self.assertEqual(self.out(e)["状态"], nomination.WAIT)
        e = self.event(2, 90)
        e["versions"][1]["predecessor"] = "V0.0"
        self.assertEqual(self.out(e)["状态"], nomination.WAIT)

    def test_multi_edition_batch_same_day_batches_and_conflicts(self):
        # 一次批准内多个中间版只算一个独立批次，按 90 天门槛。
        e = self.event(3, 30)
        for i in range(3):
            e["versions"][i].update(
                release_batch="single",
                batch_evidence="04:single",
                batch_final=(i == 0),
            )
        row = self.out(e)
        self.assertEqual(
            (row["后续正式版数"], row["后续正式发布批次数"], row["门槛天"], row["状态"]),
            (3, 1, 90, nomination.KEEP),
        )
        # 同日独立批准的两个真实批次分别计数（恰好 2 批 -> 60 天）。
        row = self.out(self.event(2, 60))
        self.assertEqual(
            (row["后续正式发布批次数"], row["门槛天"], row["状态"]),
            (2, 60, nomination.QUEUE),
        )
        # 失败封闭：缺批次、重复批次、批准来源冲突、同批多个最终版。
        e = self.event(3, 100)
        e["versions"][1].pop("release_batch")
        row = self.out(e)
        self.assertEqual(row["状态"], nomination.WAIT)
        self.assertIsNone(row["复核日"])
        e = self.event(3, 100)
        e["versions"][1].update(release_batch="B0", batch_evidence="04:100")
        self.assertEqual(self.out(e)["状态"], nomination.WAIT)
        e = self.event(3, 100)
        e["versions"][1].update(batch_evidence="04:100")
        self.assertEqual(self.out(e)["状态"], nomination.WAIT)
        e = self.event(3, 100)
        e["versions"][2].update(
            release_batch="B0", batch_evidence="04:100", batch_final=False
        )
        self.assertEqual(self.out(e)["状态"], nomination.WAIT)
        e = self.event(1, 100)
        e["versions"][0]["batch_final"] = False
        self.assertEqual(self.out(e)["状态"], nomination.WAIT)
        e = self.event(2, 100)
        e["versions"][1].update(
            release_batch="B0", batch_evidence="04:conflict", batch_final=False
        )
        self.assertEqual(self.out(e)["状态"], nomination.WAIT)

    def test_direct_batch_final_date_and_invalid_inputs(self):
        # 直接接替批次最终生效日用于起算，而不是批次内中间版日期。
        e = self.event(2, 90)
        e["versions"][1].update(
            release_batch="B0", batch_evidence="04:100", batch_final=False
        )
        e["versions"][0]["effective_on"] = (self.base_day - timedelta(days=89)).isoformat()
        row = self.out(e)
        self.assertEqual(row["状态"], nomination.KEEP)
        self.assertEqual(row["直接接替批次最终生效日"], e["versions"][0]["effective_on"])
        # 未来日期、非法日期、缺完整替代均待核。
        for field, value in (
            ("effective_on", "2027-01-02"),
            ("effective_on", ""),
            ("formal", False),
            ("full_replacement", False),
            ("release_evidence", ""),
        ):
            e = self.event(1, 100)
            e["versions"][0][field] = value
            self.assertEqual(self.out(e)["状态"], nomination.WAIT, field)
        for bad in (
            {"versions": []},
            {**self.event(1, 10), "versions": [
                {**self.event(1, 10)["versions"][0], "version": "1.0"}
            ]},
            {**self.event(1, 10), "versions": [
                {**self.event(1, 10)["versions"][0], "version": "V2.0"},
                {**self.event(1, 10)["versions"][1], "version": "V2.0"},
            ]},
        ):
            with self.assertRaises(ValueError):
                nomination.evaluate(bad, self.base_day)

    def test_cli_example_is_readonly(self):
        example = G1_DIR / "examples" / "nomination-input.json"
        before = snapshot(G1_DIR / "examples")
        call = run_cli("nomination.py", "--input", example, "--today", "2027-02-01")
        self.assertEqual(call.returncode, 0, call.stderr)
        data = json.loads(call.stdout)
        self.assertFalse(data["可移出"])
        self.assertTrue(all(not r["可移出"] for r in data["输出"]))
        by_version = {r["版本"]: r["状态"] for r in data["输出"]}
        self.assertEqual(
            by_version,
            {"V1.2": nomination.KEEP, "V1.1": nomination.QUEUE, "V1.0": nomination.QUEUE},
        )
        self.assertEqual(before, snapshot(G1_DIR / "examples"))
        bad = run_cli("nomination.py", "--input", example, "--today", "2027-1-1")
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(json.loads(bad.stdout)["状态"], "停止")


class TempCardTests(IsolatedCase):
    def build(self, receipt_lines: str) -> Path:
        root = self.work / ("project-" + uuid.uuid4().hex[:8])
        root.mkdir()
        for name in ("旧卡.md", "中卡.md", "新卡.md", "回执.md"):
            self.write(root / name, "# 虚构卡片\n")
        (root / "回执.md").write_text(receipt_lines, encoding="utf-8")
        return root

    def test_30_day_boundary_and_two_date_bases(self):
        lines = (
            "# 虚构回执\n"
            "- 临时卡接替｜接替日｜2026-11-01｜旧卡.md｜新卡.md\n"
            "- 临时卡接替｜首次核实日｜2026-11-01｜中卡.md｜新卡.md\n"
        )
        root = self.build(lines)
        before = snapshot(root)
        report_29, rc_29 = temp_cards.inspect(root, ["回执.md"], date(2026, 11, 30))
        self.assertEqual(rc_29, 0)
        self.assertEqual(report_29["due"], [])
        self.assertEqual(report_29["status"], "ok")
        report_30, rc_30 = temp_cards.inspect(root, ["回执.md"], date(2026, 12, 1))
        self.assertEqual(rc_30, 0)
        self.assertEqual(len(report_30["due"]), 2)
        self.assertEqual({d["start_basis"] for d in report_30["due"]}, {"接替日", "首次核实日"})
        self.assertTrue(all(d["eligible_on"] == "2026-12-01" for d in report_30["due"]))
        self.assertTrue(all(d["action"] == "review_only" for d in report_30["due"]))
        self.assertEqual(len(report_30["to_notify"]), 2)
        self.assertEqual(before, snapshot(root))

    def test_conflicts_cycles_future_and_reversed_dates(self):
        root = self.build(
            "- 临时卡接替｜接替日｜2026-11-01｜旧卡.md｜新卡.md\n"
            "- 临时卡接替｜接替日｜2026-11-02｜旧卡.md｜中卡.md\n"
            "- 临时卡接替｜接替日｜2026-11-03｜旧卡.md｜旧卡.md\n"
            "- 临时卡接替｜接替日｜2027-01-01｜中卡.md｜新卡.md\n"
        )
        report, _ = temp_cards.inspect(root, ["回执.md"], date(2026, 12, 10))
        reasons = {i["reason"] for i in report["issues"]}
        self.assertIn("conflicting_records", reasons)
        self.assertIn("self_or_receipt_pair", reasons)
        # 未来日期（相对 as-of 2026-12-10）按问题处理。
        root2 = self.build("- 临时卡接替｜接替日｜2027-01-01｜旧卡.md｜新卡.md\n")
        report2, _ = temp_cards.inspect(root2, ["回执.md"], date(2026, 12, 10))
        self.assertIn("future_date", {i["reason"] for i in report2["issues"]})
        self.assertEqual(report2["due"], [])
        # 反向日期与环不进入到期候选。
        root3 = self.build(
            "- 临时卡接替｜接替日｜2026-12-10｜旧卡.md｜中卡.md\n"
            "- 临时卡接替｜接替日｜2026-12-01｜中卡.md｜新卡.md\n"
            "- 临时卡接替｜接替日｜2026-12-01｜新卡.md｜旧卡.md\n"
        )
        report3, _ = temp_cards.inspect(root3, ["回执.md"], date(2027, 2, 1))
        reasons3 = {i["reason"] for i in report3["issues"]}
        self.assertIn("reversed_replacement_dates", reasons3)
        self.assertIn("cyclic_or_unresolved_chain", reasons3)
        self.assertEqual(report3["due"], [])
        # 超出日期上限。
        root4 = self.build("- 临时卡接替｜接替日｜9999-12-31｜旧卡.md｜新卡.md\n")
        report4, _ = temp_cards.inspect(root4, ["回执.md"], date(9999, 12, 31))
        self.assertIn("date_out_of_range", {i["reason"] for i in report4["issues"]})

    def test_notifications_are_readonly_and_validated(self):
        root = self.build(
            "- 临时卡接替｜接替日｜2026-11-01｜旧卡.md｜新卡.md\n"
            "- 临时卡通知｜已送达｜旧卡.md\n"
        )
        report, _ = temp_cards.inspect(root, ["回执.md"], date(2026, 12, 1))
        self.assertEqual(len(report["due"]), 1)
        self.assertEqual(report["to_notify"], [])
        self.assertEqual(report["issues"], [])
        # 待核与已失败的处理差异。
        for state, expected in (("待核", 0), ("已失败", 1)):
            (root / "回执.md").write_text(
                "- 临时卡接替｜接替日｜2026-11-01｜旧卡.md｜新卡.md\n"
                f"- 临时卡通知｜{state}｜旧卡.md\n",
                encoding="utf-8",
            )
            rep, _ = temp_cards.inspect(root, ["回执.md"], date(2026, 12, 1))
            self.assertEqual(len(rep["to_notify"]), expected, state)
        # 冲突通知状态与畸形通知行使 to_notify 失败封闭，但 due 仍只读保留。
        (root / "回执.md").write_text(
            "- 临时卡接替｜接替日｜2026-11-01｜旧卡.md｜新卡.md\n"
            "- 临时卡通知｜已送达｜旧卡.md\n"
            "- 临时卡通知｜待核｜旧卡.md\n"
            "- 临时卡通知｜已送达｜../逃逸.md\n"
            "- 临时卡通知｜已送达\n",
            encoding="utf-8",
        )
        rep, _ = temp_cards.inspect(root, ["回执.md"], date(2026, 12, 1))
        reasons = {i["reason"] for i in rep["issues"]}
        self.assertIn("conflicting_notification_rows", reasons)
        self.assertIn("invalid_notification_path", reasons)
        self.assertIn("malformed_notification_row", reasons)
        self.assertEqual(rep["to_notify"], [])
        self.assertEqual(len(rep["due"]), 1)
        self.assertEqual(rep["status"], "review_input")

    def test_path_escape_visibility_and_cli(self):
        root = self.build(
            "- 临时卡接替｜接替日｜2026-11-01｜../逃逸.md｜新卡.md\n"
            "- 临时卡接替｜接替日｜2026-11-01｜旧卡.md｜C:/逃逸.md\n"
        )
        before = snapshot(root)
        report, rc = temp_cards.inspect(root, ["回执.md"], date(2026, 12, 1))
        self.assertEqual(rc, 0)
        reasons = [i["reason"] for i in report["issues"]]
        self.assertTrue(all(r == "invalid_relative_path" for r in reasons))
        self.assertEqual(report["due"], [])
        self.assertEqual(before, snapshot(root))
        # 代码块与注释中的行不被视为回执。
        (root / "回执.md").write_text(
            "<!-- - 临时卡接替｜接替日｜2026-11-01｜旧卡.md｜新卡.md -->\n"
            "```\n- 临时卡接替｜接替日｜2026-11-01｜旧卡.md｜新卡.md\n```\n"
            "* 临时卡接替｜接替日｜2026-11-01｜旧卡.md｜新卡.md\n",
            encoding="utf-8",
        )
        report2, _ = temp_cards.inspect(root, ["回执.md"], date(2026, 12, 1))
        self.assertEqual(report2["records"], 1)
        self.assertEqual(len(report2["due"]), 1)
        # CLI 边界与路径错误。
        example = G1_DIR / "examples" / "temp-card-project"
        ex_before = snapshot(example)
        call = run_cli(
            "temp_cards.py", "--project-root", example, "--receipt", "回执.md", "--as-of", "2026-12-01"
        )
        self.assertEqual(call.returncode, 0, call.stderr)
        payload = json.loads(call.stdout)
        self.assertEqual(len(payload["due"]), 1)
        self.assertFalse(payload["can_move"])
        self.assertFalse(payload["notify_sent"])
        self.assertEqual(ex_before, snapshot(example))
        bad = run_cli(
            "temp_cards.py", "--project-root", root, "--receipt", "../逃逸.md", "--as-of", "2026-12-01"
        )
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(json.loads(bad.stdout)["status"], "input_error")
        for bad_args in (
            ["--project-root", root, "--as-of", "2026-12-01"],
            ["--project-root", root, "--receipt", "回执.md", "--as-of", "2026-13-01"],
        ):
            r = run_cli("temp_cards.py", *bad_args)
            self.assertEqual(r.returncode, 2)


class ReceiptInspectorTests(IsolatedCase):
    OLD_ROOT = r"E:\FictionalOldRoot\FictionalProject"
    D07_EVIDENCE = "本会话直接发布后来源区下载件与批准原件逐字节一致；此处使用同哈希批准原件"
    INDIRECT_EVIDENCE = "V2.3所载历史用户交接下载回读及验收记录；本地批准原件哈希复核"
    KEEP_EVIDENCE = "已有历史原件/逐字节备份，保持文件名与字节"

    def setUp(self):
        super().setUp()
        self.root = self.work / "project"
        self.root.mkdir()
        self.write("CURRENT.md", "# 虚构现行入口\n[现行](<现行/规则.md>)\n")
        self.write("现行/规则.md", "虚构现行")
        self.write("README.md", "虚构更新后")
        self.write("历史/06-V2.2.md", "虚构历史留存")
        self.write("历史/06-V2.2-备份.md", "虚构历史留存")
        self.write("D07.md", "虚构转入D07")
        self.write("AI2.md", "虚构转入AI2")
        self.write("存在于别处/06-V2.3.md", "虚构根同名不应猜测")
        self.rows = [
            self.row("历史/06-V2.2.md", self.KEEP_EVIDENCE),
            self.row("历史/06-V2.2-备份.md", self.KEEP_EVIDENCE),
            self.row("D07.md", self.D07_EVIDENCE),
            self.row("AI2.md", self.INDIRECT_EVIDENCE),
            self.row("CURRENT.md", "虚构同步方案第5项", content="虚构历史入口"),
            self.row("README.md", "虚构同步方案第5项", content="虚构历史README"),
            self.row("06-V2.3.md", self.D07_EVIDENCE, content="虚构根同名不应猜测"),
        ]

    def write(self, name: str, text: str) -> None:
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def row(self, name: str, evidence: str, content: str | None = None) -> dict:
        data = (self.root / name).read_bytes() if content is None else content.encode("utf-8")
        digest = sha(data)
        return {
            "Source": r"Z:\FictionalUnavailable\not-authorized-to-read.md",
            "Target": self.OLD_ROOT + "\\" + name.replace("/", "\\"),
            "Status": "新增",
            "Bytes": len(data),
            "ByteEqual": True,
            "SourceSHA256": digest,
            "TargetSHA256": digest,
            "Evidence": evidence,
            "Authorization": "用户确认执行同步方案",
        }

    def receipt(self, value: dict | None = None, name: str = "receipt.json", raw: str | None = None):
        if raw is not None:
            self.write(name, raw)
            return
        if value is None:
            value = {
                "Scope": receipt_inspector.ORIGINAL_CLOUD_EVIDENCE_SCOPE,
                "VerifiedAt": "2027-01-01T12:00:00+08:00",
                "OtherDevices": "未核验",
                "ProtectedFilesUnchanged": [],
                "Files": self.rows,
            }
        self.write(name, json.dumps(value, ensure_ascii=False))

    def call(
        self,
        filters: list[str] | None = None,
        receipt: str = "receipt.json",
        entry: str = "CURRENT.md",
        old_root: object = ...,
    ) -> dict:
        resolved_root = (
            PureWindowsPath(self.OLD_ROOT) if old_root is ... else old_root
        )
        return receipt_inspector.inspect(
            self.root,
            receipt,
            entry,
            resolved_root,
            filters,
        )

    def only(self, path: str, **kwargs) -> dict:
        return self.call(filters=[path], **kwargs)["results"][0]

    def test_files_mapping_keeps_history_backup_and_does_not_write(self):
        self.receipt()
        before = snapshot(self.root)
        result = self.call()
        self.assertEqual(before, snapshot(self.root))
        self.assertEqual(result["receipt_format"], "vault_sync_files")
        self.assertEqual(result["recorded_scope"], "local_vault")
        self.assertEqual(len(result["results"]), len(self.rows))
        self.assertFalse(result["can_move"])
        indexed = {item["path"]: item for item in result["results"]}
        for relative in ("历史/06-V2.2.md", "历史/06-V2.2-备份.md"):
            self.assertEqual(indexed[relative]["status"], "protected")
            self.assertEqual(indexed[relative]["local_digest"], "match")
            self.assertEqual(indexed[relative]["reason"], "recorded_historical_keep")

    def test_live_entry_protects_exact_link_even_not_in_receipt(self):
        self.rows = [self.rows[0]]
        self.receipt()
        self.assertEqual(self.only("现行/规则.md")["reason"], "referenced_by_entry")
        current = self.only("CURRENT.md")
        self.assertEqual(current["status"], "protected")
        self.assertEqual(current["reason"], "current_entry")

    def test_missing_target_not_resolved_by_basename_or_source(self):
        self.receipt()
        item = self.only("06-V2.3.md")
        self.assertEqual(item["status"], "needs_review")
        self.assertEqual(item["local_digest"], "missing")
        self.assertEqual(self.only("存在于别处/06-V2.3.md")["reason"], "not_in_receipt_or_entry")

    def test_readback_evidence_is_recorded_only_and_byte_match_is_local(self):
        self.receipt()
        item = self.only("D07.md")
        self.assertEqual(item["local_digest"], "match")
        self.assertEqual(item["release_evidence"], "recorded_project_readback")
        self.assertEqual(item["status"], "needs_review")
        self.assertEqual(self.only("AI2.md")["release_evidence"], "referenced_not_rechecked")
        self.rows[2]["Evidence"] = "拟发布，通过后再下载回读"
        self.receipt()
        item = self.only("D07.md")
        self.assertEqual(item["local_digest"], "match")
        self.assertEqual(item["release_evidence"], "not_established")

    def test_row_withdrawal_scope_changes_and_different_revision(self):
        for amendment in (
            {"Status": "已撤回"},
            {"Correction": "发布与回读已撤销"},
            {"Evidence": self.D07_EVIDENCE + "；更正：实际未发布或回读"},
        ):
            with self.subTest(amendment=amendment):
                prior = self.rows[2]
                try:
                    self.rows[2] = dict(prior, **amendment)
                    self.receipt()
                    self.assertEqual(self.only("D07.md")["release_evidence"], "not_established")
                finally:
                    self.rows[2] = prior
        self.receipt()
        data = json.loads((self.root / "receipt.json").read_text(encoding="utf-8"))
        data["Scope"] = "本机Vault；另一个虚构批次，仅在虚构主机核验"
        self.receipt(data)
        report = self.call()
        self.assertEqual(report["receipt_format"], "vault_sync_files")
        item = next(x for x in report["results"] if x["path"] == "D07.md")
        self.assertEqual(item["local_digest"], "match")
        self.assertEqual(item["release_evidence"], "not_established")
        data["Scope"] = "本机Vault；更正：本回执的云端发布回读结论已撤销，D07发布未发生"
        self.receipt(data)
        by_path = {x["path"]: x for x in self.call()["results"]}
        self.assertEqual(by_path["D07.md"]["local_digest"], "match")
        self.assertEqual(by_path["D07.md"]["release_evidence"], "not_established")
        self.assertEqual(by_path["历史/06-V2.2.md"]["status"], "protected")
        # 本地文件与回执版本不同：不得套用项目回读结论。
        self.write("D07.md", "虚构不同当前文件")
        self.receipt()
        item = self.only("D07.md")
        self.assertEqual(item["local_digest"], "mismatch")
        self.assertEqual(item["release_evidence"], "recorded_project_readback_different_revision")
        self.assertEqual(item["status"], "needs_review")

    def test_unknown_schema_malformed_json_and_duplicate_fields_fail_closed(self):
        self.receipt({"Date": "2027-01-01", "Files": [{"Target": "D07.md", "SHA256": "0" * 64}]})
        result = self.call()
        self.assertEqual(result["receipt_format"], "unsupported")
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["results"], [])
        self.receipt(raw='{"Files": [}')
        self.assertEqual(self.call()["receipt_format"], "unreadable")
        self.receipt(raw='{"Scope": "本机Vault；虚构", "Scope": "本机Vault；重复", "VerifiedAt": "2027-01-01T00:00:00+00:00", "OtherDevices": "", "ProtectedFilesUnchanged": [], "Files": []}')
        self.assertEqual(self.call()["receipt_format"], "unreadable")

    def test_wrong_root_parent_escape_and_explicit_recorded_root(self):
        self.rows[2]["Target"] = self.OLD_ROOT + r"-different\D07.md"
        self.rows[3]["Target"] = self.OLD_ROOT + r"\..\FictionalProject\AI2.md"
        self.receipt()
        rows = self.call()["results"]
        self.assertEqual(sum(x["reason"] == "recorded_target_not_mapped" for x in rows), 2)
        self.assertEqual(self.only("D07.md")["reason"], "not_in_receipt_or_entry")
        self.receipt()
        result = self.call(old_root=None)
        # old_root 显式传入 None 时，绝对 Target 不做任何历史猜测。
        self.assertTrue(
            all(x["reason"] == "recorded_target_not_mapped" for x in result["results"])
        )
        row = self.rows[0]
        row["Target"] = "历史/06-V2.2.md"
        self.rows = [row]
        self.receipt()
        self.assertEqual(
            self.only("历史/06-V2.2.md", old_root=PureWindowsPath(self.OLD_ROOT))["status"],
            "protected",
        )
        # 公开路径解析只接受规范项目相对路径。
        for bad in (
            "../outside.md",
            "C:/outside.md",
            "a/../b.md",
            "a.:b.md",
            "a /b.md",
            "/abs.md",
        ):
            self.assertIsNone(receipt_inspector.scoped_relative(bad), bad)
            self.assertEqual(
                self.call(filters=[bad])["results"][0]["reason"],
                "invalid_project_relative_path",
            )
        self.assertEqual(receipt_inspector.scoped_relative("a\\b.md"), "a/b.md")
        self.assertEqual(receipt_inspector.scoped_relative("a%20b.md"), "a%20b.md")

    def test_duplicates_malformed_evidence_and_changed_history(self):
        self.rows.append(dict(self.rows[2], Target=self.OLD_ROOT + r"\d07.md"))
        self.rows[3]["ByteEqual"] = "true"
        self.write("历史/06-V2.2.md", "虚构被修改的原件")
        self.receipt()
        self.assertEqual(self.only("D07.md")["reason"], "ambiguous_receipt_target")
        self.assertEqual(self.only("AI2.md")["local_digest"], "record_unconfirmed")
        old = self.only("历史/06-V2.2.md")
        self.assertEqual(old["status"], "needs_review")
        self.assertEqual(old["local_digest"], "mismatch")
        self.rows[1]["SourceSHA256"] = "a" * 64
        self.receipt()
        self.assertEqual(self.only("历史/06-V2.2-备份.md")["local_digest"], "record_unconfirmed")

    def test_comment_code_bare_wiki_and_explicit_wiki_entry_proof(self):
        self.write(
            "CURRENT.md",
            "# 虚构入口\n%% [藏起](<现行/规则.md>) %%\n[[规则]]\n```\n[代码](<现行/规则.md>)\n```\n",
        )
        self.receipt()
        self.assertEqual(self.only("现行/规则.md")["reason"], "not_in_receipt_or_entry")
        self.write("CURRENT.md", "# 虚构入口\n[[现行/规则.md]]\n")
        self.assertEqual(self.only("现行/规则.md")["reason"], "referenced_by_entry")

    def test_unreadable_entry_leaves_no_positive_disposition(self):
        self.receipt()
        result = self.call(entry="不存在-CURRENT.md")
        self.assertEqual(result["status"], "needs_review")
        self.assertTrue(all(item["status"] == "needs_review" for item in result["results"]))
        self.assertTrue(all(item["reason"] == "entry_unavailable" for item in result["results"]))

    def test_cli_example_and_exit_code(self):
        example = G1_DIR / "examples" / "receipt-project"
        before = snapshot(example)
        call = run_cli(
            "receipt_inspector.py", "--project-root", example, "--receipt", "receipt.json"
        )
        self.assertEqual(call.returncode, 0, call.stderr)
        report = json.loads(call.stdout)
        self.assertFalse(report["can_move"])
        self.assertTrue(all(x["status"] == "protected" for x in report["results"]))
        self.assertEqual(before, snapshot(example))
        bad = run_cli(
            "receipt_inspector.py", "--project-root", example, "--receipt", "../逃逸.json"
        )
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(json.loads(bad.stdout)["status"], "input_error")


class GapCheckTests(IsolatedCase):
    TODAY = date(2027, 1, 1)

    def setUp(self):
        super().setUp()
        self.vault = self.work / "Obsidian-Vault"
        self.vault.mkdir()
        self.write = self._write
        self.write("AI-POLICY.md", "虚构策略")
        self.write("10-项目/试验/README.md", "[CURRENT](CURRENT.md)\n")
        self.write("10-项目/试验/规范-V1.0.md", "---\nversion: V1.0\n---\n虚构旧规范\n")
        self.write("10-项目/试验/规范-V1.1.md", "---\nversion: V1.1\n---\n虚构新规范\n")
        self.write("10-项目/试验/CURRENT.md", self.current_line("规范-V1.0.md"))
        self.write("10-项目/试验/DECISIONS.md", "# 虚构决策\n")
        self.write("AI-INDEX.md", "[试验](10-项目/试验/README.md)\n")

    def _write(self, relative: str, text: str) -> None:
        p = self.vault / relative
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def current_line(self, name: str) -> str:
        return f"**现行依据｜虚构测试。** [正式](<{name}>) · [批准](DECISIONS.md)\n"

    def set_current(self, name: str) -> None:
        self.write("10-项目/试验/CURRENT.md", self.current_line(name))

    def approved_decisions(self) -> str:
        bid = "Sentinel_FICTIONAL_GUARD_01"
        return (
            "# 虚构决策\n## 新版批准\n"
            f"- 用户明确批准 {bid} 规范-V1.0.md → 规范-V1.1.md\n"
            f"- G1通用发布｜{bid}｜2026-12-23｜规范-V1.1.md｜规范-V1.0.md｜完整接替｜仅现行入口回读一致时生效\n"
        )

    def inspect(self, previous: dict | None, **kwargs) -> dict:
        return gap_check.inspect(self.vault, previous, today=self.TODAY, **kwargs)

    def check_record_chain(self, variant):
        folder = "10-项目/试验/"
        names = [f"04-阶段性决策记录-V1.{i}.md" for i in range(4)]

        def select(index):
            self.write(folder + "CURRENT.md", f"**现行依据｜示例。** [批准]({names[index]})\n")

        self.write(folder + names[0], "version: V1.0\n")
        select(0)
        base = self.inspect(None, init=True)["next_state"]
        self.assertEqual(list(base["trusted"]), ["试验"])
        history = ""
        for i in range(1, 4):
            batch = f"Sentinel_SAMPLE_{i}"
            proof = f"- 明确批准 {batch} {names[i-1]} → {names[i]}\n"
            if variant == "shared" and i == 1:
                proof = proof.rstrip() + f" Sentinel_SAMPLE_2 → {names[2]}\n"
            if variant == "shared" and i == 2:
                proof = ""
            history += (proof + f"- G1通用发布｜{batch}｜2026-12-2{i}｜"
                        f"{names[i]}｜{names[i-1]}｜完整接替\n")
            body = history
            if i == 2:
                if variant == "header":
                    body = ""
                elif variant == "receipt":
                    body = body.replace("2026-12-22", "2026-12-23")
                elif variant == "proof":
                    body = body.replace("明确批准 Sentinel_SAMPLE_2", "用户明确批准 Sentinel_SAMPLE_2")
            self.write(folder + names[i], f"version: V1.{i}\n" + body)
        select(3)
        before = snapshot(self.vault)
        report = self.inspect(base)
        self.assertEqual(snapshot(self.vault), before)
        self.assertFalse(report["state_written"])
        if variant == "valid":
            self.assertEqual(report["issues"], [])
            self.assertEqual(len(report["changes"]), 3)
            self.assertTrue(all(x["G1"]["可移出"] is False for x in report["changes"]))
        else:
            self.assertEqual(report["status"], "WARN")
            self.assertTrue(report["issues"])
            self.assertEqual(report["changes"], [])
            self.assertEqual(report["next_state"]["trusted"], base["trusted"])

    def test_versioned_record_chain(self):
        self.check_record_chain("valid")

    def test_history_header_without_receipt(self):
        self.check_record_chain("header")

    def test_history_must_match_both_receipt_and_proof(self):
        for variant in ("receipt", "proof"):
            with self.subTest(variant=variant):
                self.check_record_chain(variant)

    def test_batches_cannot_share_one_proof(self):
        self.check_record_chain("shared")

    def test_chain(self):
        base = self.inspect(None, init=True)["next_state"]
        folder = "10-项目/试验/"
        for n in (2, 3):
            self.write(folder + f"规范-V1.{n}.md", f"version: V1.{n}\n")
        self.write(folder + "CURRENT.md", self.current_line("规范-V1.3.md"))

        def step(a, b, batch, day):
            code = f"Sentinel_DEMO_{batch}"
            old, new = f"规范-V1.{a}.md", f"规范-V1.{b}.md"
            return (f"## 示例\n- 明确批准 {code} {old} → {new}\n"
                    f"- G1通用发布｜{code}｜2026-12-{day}｜{new}｜{old}｜完整接替\n")

        one, two, three = (step(n, n+1, n, 20+n) for n in range(3))
        valid = one + two + three
        for case, rows in {
            "valid": valid, "fork": valid + step(0, 3, 4, 24),
            "duplicate": one + step(1, 2, 0, 21) + three,
            "date": one + step(1, 2, 1, 19) + three,
            "reverse": step(0, 2, 0, 20) + step(2, 1, 1, 21) + step(1, 3, 2, 22),
            "missing": one + three, "denied": valid.replace("明确批准", "未批准"),
            "revoked": valid + "- 撤回 Sentinel_DEMO_2\n",
            "order": two + one + three,
            "future": valid.replace("2026-12-22", "2028-01-01"),
            "original": valid,
        }.items():
            with self.subTest(case=case):
                if case == "original":
                    (self.vault / folder / "规范-V1.2.md").unlink()
                    rows = valid
                self.write(folder + "DECISIONS.md", rows)
                report = self.inspect(base)
                self.assertFalse(report["state_written"])
                if case == "valid":
                    self.assertEqual(report["issues"], [])
                    self.assertEqual(len(report["changes"]), 3)
                    self.assertTrue(all(x["G1"]["可移出"] is False for x in report["changes"]))
                else:
                    self.assertTrue(report["issues"])
                    self.assertEqual(report["changes"], [])
                    self.assertEqual(report["next_state"]["trusted"], base["trusted"])

    def test_baseline_body_update_manual_bypass_and_no_writes(self):
        before = snapshot(self.vault)
        base = self.inspect(None, init=True)
        self.assertEqual(base["status"], "BASELINE")
        self.assertEqual(base["issues"], [])
        state = base["next_state"]
        self.assertFalse(base["state_written"])
        self.assertEqual(before, snapshot(self.vault))
        # 仅更新日常正文，不改现行行与版本：不应产生变更。
        current = self.vault / "10-项目/试验/CURRENT.md"
        current.write_text(current.read_text(encoding="utf-8") + "\n日常进度更新\n", encoding="utf-8")
        after_body = snapshot(self.vault)
        report = self.inspect(state)
        self.assertEqual(report["status"], "CHECKED")
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["changes"], [])
        self.assertEqual(after_body, snapshot(self.vault))
        # 未经批准切换现行指针：缺回执待核，且不更新基线。
        self.set_current("规范-V1.1.md")
        before_guard = snapshot(self.vault)
        report = self.inspect(report["next_state"])
        self.assertEqual(report["issues"][0]["kind"], "MISSING_RECEIPT")
        self.assertEqual(report["next_state"]["trusted"], state["trusted"])
        self.assertEqual(before_guard, snapshot(self.vault))
        report2 = self.inspect(report["next_state"])
        self.assertTrue(report2["issues"])
        self.assertFalse(report2["new_alert"])
        self.assertFalse(report2["changes"][0]["G1"]["可移出"] if report2["changes"] else False)

    def test_approved_receipt_no_repeat_and_guard_readonly(self):
        state = self.inspect(None, init=True)["next_state"]
        self.set_current("规范-V1.1.md")
        pending = self.inspect(state)
        self.assertEqual(pending["issues"][0]["kind"], "MISSING_RECEIPT")
        self.write("10-项目/试验/DECISIONS.md", self.approved_decisions())
        before = snapshot(self.vault)
        report = self.inspect(pending["next_state"])
        self.assertEqual(report["issues"], [])
        self.assertEqual(len(report["changes"]), 1)
        self.assertFalse(report["changes"][0]["G1"]["可移出"])
        self.assertEqual(report["status"], "CHECKED")
        self.assertEqual(before, snapshot(self.vault))
        repeat = self.inspect(report["next_state"])
        self.assertEqual(repeat["changes"], [])
        self.assertEqual(repeat["issues"], [])
        self.assertEqual(before, snapshot(self.vault))

    def test_anchor_loss_mirror_conflict_and_missing_target(self):
        state = self.inspect(None, init=True)["next_state"]
        (self.vault / "10-项目/试验/CURRENT.md").write_text("# 虚构日常\n", encoding="utf-8")
        report = self.inspect(state)
        self.assertEqual(report["issues"][0]["kind"], "ANCHOR_LOST")
        self.assertEqual(report["next_state"]["trusted"], state["trusted"])
        self.set_current("规范-V1.0.md")
        self.write(
            "10-项目/试验/README.md",
            "current_spec: V1.0\n[CURRENT](CURRENT.md)\n",
        )
        self.write(
            "10-项目/试验/CURRENT.md",
            "current_spec: V1.1\n" + self.current_line("规范-V1.0.md"),
        )
        report = self.inspect(state)
        self.assertTrue(any(i["kind"] == "MIRROR_CONFLICT" for i in report["issues"]))
        # 恢复镜像字段，然后切换到不存在的版本文件。
        self.write("10-项目/试验/README.md", "[CURRENT](CURRENT.md)\n")
        self.set_current("规范-V9.0.md")
        report = self.inspect(state)
        self.assertTrue(report["issues"])
        self.assertEqual(report["next_state"]["trusted"], state["trusted"])

    def test_unsupported_encoded_historical_link_and_new_project_enrollment(self):
        state = self.inspect(None, init=True)["next_state"]
        self.assertEqual(state["trusted"].keys(), {"试验"})
        # 未知/固定名项目与编码登记名只作为未覆盖，不做全库扫描。
        self.write("10-项目/英语/README.md", "固定入口")
        self.write("10-项目/英语/CURRENT.md", "# 虚构学习状态\n")
        self.write("10-项目/AI 训练/README.md", "固定名")
        self.write("10-项目/AI 训练/CURRENT.md", "# 虚构学习状态\n")
        self.write(
            "AI-INDEX.md",
            "[试验](10-项目/试验/README.md)\n"
            "[英语](10-项目/英语/README.md)\n"
            "[AI训练](10-项目/AI%20训练/README.md)\n",
        )
        # 历史整改回读链接不破坏现行版本识别。
        self.write(
            "10-项目/试验/CURRENT.md",
            self.current_line("规范-V1.0.md").replace(
                " · [批准]", " · [整改回读 V2.5.4](<整改回执-V2.5.4.md>) · [批准]"
            ),
        )
        report = self.inspect(state)
        self.assertEqual(report["issues"], [])
        self.assertEqual(set(report["covered"]), {"试验"})
        self.assertEqual(set(report["unsupported"]), {"英语", "AI 训练"})
        state = report["next_state"]
        # 新登记且有明确批准记录的项目可自动纳入首见基线。
        self.write("10-项目/新建/README.md", "[CURRENT](CURRENT.md)\n")
        self.write("10-项目/新建/DECISIONS.md", "# 初始批准：虚构接入\n")
        self.write("10-项目/新建/规则-V1.0.md", "---\nversion: V1.0\n---\n虚构\n")
        self.write("10-项目/新建/规则-V1.1.md", "---\nversion: V1.1\n---\n虚构\n")
        self.write(
            "10-项目/新建/CURRENT.md",
            "**现行依据｜新项目。** [规则 V1.0](<规则-V1.0.md>) · [批准](DECISIONS.md)\n",
        )
        index_text = (self.vault / "AI-INDEX.md").read_text(encoding="utf-8")
        self.write("AI-INDEX.md", index_text + "[新建](10-项目/新建/README.md)\n")
        added = self.inspect(state)
        self.assertEqual(added["issues"], [])
        self.assertEqual(added["enrolled"], ["新建"])
        self.assertIn("新建", added["next_state"]["trusted"])
        # 新项目未经批准切换仍待核。
        self.write(
            "10-项目/新建/CURRENT.md",
            "**现行依据｜新项目。** [规则 V1.1](<规则-V1.1.md>) · [批准](DECISIONS.md)\n",
        )
        bypass = self.inspect(added["next_state"])
        self.assertTrue(any(i["project"] == "新建" and i["kind"] == "MISSING_RECEIPT" for i in bypass["issues"]))
        self.assertEqual(
            bypass["next_state"]["trusted"]["新建"],
            added["next_state"]["trusted"]["新建"],
        )
        # 从登记移除不静默丢弃基线；重新加入不重置。
        self.write("AI-INDEX.md", index_text)
        removed = self.inspect(bypass["next_state"])
        self.assertIn("新建", removed["next_state"]["trusted"])
        self.assertTrue(any(i["kind"] == "PROJECT_NOT_REGISTERED" for i in removed["issues"]))
        self.write("AI-INDEX.md", index_text + "[新建](10-项目/新建/README.md)\n")
        readded = self.inspect(removed["next_state"])
        self.assertTrue(any(i["project"] == "新建" and i["kind"] == "MISSING_RECEIPT" for i in readded["issues"]))

    def test_path_escape_is_unverified_and_cli_examples_readonly(self):
        state = self.inspect(None, init=True)["next_state"]
        self.write(
            "AI-INDEX.md",
            "[试验](10-项目/试验/README.md)\n"
            "[逃逸](10-项目/../README.md)\n"
            "[冒号](10-项目/a:b/README.md)\n",
        )
        outside_before = snapshot(self.work)
        report = self.inspect(state)
        kinds = [i["kind"] for i in report["issues"]]
        self.assertGreaterEqual(kinds.count("SOURCE_UNVERIFIED"), 2)
        self.assertEqual(outside_before, snapshot(self.work))
        # CLI 示例：只读 probe 与基线查漏。
        example = G1_DIR / "examples" / "gap-check-vault"
        ex_before = snapshot(example)
        probe = run_cli("gap_check.py", "--root", example, "--probe", "--today", "2027-01-01")
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(json.loads(probe.stdout)["status"], "PROBE_ONLY")
        check = run_cli(
            "gap_check.py",
            "--root",
            example,
            "--baseline",
            G1_DIR / "examples" / "gap-baseline.json",
            "--today",
            "2027-01-01",
        )
        self.assertEqual(check.returncode, 0, check.stderr)
        data = json.loads(check.stdout)
        self.assertEqual(data["status"], "CHECKED")
        self.assertFalse(data["state_written"])
        self.assertEqual(ex_before, snapshot(example))
        bad = run_cli(
            "gap_check.py", "--root", example, "--probe", "--init", "--today", "2027-01-01"
        )
        self.assertEqual(bad.returncode, 2)


class ReleaseApplyTests(IsolatedCase):
    TODAY = date(2027, 1, 1)

    def setup_project(self, name: str, style: str = "simple", bom: bool = False):
        root = self.work / name
        root.mkdir()
        old, new = "报名规则-V1.0.md", "报名规则-V1.1.md"
        ov, nv = "V1.0", "V1.1"
        for path, ver in ((old, ov), (new, nv)):
            self.write(root / path, f"---\nversion: {ver}\n---\n# 虚构规则 {ver}\n")
        dec = "DECISIONS.md"
        if style == "kb":
            dec = "04-阶段性决策记录-V1.5.17.md"
        approval = "Sentinel_FICTIONAL_RELEASE_01"
        aline = f"- 用户明确批准新版完整接替：{new}；直接前版：{old}；{approval}"
        self.write(root / dec, "# 虚构决策\n" + aline + "\n")
        line = f"**现行依据｜模拟。** [报名规则 {ov}](<{old}>) · [批准](<{dec}>)"
        current_text = line + "\n历史追溯：[旧原件](<" + old + ">)\n"
        if style == "kb":
            line = f"- **现行依据**：[{ov}]({old})、[DECISIONS]({dec})"
            current_text = line + "\n历史追溯：[旧原件](<" + old + ">)\n"
            self.write(root / "README.md", f"current_spec: {ov}\n当前正式依据为[{ov}]({old})\n")
        else:
            self.write(root / "README.md", "[CURRENT](CURRENT.md)\n")
        if bom:
            (root / "CURRENT.md").write_bytes(b"\xef\xbb\xbf" + current_text.encode("utf-8"))
        else:
            self.write(root / "CURRENT.md", current_text)
        anchors = [{"file": "CURRENT.md", "kind": "link", "family": 0, "before": line}]
        if style == "kb":
            anchors.extend(
                [
                    {"file": "README.md", "kind": "metadata", "family": 0, "before": f"current_spec: {ov}"},
                    {
                        "file": "README.md",
                        "kind": "link",
                        "family": 0,
                        "before": f"当前正式依据为[{ov}]({old})",
                    },
                ]
            )
        touched = {x["file"] for x in anchors} | {dec, old, new, "README.md", "CURRENT.md"}
        touched = {x for x in touched if (root / x).exists()}
        req = {
            "project": "虚构报名",
            "approval_id": approval,
            "approval_line": aline,
            "approval_file": dec,
            "changes": [
                {"old": old, "new": new, "old_version": ov, "new_version": nv}
            ],
            "anchors": anchors,
            "expected": {x: sha((root / x).read_bytes()) for x in touched},
        }
        backup = self.work / (name + "-backup")
        backup.mkdir()
        return root, req, backup

    def test_community_apply_and_inspect(self):
        vault = self.work / "vault"
        shutil.copytree(REPO_ROOT / "vault", vault)
        root = vault / "projects/community"
        base = gap_check.inspect(vault, None, today=self.TODAY, init=True, layout="community")
        self.assertEqual(base["covered"], ["community"])
        old, new = "docs/registration-v0.2.md", "docs/registration-v0.3.md"
        self.write(root / new, "version: v0.3\n")
        decision = root / "DECISIONS.md"
        original = decision.read_text(encoding="utf-8")
        line = f"- 明确批准 D-003 {old} → {new}"
        anchors = []
        for filename in ("CURRENT.md", "README.md"):
            rows = (root / filename).read_text(encoding="utf-8").splitlines()
            before = next(row for row in rows if "](" + old + ")" in row)
            anchors.append(dict(file=filename, before=before, family=0, kind="link"))
        req = dict(layout="community", approval_id="D-003", approval_file="DECISIONS.md",
                   changes=[dict(old=old, new=new, old_version="v0.2", new_version="v0.3")],
                   anchors=anchors)
        backup = self.work / "backup"
        backup.mkdir()
        for text in (line.replace("D-003", "D-0030"), line.replace("明确", "未明确"), line):
            req["approval_line"] = text
            self.write(decision, original + "\n## 示例\n" + text + "\n## 其他\n")
            req["expected"] = {f: sha((root / f).read_bytes()) for f in
                               (old, new, "CURRENT.md", "README.md", "DECISIONS.md")}
            if text != line:
                with self.assertRaises(ValueError):
                    release_apply.publish(root, req, apply=False, today=self.TODAY)
        release_apply.publish(root, req, apply=True, today=self.TODAY, backup_root=backup)
        report = gap_check.inspect(vault, base["next_state"], today=self.TODAY, layout="community")
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["changes"][0]["new"], new)

    def test_dryrun_apply_receipt_and_preservation(self):
        for style, bom in (("simple", False), ("kb", True)):
            with self.subTest(style=style):
                root, req, backup = self.setup_project("p-" + style, style=style, bom=bom)
                before = snapshot(root)
                plan = release_apply.publish(root, req, apply=False, today=self.TODAY)
                self.assertEqual(plan["status"], "CHECKED")
                self.assertFalse(plan["G1_preview"][0]["可移出"])
                self.assertEqual(before, snapshot(root))
                done = release_apply.publish(
                    root, req, apply=True, backup_root=backup, today=self.TODAY
                )
                self.assertEqual(done["status"], "PUBLISHED")
                current_bytes = (root / "CURRENT.md").read_bytes()
                if bom:
                    self.assertTrue(current_bytes.startswith(b"\xef\xbb\xbf"))
                current_text = current_bytes.decode("utf-8-sig")
                self.assertIn("报名规则-V1.1.md", current_text)
                self.assertIn("报名规则-V1.0.md", current_text.splitlines()[1])
                self.assertTrue((root / req["changes"][0]["old"]).exists())
                self.assertTrue((root / req["changes"][0]["new"]).exists())
                dec_text = (root / req["approval_file"]).read_text(encoding="utf-8")
                self.assertIn("G1通用发布｜", dec_text)
                self.assertIn("完整接替", dec_text)
                self.assertIn(req["approval_line"], dec_text)
                if style == "kb":
                    readme = (root / "README.md").read_text(encoding="utf-8")
                    self.assertIn("current_spec: V1.1", readme)
                    self.assertIn(f"[V1.1]({req['changes'][0]['new']})", readme)
                # 原件备份逐字节保留。
                saved = next(p for p in (backup / "G1-通用发布").iterdir() if p.is_dir())
                backup_bytes = {p.read_bytes() for p in saved.iterdir() if p.is_file()}
                backed_up = {req["approval_file"], "CURRENT.md"}
                if style == "kb":
                    backed_up.add("README.md")
                for relative in backed_up:
                    self.assertIn(before[relative][1], backup_bytes)
                # 旧/新文档未移动、未删除、未被改写。
                for relative in (req["changes"][0]["old"], req["changes"][0]["new"]):
                    self.assertEqual(before[relative][1], (root / relative).read_bytes())
                # 重复发布失败且不再改文件。
                snapshot_after = snapshot(root)
                with self.assertRaises(ValueError):
                    release_apply.publish(root, req, apply=True, backup_root=backup, today=self.TODAY)
                self.assertEqual(snapshot_after, snapshot(root))

    def test_negative_cases_do_not_write(self):
        root, base_req, backup = self.setup_project("negative")
        for alter in (
            "missing_line",
            "stale_hash",
            "duplicate_anchor",
            "traversal",
            "absolute",
            "backslash",
            "percent",
            "stable",
            "ambiguous",
            "negated_approval",
            "newline_approval",
            "bad_approval_file",
            "diff_parent",
            "missing_expected",
            "version_order",
            "version_name_mismatch",
            "approval_missing_new",
            "existing_receipt",
        ):
            with self.subTest(alter=alter):
                q = copy.deepcopy(base_req)
                snap = snapshot(root)
                if alter == "missing_line":
                    q["approval_line"] = "无批准"
                elif alter == "stale_hash":
                    q["expected"]["CURRENT.md"] = "0" * 64
                elif alter == "duplicate_anchor":
                    q["anchors"] += q["anchors"]
                elif alter == "traversal":
                    q["changes"][0]["new"] = "../other.md"
                elif alter == "absolute":
                    q["changes"][0]["new"] = "/other.md"
                elif alter == "backslash":
                    q["changes"][0]["new"] = "子目录\\报名规则-V1.1.md"
                elif alter == "percent":
                    q["changes"][0]["new"] = "报名规则-V1.1%.md"
                elif alter == "stable":
                    q["changes"][0]["new"] = q["changes"][0]["old"]
                elif alter == "ambiguous":
                    q["anchors"][0]["before"] = "不存在的现行锚点"
                elif alter == "negated_approval":
                    q["approval_line"] = "- 尚未批准 " + q["approval_id"] + " 完整接替"
                elif alter == "newline_approval":
                    q["approval_line"] = q["approval_line"] + "\n- 第二行"
                elif alter == "bad_approval_file":
                    q["approval_file"] = "notes.md"
                elif alter == "diff_parent":
                    q["changes"][0]["old"] = "子目录/" + q["changes"][0]["old"]
                    q["approval_line"] = q["approval_line"].replace(
                        q["changes"][0]["old"], q["changes"][0]["old"]
                    )
                    q["approval_line"] += " " + q["changes"][0]["old"]
                elif alter == "missing_expected":
                    q["expected"].pop("CURRENT.md")
                elif alter == "version_order":
                    q["changes"][0]["new_version"] = "V0.9"
                elif alter == "version_name_mismatch":
                    q["changes"][0]["new_version"] = "V1.2"
                elif alter == "approval_missing_new":
                    q["approval_line"] = q["approval_line"].replace("报名规则-V1.1.md", "其他文件.md")
                    # 保持批准编号与“明确批准”，但旧/新文件未完整列出。
                elif alter == "existing_receipt":
                    pass
                if alter == "existing_receipt":
                    # 先成功发布一次，再用同一批准重复请求。
                    release_apply.publish(root, base_req, apply=True, backup_root=backup, today=self.TODAY)
                    snap2 = snapshot(root)
                    with self.assertRaises(ValueError):
                        release_apply.publish(root, base_req, apply=True, backup_root=backup, today=self.TODAY)
                    self.assertEqual(snap2, snapshot(root))
                    # 恢复供后续测试无影响（本用例最后一步）。
                    continue
                with self.assertRaises(ValueError, msg=alter):
                    release_apply.publish(root, q, apply=True, backup_root=backup, today=self.TODAY)
                self.assertEqual(snap, snapshot(root), alter)

    def test_failure_rollback_preview_failure_lock_and_backup_location(self):
        root, req, backup = self.setup_project("rollback", style="kb")
        snap = snapshot(root)
        original_replace = os.replace

        def fail_current(src, dst):
            if Path(dst) == root / "CURRENT.md":
                raise OSError("模拟 CURRENT 写入失败")
            return original_replace(src, dst)

        with mock.patch.object(release_apply.os, "replace", side_effect=fail_current):
            with self.assertRaises(OSError):
                release_apply.publish(root, req, apply=True, backup_root=backup, today=self.TODAY)
        self.assertEqual({k: v[1] for k, v in snap.items()}, contents(root))
        self.assertFalse((backup / "G1-通用发布" / "正在发布.lock").exists())
        self.assertFalse(any(p.name.startswith(".g1-") for p in root.iterdir()))
        # 预检守卫失败：不写入、不创建备份事务。
        with mock.patch.object(
            release_apply, "readonly_preview", side_effect=ValueError("模拟预检失败")
        ):
            with self.assertRaises(ValueError):
                release_apply.publish(root, req, apply=True, backup_root=backup, today=self.TODAY)
        self.assertEqual({k: v[1] for k, v in snap.items()}, contents(root))
        # 备份目录不得位于项目内。
        inside = root / "内部备份"
        inside.mkdir()
        with self.assertRaises(ValueError):
            release_apply.publish(root, req, apply=True, backup_root=inside, today=self.TODAY)
        self.assertEqual({k: v[1] for k, v in snap.items()}, contents(root))
        # 已有事务锁时失败，不改项目。
        safe_dir = backup / "G1-通用发布"
        safe_dir.mkdir(exist_ok=True)
        lock = safe_dir / "正在发布.lock"
        lock.write_text("locked", encoding="ascii")
        with self.assertRaises(OSError):
            release_apply.publish(root, req, apply=True, backup_root=backup, today=self.TODAY)
        lock.unlink()
        self.assertEqual({k: v[1] for k, v in snap.items()}, contents(root))

    def test_third_party_update_not_overwritten_on_rollback(self):
        root, req, backup = self.setup_project("third-party-rollback", style="kb")
        af = req["approval_file"]
        approval_path = root / af
        original_replace = os.replace
        third_party_bytes = b"# third party concurrent edit\n"

        def tamper_approval_then_fail_current(src, dst):
            if Path(dst) == root / "CURRENT.md":
                approval_path.write_bytes(third_party_bytes)
                raise OSError("模拟 CURRENT 写入失败")
            return original_replace(src, dst)

        with mock.patch.object(release_apply.os, "replace", side_effect=tamper_approval_then_fail_current):
            with self.assertRaisesRegex(ValueError, "人工恢复项.*" + re.escape(af)):
                release_apply.publish(root, req, apply=True, backup_root=backup, today=self.TODAY)
        self.assertEqual(approval_path.read_bytes(), third_party_bytes)
        self.assertFalse((backup / "G1-通用发布" / "正在发布.lock").exists())

    def test_third_party_update_during_rollback_fsync_not_overwritten(self):
        root, req, backup = self.setup_project("third-party-fsync-rollback", style="kb")
        af = req["approval_file"]
        approval_path = root / af
        original_replace = os.replace
        original_fsync = os.fsync
        third_party_bytes = b"# third party edit during rollback fsync\n"
        state = {"rollback_active": False, "injected": False}

        def fail_current(src, dst):
            if Path(dst) == root / "CURRENT.md":
                state["rollback_active"] = True
                raise OSError("模拟 CURRENT 写入失败")
            return original_replace(src, dst)

        def fsync_then_tamper(fd):
            original_fsync(fd)
            if state["rollback_active"] and not state["injected"]:
                state["injected"] = True
                approval_path.write_bytes(third_party_bytes)

        with mock.patch.object(release_apply.os, "replace", side_effect=fail_current):
            with mock.patch.object(release_apply.os, "fsync", side_effect=fsync_then_tamper):
                with self.assertRaisesRegex(ValueError, "人工恢复项.*" + re.escape(af)):
                    release_apply.publish(root, req, apply=True, backup_root=backup, today=self.TODAY)
        self.assertTrue(state["injected"])
        self.assertEqual(approval_path.read_bytes(), third_party_bytes)
        self.assertFalse(any(p.name.startswith(".g1-") for p in root.iterdir()))
        self.assertFalse((backup / "G1-通用发布" / "正在发布.lock").exists())

    def test_path_helpers_and_cli_example_apply_copy(self):
        root, req, backup = self.setup_project("helpers")
        for bad in (
            "../x.md",
            "/x.md",
            "a\\b.md",
            "C:/x.md",
            "a%20b.md",
            "a#b.md",
            "a?.md",
            "a/./b.md",
            "a:b.md",
            "x.txt",
        ):
            with self.assertRaises(ValueError, msg=bad):
                release_apply.rel(root, bad)
        # CLI：复制虚构样例到隔离目录后做预检与启用。
        copy_root = self.work / "example-copy"
        shutil.copytree(G1_DIR / "examples" / "release-project", copy_root)
        request_path = copy_root / "release-request.json"
        # 复制后的请求仍指向同一工作目录内相对文件，指纹不变。
        cli_backup = self.work / "example-backup"
        cli_backup.mkdir()
        dry = run_cli(
            "release_apply.py",
            "--root",
            copy_root,
            "--request",
            request_path,
            "--today",
            "2027-01-01",
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(json.loads(dry.stdout)["status"], "CHECKED")
        apply_no_backup = run_cli(
            "release_apply.py",
            "--root",
            copy_root,
            "--request",
            request_path,
            "--today",
            "2027-01-01",
            "--apply",
        )
        self.assertEqual(apply_no_backup.returncode, 2)
        applied = run_cli(
            "release_apply.py",
            "--root",
            copy_root,
            "--request",
            request_path,
            "--today",
            "2027-01-01",
            "--apply",
            "--backup-root",
            cli_backup,
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(json.loads(applied.stdout)["status"], "PUBLISHED")
        self.assertIn("报名规则-V1.1.md", (copy_root / "CURRENT.md").read_text(encoding="utf-8"))


class RehearsalTests(IsolatedCase):
    def build(self, name: str, **kwargs) -> tuple[Path, Path, Path]:
        r = self.work / name
        p = r / "project"
        (p / "版本").mkdir(parents=True)
        (p / "索引").mkdir()
        files = [p / f"版本/说明 V1.{i}.md" for i in range(4)]
        for i, f in enumerate(files):
            f.write_text(f"# 说明 V1.{i}", encoding="utf-8")
        copy_path = r / "restore.md"
        copy_path.write_bytes(files[0].read_bytes())
        link = lambda i: f"[说明 V1.{i}](<版本/说明 V1.{i}.md>)"
        (p / "CURRENT.md").write_text("现行：" + link(3), encoding="utf-8")
        rows: list[str] = []
        for i in range(4):
            rows.append(f"批准：{link(i)}")
            rows.append(f"已回读：{link(i)}；SHA256={sha(files[i].read_bytes())}")
            if i:
                verb = "部分承接" if i == 1 and kwargs.get("partial") else "完整接替"
                rows.append(f"{verb}：{link(i-1)} → {link(i)}")
        if kwargs.get("unread"):
            rows = [x for x in rows if not x.startswith("已回读：[说明 V1.3]")]
        if kwargs.get("tampered"):
            files[3].write_text("虚构：回读后被改", encoding="utf-8")
        if kwargs.get("wrong_copy"):
            copy_path.write_text("虚构不同副本", encoding="utf-8")
        if kwargs.get("copy_inside"):
            copy_path = p / "copy.md"
            copy_path.write_bytes(files[0].read_bytes())
        if kwargs.get("ambiguous"):
            (p / "旁支").mkdir()
            (p / "旁支/说明 V1.0.md").write_bytes(files[0].read_bytes())
            refs = "仍作为失败回退：[[说明 V1.0]]\n"
        elif kwargs.get("refs") == "fallback":
            refs = "仍作为失败回退：[说明](<../版本/说明 V1.0.md#恢复>)\n"
        elif kwargs.get("refs") == "unresolved":
            refs = "依赖尚未核实：[说明](<../版本/说明 V1.0.md>)\n"
        elif kwargs.get("refs") == "escape":
            refs = "历史留档：[说明](<../../outside.md>)\n"
        else:
            refs = "历史留档：[说明](<../版本/说明 V1.0.md>)\n"
        (p / "发布回执.md").write_text("\n".join(rows) + "\n", encoding="utf-8")
        (p / "索引/回查.md").write_text("## 历史记录\n" + refs, encoding="utf-8")
        if kwargs.get("missing_current"):
            (p / "CURRENT.md").write_text("# 无现行\n", encoding="utf-8")
        return p, copy_path, files[0]

    def run_case(self, name: str, target: str | None = None, scope: bool = True, **kwargs) -> dict:
        p, copy_path, file0 = self.build(name, **kwargs)
        before = snapshot(self.work / name)
        out = rehearsal.assess(
            p,
            target or "版本/说明 V1.0.md",
            copy_path,
            scope_confirmed=scope,
        )
        self.assertFalse(out["can_move"])
        self.assertEqual(before, snapshot(self.work / name))
        return out

    def test_source_equivalent_cases(self):
        cases = (
            ({"name": "clean"}, "CANDIDATE", "synthetic_human_review_only"),
            ({"name": "fallback", "refs": "fallback"}, "KEEP", "active_fallback"),
            ({"name": "unresolved", "refs": "unresolved"}, "REVIEW", "unresolved_reference"),
            ({"name": "partial", "partial": True}, "REVIEW", "release_statement_unconfirmed"),
            ({"name": "unread", "unread": True}, "REVIEW", "replacement_conflict"),
            ({"name": "tampered", "tampered": True}, "REVIEW", "readback_unconfirmed"),
            ({"name": "wrong_copy", "wrong_copy": True}, "REVIEW", "copy_unconfirmed"),
            ({"name": "ambiguous", "ambiguous": True}, "REVIEW", "unsupported_markup"),
        )
        for kwargs, want, reason in cases:
            with self.subTest(name=kwargs["name"]):
                name = kwargs.pop("name")
                out = self.run_case(name, **kwargs)
                self.assertEqual(out["status"], want)
                self.assertEqual(out["reason"], reason)

    def test_scope_escape_recent_and_cli_example(self):
        out = self.run_case("partial-scope", scope=False)
        self.assertEqual((out["status"], out["reason"]), ("REVIEW", "partial_scope"))
        out = self.run_case("escape", refs="escape")
        self.assertEqual((out["status"], out["reason"]), ("REVIEW", "outside_document_scope"))
        out = self.run_case("recent", target="版本/说明 V1.2.md")
        self.assertEqual((out["status"], out["reason"]), ("KEEP", "recent_confirmed"))
        p, copy_path, _ = self.build("not-in-chain")
        self.write(p / "版本/其他 V1.0.md", "# 虚构其他版本\n")
        out = rehearsal.assess(
            p, "版本/其他 V1.0.md", copy_path, scope_confirmed=True
        )
        self.assertEqual((out["status"], out["reason"]), ("REVIEW", "replacement_unconfirmed"))
        out = self.run_case("missing-current", missing_current=True)
        self.assertEqual((out["status"], out["reason"]), ("REVIEW", "unique_current_missing"))
        out = self.run_case("copy-inside", copy_inside=True)
        self.assertEqual((out["status"], out["reason"]), ("REVIEW", "copy_unconfirmed"))
        p, copy_path, file0 = self.build("target-escape")
        before = snapshot(self.work / "target-escape")
        outside = rehearsal.assess(p, "../outside.md", copy_path, scope_confirmed=True)
        self.assertEqual((outside["status"], outside["reason"]), ("REVIEW", "outside_document_scope"))
        self.assertEqual(before, snapshot(self.work / "target-escape"))
        # CLI 示例可只读调用。
        example = G1_DIR / "examples"
        ex_before = snapshot(example)
        call = run_cli(
            "rehearsal.py",
            "--root",
            example / "rehearsal-project",
            "--target",
            "版本/说明 V1.0.md",
            "--copy",
            example / "rehearsal-copy.md",
            "--scope-confirmed",
        )
        self.assertEqual(call.returncode, 0, call.stderr)
        data = json.loads(call.stdout)
        self.assertEqual(data["status"], "CANDIDATE")
        self.assertFalse(data["can_move"])
        self.assertEqual(ex_before, snapshot(example))


class GuardStateTests(IsolatedCase):
    def _build_vault(self, name: str) -> Path:
        vault = self.work / name
        shutil.copytree(G1_DIR / "examples" / "gap-check-vault", vault)
        return vault

    def test_init_no_reset_dedup_recovery_and_corrupt_stop(self):
        vault = self._build_vault("vault")
        state_file = self.work / "guard-state.json"

        # 1) --init creates state file
        out_init, code_init = guard_state.run_guard_state(
            str(vault), str(state_file), "2027-01-01", init=True
        )
        self.assertEqual(code_init, 0)
        self.assertEqual(out_init["status"], "BASELINE")
        self.assertTrue(out_init["state_written"])
        self.assertFalse(out_init["new_alert_means_delivery"])
        self.assertFalse(out_init["can_move"])
        init_bytes = state_file.read_bytes()

        # 2) Second --init refuses and keeps original file unchanged
        out_dup, code_dup = guard_state.run_guard_state(
            str(vault), str(state_file), "2027-01-02", init=True
        )
        self.assertEqual(code_dup, 2)
        self.assertEqual(out_dup["reason"], "STATE_ALREADY_EXISTS")
        self.assertEqual(state_file.read_bytes(), init_bytes)

        # 3) Inject broken/missing anchor -> first alert new_alert=True, trusted baseline preserved
        proj = vault / "10-项目" / "虚构报名"
        cur = proj / "CURRENT.md"
        orig_cur = cur.read_text(encoding="utf-8")
        cur.write_text(orig_cur.replace("报名说明-V1.1.md", "报名说明-V9.9.md"), encoding="utf-8")

        out_a1, code_a1 = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-03")
        self.assertEqual(code_a1, 1)
        self.assertTrue(out_a1["new_alert"])
        self.assertTrue(out_a1["issues"])
        saved_after_a1 = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertIn("V1.1", json.dumps(saved_after_a1["trusted"], ensure_ascii=False))

        # 4) Same alert again -> new_alert=False (dedup)
        out_a2, code_a2 = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-04")
        self.assertEqual(code_a2, 1)
        self.assertFalse(out_a2["new_alert"])

        # 5) Recover -> CHECKED, then recur -> new_alert=True again
        cur.write_text(orig_cur, encoding="utf-8")
        out_ok, code_ok = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-05")
        self.assertEqual(code_ok, 0)
        self.assertEqual(out_ok["status"], "CHECKED")
        self.assertFalse(out_ok["new_alert"])

        cur.write_text(orig_cur.replace("报名说明-V1.1.md", "报名说明-V9.9.md"), encoding="utf-8")
        out_re, code_re = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-06")
        self.assertEqual(code_re, 1)
        self.assertTrue(out_re["new_alert"])
        cur.write_text(orig_cur, encoding="utf-8")

        # 6) Replace failure keeps previous state file intact
        valid_bytes = state_file.read_bytes()
        with mock.patch.object(guard_state.os, "replace", side_effect=OSError("disk error")):
            out_wf, code_wf = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-07")
        self.assertEqual(code_wf, 2)
        self.assertEqual(out_wf["reason"], "STATE_WRITE_FAILED")
        self.assertEqual(state_file.read_bytes(), valid_bytes)

        # 7) Layout mismatch -> STOP, keep original state intact
        out_lm, code_lm = guard_state.run_guard_state(
            str(vault), str(state_file), "2027-01-07", layout="community"
        )
        self.assertEqual(code_lm, 2)
        self.assertEqual(out_lm["reason"], "STATE_INVALID")
        self.assertEqual(state_file.read_bytes(), valid_bytes)

        # 8) Corrupt state JSON -> STOP, never silently reset
        state_file.write_bytes(b"{broken-json")
        out_bad, code_bad = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-08")
        self.assertEqual(code_bad, 2)
        self.assertEqual(out_bad["reason"], "STATE_INVALID")
        self.assertEqual(state_file.read_bytes(), b"{broken-json")

    def test_state_isolation_unc_and_windows_junction(self):
        vault = self._build_vault("vault-iso")
        # State inside vault rejected
        out_in, code_in = guard_state.run_guard_state(
            str(vault), str(vault / "state.json"), "2027-01-01", init=True
        )
        self.assertEqual(code_in, 2)
        self.assertEqual(out_in["reason"], "STATE_INSIDE_VAULT")

        # UNC variants rejected with zero lstat
        for bad in (r"\\192.0.2.1\share\x", "//192.0.2.1/share/x", "/\\example.invalid/x", "\\/example.invalid/x"):
            with mock.patch("os.lstat", side_effect=AssertionError("lstat must not run for UNC")) as m_lstat:
                out_u, code_u = guard_state.run_guard_state(str(vault), bad, "2027-01-01", init=True)
                self.assertEqual(code_u, 2)
                self.assertEqual(out_u["reason"], "UNC_PATH_REJECTED")
                self.assertEqual(m_lstat.call_count, 0)

        # Real Windows junction check
        if os.name == "nt":
            real_dir = self.work / "real-state-dir"
            real_dir.mkdir()
            junc = self.work / "junc-state"
            mk = subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(real_dir)], capture_output=True, text=True)
            if mk.returncode != 0:
                self.skipTest(f"mklink /J unavailable: {mk.returncode}")
            try:
                out_j, code_j = guard_state.run_guard_state(
                    str(vault), str(junc / "state.json"), "2027-01-01", init=True
                )
                self.assertEqual(code_j, 2)
                self.assertEqual(out_j["reason"], "UNSAFE_LINK_DETECTED")
            finally:
                subprocess.run(["cmd", "/c", "rmdir", str(junc)], capture_output=True)
                self.assertFalse(junc.exists())

    def _add_registered_project(self, vault: Path, name: str, *, version: str = "V1.0") -> None:
        pdir = vault / "10-项目" / name
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "README.md").write_text("[CURRENT](CURRENT.md)\n", encoding="utf-8")
        (pdir / "DECISIONS.md").write_text(f"# 初始批准：{name}\n", encoding="utf-8")
        (pdir / f"规则-{version}.md").write_text(f"---\nversion: {version}\n---\n虚构\n", encoding="utf-8")
        (pdir / "CURRENT.md").write_text(
            f"**现行依据｜{name}。** [规则 {version}](<规则-{version}.md>) · [批准](DECISIONS.md)\n",
            encoding="utf-8",
        )
        idx = vault / "AI-INDEX.md"
        idx.write_text(idx.read_text(encoding="utf-8") + f"[{name}](10-项目/{name}/README.md)\n", encoding="utf-8")

    def test_empty_state_no_auto_trust_and_explicit_single_enroll(self):
        vault = self._build_vault("vault-empty-enroll")
        state_file = self.work / "empty-state.json"
        empty_state = {"schema": 2, "known": [], "trusted": {}, "alerts": []}
        state_file.write_text(json.dumps(empty_state, ensure_ascii=False, indent=2), encoding="utf-8")

        # 1) Normal run on empty state must NOT auto-trust existing registered project
        out1, code1 = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-01")
        self.assertEqual(code1, 1)
        self.assertEqual(out1["status"], "WARN")
        self.assertEqual(out1["enrolled"], [])
        self.assertTrue(out1["new_alert"])
        self.assertTrue(any(i["kind"] == "NEW_SCOPE" and i["project"] == "虚构报名" for i in out1["issues"]))
        saved1 = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(saved1["trusted"], {})

        # Repeat run dedups NEW_SCOPE alert
        out2, code2 = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-02")
        self.assertEqual(code2, 1)
        self.assertFalse(out2["new_alert"])
        self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["trusted"], {})

        # 2) Two newly registered projects + --enroll only trusts the named one
        self._add_registered_project(vault, "新甲")
        self._add_registered_project(vault, "新乙")
        out_en, code_en = guard_state.run_guard_state(
            str(vault), str(state_file), "2027-01-03", enroll="新甲"
        )
        self.assertEqual(code_en, 1)
        self.assertEqual(out_en["enrolled"], ["新甲"])
        self.assertTrue(any(i["kind"] == "NEW_SCOPE" and i["project"] == "新乙" for i in out_en["issues"]))
        saved_en = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(set(saved_en["trusted"].keys()), {"新甲"})
        self.assertNotIn("新乙", saved_en["trusted"])
        self.assertNotIn("虚构报名", saved_en["trusted"])

    def test_invalid_nested_state_returns_stop_and_preserves_bytes(self):
        vault = self._build_vault("vault-bad-nested")
        state_file = self.work / "bad-nested.json"
        bad_payloads = (
            {"schema": 2, "known": [], "trusted": {}, "alerts": [{}]},
            {"schema": 2, "known": [123], "trusted": {}, "alerts": []},
            {"schema": 2, "known": [], "trusted": {"x": {"versions": {}, "record": None}}, "alerts": []},
            {
                "schema": 2,
                "known": [],
                "trusted": {"x": {"versions": {"f": {"file": "a.md", "version": "BAD"}}, "record": None}},
                "alerts": [],
            },
            {"schema": True, "known": [], "trusted": {}, "alerts": []},
            {"schema": 2, "layout": "unknown", "known": [], "trusted": {}, "alerts": []},
        )
        for bad in bad_payloads:
            raw = json.dumps(bad, ensure_ascii=False).encode("utf-8")
            state_file.write_bytes(raw)
            out, code = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-01")
            self.assertEqual(code, 2, bad)
            self.assertEqual(out["status"], "STOP", bad)
            self.assertEqual(out["reason"], "STATE_INVALID", bad)
            self.assertFalse(out["state_written"])
            self.assertFalse(out["published"])
            self.assertFalse(out["readback_verified"])
            self.assertEqual(state_file.read_bytes(), raw, bad)

    def test_multihop_fork_and_duplicate_batch_state_persistence(self):
        vault = self.work / "vault-chain"
        pdir = vault / "10-项目" / "链试验"
        pdir.mkdir(parents=True)
        (vault / "AI-POLICY.md").write_text("# 虚构规则\n", encoding="utf-8")
        (vault / "AI-INDEX.md").write_text("[链试验](10-项目/链试验/README.md)\n", encoding="utf-8")
        (pdir / "README.md").write_text("[CURRENT](CURRENT.md)\n", encoding="utf-8")
        for v in ("V1.0", "V1.1", "V1.2"):
            (pdir / f"规则-{v}.md").write_text(f"---\nversion: {v}\n---\n虚构 {v}\n", encoding="utf-8")
        (pdir / "DECISIONS.md").write_text("# 批准记录\n", encoding="utf-8")
        (pdir / "CURRENT.md").write_text(
            "**现行依据｜链试验。** [规则 V1.0](<规则-V1.0.md>) · [批准](DECISIONS.md)\n",
            encoding="utf-8",
        )
        state_file = self.work / "chain-state.json"
        out_init, code_init = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-01", init=True)
        self.assertEqual(code_init, 0, out_init)

        # Valid multi-hop V1.0 -> V1.1 -> V1.2 advances persisted trusted state
        (pdir / "DECISIONS.md").write_text(
            "# 批准记录\n\n"
            "## 2027-01-02\n"
            "- 明确批准 Sentinel_DEMO_1 规则-V1.0.md → 规则-V1.1.md\n"
            "- G1通用发布｜Sentinel_DEMO_1｜2027-01-02｜规则-V1.1.md｜规则-V1.0.md｜完整接替\n\n"
            "## 2027-01-03\n"
            "- 明确批准 Sentinel_DEMO_2 规则-V1.1.md → 规则-V1.2.md\n"
            "- G1通用发布｜Sentinel_DEMO_2｜2027-01-03｜规则-V1.2.md｜规则-V1.1.md｜完整接替\n",
            encoding="utf-8",
        )
        (pdir / "CURRENT.md").write_text(
            "**现行依据｜链试验。** [规则 V1.2](<规则-V1.2.md>) · [批准](DECISIONS.md)\n",
            encoding="utf-8",
        )
        out_mh, code_mh = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-05")
        self.assertEqual(code_mh, 0, out_mh)
        saved_mh = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(saved_mh["trusted"]["链试验"]["versions"]["./规则-{version}.md"]["version"], "V1.2")

        # Fork & duplicate batch from a fresh V1.0 baseline must keep persisted trusted at V1.0
        for case_name, decisions in (
            (
                "fork",
                "# 批准记录\n\n## 2027-01-02\n"
                "- 明确批准 Sentinel_DEMO_3 规则-V1.0.md → 规则-V1.1.md\n"
                "- G1通用发布｜Sentinel_DEMO_3｜2027-01-02｜规则-V1.1.md｜规则-V1.0.md｜完整接替\n"
                "- 明确批准 Sentinel_DEMO_4 规则-V1.0.md → 规则-V1.2.md\n"
                "- G1通用发布｜Sentinel_DEMO_4｜2027-01-02｜规则-V1.2.md｜规则-V1.0.md｜完整接替\n",
            ),
            (
                "dup-batch",
                "# 批准记录\n\n## 2027-01-02\n"
                "- 明确批准 Sentinel_DEMO_5 规则-V1.0.md → 规则-V1.1.md\n"
                "- G1通用发布｜Sentinel_DEMO_5｜2027-01-02｜规则-V1.1.md｜规则-V1.0.md｜完整接替\n"
                "- 明确批准 Sentinel_DEMO_5 规则-V1.1.md → 规则-V1.2.md\n"
                "- G1通用发布｜Sentinel_DEMO_5｜2027-01-02｜规则-V1.2.md｜规则-V1.1.md｜完整接替\n",
            ),
        ):
            cv = self.work / f"vault-{case_name}"
            shutil.copytree(vault, cv)
            cp = cv / "10-项目" / "链试验"
            (cp / "DECISIONS.md").write_text("# 批准记录\n", encoding="utf-8")
            (cp / "CURRENT.md").write_text(
                "**现行依据｜链试验。** [规则 V1.0](<规则-V1.0.md>) · [批准](DECISIONS.md)\n",
                encoding="utf-8",
            )
            cs = self.work / f"{case_name}-state.json"
            self.assertEqual(guard_state.run_guard_state(str(cv), str(cs), "2027-01-01", init=True)[1], 0)
            before_trusted = json.loads(cs.read_text(encoding="utf-8"))["trusted"]
            (cp / "DECISIONS.md").write_text(decisions, encoding="utf-8")
            (cp / "CURRENT.md").write_text(
                "**现行依据｜链试验。** [规则 V1.2](<规则-V1.2.md>) · [批准](DECISIONS.md)\n",
                encoding="utf-8",
            )
            out_bad, code_bad = guard_state.run_guard_state(str(cv), str(cs), "2027-01-05")
            self.assertEqual(code_bad, 1, case_name)
            self.assertTrue(out_bad["issues"], case_name)
            after_trusted = json.loads(cs.read_text(encoding="utf-8"))["trusted"]
            self.assertEqual(after_trusted, before_trusted, case_name)

    def test_post_publish_readback_unverified_and_oversized_state(self):
        vault = self._build_vault("vault-rb-size")
        init_state = self.work / "init-rb.json"

        # 1) --init post-publish readback failure reports state_written=True, published=True, readback_verified=False
        with mock.patch.object(guard_state, "_load_state", side_effect=OSError("readback io")):
            out_i, code_i = guard_state.run_guard_state(str(vault), str(init_state), "2027-01-01", init=True)
        self.assertEqual(code_i, 2)
        self.assertEqual(out_i["reason"], "PUBLISHED_READBACK_UNVERIFIED")
        self.assertTrue(out_i["state_written"])
        self.assertTrue(out_i["published"])
        self.assertFalse(out_i["readback_verified"])
        self.assertTrue(init_state.is_file())
        self.assertEqual(json.loads(init_state.read_text(encoding="utf-8"))["schema"], 2)

        # 2) update post-publish readback failure: first call loads prev, second call fails after os.replace
        real_load = guard_state._load_state
        calls = {"n": 0}

        def fail_second_load(path, expected_layout):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise OSError("readback io after replace")
            return real_load(path, expected_layout)

        with mock.patch.object(guard_state, "_load_state", side_effect=fail_second_load):
            out_u, code_u = guard_state.run_guard_state(str(vault), str(init_state), "2027-01-02")
        self.assertEqual(code_u, 2)
        self.assertEqual(out_u["reason"], "PUBLISHED_READBACK_UNVERIFIED")
        self.assertTrue(out_u["state_written"])
        self.assertTrue(out_u["published"])
        self.assertFalse(out_u["readback_verified"])
        self.assertTrue(init_state.is_file())

        # 3) Oversized state rejected before writing (init and update)
        big_init = self.work / "big-init.json"
        with mock.patch.object(guard_state, "_MAX_STATE_BYTES", 16):
            out_bi, code_bi = guard_state.run_guard_state(str(vault), str(big_init), "2027-01-01", init=True)
        self.assertEqual(code_bi, 2)
        self.assertEqual(out_bi["reason"], "STATE_TOO_LARGE")
        self.assertFalse(out_bi["state_written"])
        self.assertFalse(out_bi["published"])
        self.assertFalse(big_init.exists())

        valid_bytes = init_state.read_bytes()
        with mock.patch.object(guard_state, "_MAX_STATE_BYTES", len(valid_bytes) + 1):
            with mock.patch.object(guard_state, "_write_temp_state", side_effect=ValueError("STATE_TOO_LARGE")):
                out_bu, code_bu = guard_state.run_guard_state(str(vault), str(init_state), "2027-01-03")
        self.assertEqual(code_bu, 2)
        self.assertEqual(out_bu["reason"], "STATE_TOO_LARGE")
        self.assertFalse(out_bu["state_written"])
        self.assertFalse(out_bu["published"])
        self.assertEqual(init_state.read_bytes(), valid_bytes)


class SafetyStaticTests(unittest.TestCase):
    MODULES = (
        "approval.py",
        "nomination.py",
        "temp_cards.py",
        "receipt_inspector.py",
        "gap_check.py",
        "guard_state.py",
        "release_apply.py",
        "rehearsal.py",
    )

    def test_modules_have_no_network_env_subprocess_or_auto_discovery(self):
        forbidden = (
            "subprocess",
            "socket",
            "urllibrequest",
            "urlopen",
            "urlretrieve",
            "http",
            "runpy",
            "getenv",
            "environ",
            "LOCALAPPDATA",
            "COMPUTERNAME",
            "msgexe",
            "platform",
            "requests",
            "expanduser",
            "shutil",
            "remove",
            "rmtree",
            "move",
        )
        for name in self.MODULES:
            text = (G1_DIR / name).read_text(encoding="utf-8")
            # 仅检查代码 token，忽略文档字符串/注释中的差异说明。
            code_tokens = [
                tok.string
                for tok in tokenize.generate_tokens(io.StringIO(text).readline)
                if tok.type not in (tokenize.COMMENT, tokenize.STRING, tokenize.NL, tokenize.NEWLINE)
            ]
            code = " ".join(code_tokens).replace(".", "").replace("_", "").lower()
            for token in forbidden:
                self.assertNotIn(token.lower(), code, f"{name} code uses {token}")

    def test_examples_are_fictional_and_documented_readonly(self):
        examples = G1_DIR / "examples"
        for path in examples.rglob("*"):
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("Admin" + "istrator", text)
                self.assertNotIn("C:\\Users\\", text)
        readme = (G1_DIR / "README.md").read_text(encoding="utf-8")
        for name in ("nomination.py", "temp_cards.py", "receipt_inspector.py", "gap_check.py", "release_apply.py", "rehearsal.py"):
            self.assertIn(name, readme)

    def test_g1_modules_never_import_ops(self):
        import ast

        for name in self.MODULES:
            tree = ast.parse((G1_DIR / name).read_text(encoding="utf-8"), filename=name)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotEqual(alias.name.split(".")[0], "ops", f"{name} imports ops")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotEqual(node.module.split(".")[0], "ops", f"{name} imports from ops")


class V2LayoutSyncTests(unittest.TestCase):
    TODAY = date(2027, 1, 10)

    def setUp(self):
        self.work = WORKDIR / ("v2sync-" + uuid.uuid4().hex[:8])
        self.work.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.work, ignore_errors=True)

    def _build_v2_project(self, root_name: str):
        vault = self.work / root_name
        pdir = vault / "02-Projects-项目" / "demo-v2"
        pdir.mkdir(parents=True)
        (vault / "AI-POLICY.md").write_text("# 虚构规则\n", encoding="utf-8")
        (vault / "AI-INDEX.md").write_text("[demo-v2](02-Projects-项目/demo-v2/README.md)\n", encoding="utf-8")
        (pdir / "README.md").write_text("[CURRENT](CURRENT.md)\n", encoding="utf-8")
        (pdir / "spec-V1.0.md").write_text("---\nversion: V1.0\n---\nv1.0\n", encoding="utf-8")
        (pdir / "spec-V1.1.md").write_text("---\nversion: V1.1\n---\nv1.1\n", encoding="utf-8")
        (pdir / "CURRENT.md").write_text(
            "**现行依据｜demo-v2。** [spec V1.0](spec-V1.0.md) · [批准](DECISIONS.md)\n",
            encoding="utf-8",
        )
        (pdir / "DECISIONS.md").write_text(
            "# 决策\n- 明确批准 D-042 spec-V1.0.md → spec-V1.1.md\n",
            encoding="utf-8",
        )
        return vault, pdir

    def test_v2_gap_check_guard_state_release_apply_and_dual_root_rejection(self):
        vault, pdir = self._build_v2_project("v2-ok")
        state_file = self.work / "v2-state.json"

        # guard_state init + gap_check under layout="v2"
        out_i, code_i = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-01", init=True, layout="v2")
        self.assertEqual(code_i, 0, out_i)
        self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["layout"], "v2")

        # Cross-layout reuse rejected
        out_cl, code_cl = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-02", layout="classic")
        self.assertEqual(code_cl, 2)
        self.assertEqual(out_cl["reason"], "STATE_INVALID")
        out_cm, code_cm = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-02", layout="community")
        self.assertEqual(code_cm, 2)
        self.assertEqual(out_cm["reason"], "STATE_INVALID")

        # release_apply publish under layout="v2"
        backup_dir = self.work / "v2-bak"
        backup_dir.mkdir()
        req = {
            "layout": "v2",
            "approval_id": "D-042",
            "approval_file": "DECISIONS.md",
            "approval_line": "- 明确批准 D-042 spec-V1.0.md → spec-V1.1.md",
            "changes": [
                {"old": "spec-V1.0.md", "new": "spec-V1.1.md", "old_version": "V1.0", "new_version": "V1.1"}
            ],
            "anchors": [
                {
                    "file": "CURRENT.md",
                    "kind": "link",
                    "family": 0,
                    "before": "**现行依据｜demo-v2。** [spec V1.0](spec-V1.0.md) · [批准](DECISIONS.md)",
                }
            ],
            "expected": {
                n: hashlib.sha256((pdir / n).read_bytes()).hexdigest()
                for n in ("DECISIONS.md", "CURRENT.md", "spec-V1.0.md", "spec-V1.1.md")
            },
        }
        res_prev = release_apply.publish(pdir, req, apply=False, today=self.TODAY)
        self.assertEqual(res_prev["status"], "CHECKED")
        res_pub = release_apply.publish(pdir, req, apply=True, backup_root=backup_dir, today=self.TODAY)
        self.assertEqual(res_pub["status"], "PUBLISHED")

        # gap_check verifies V2 release chain advance
        out_u, code_u = guard_state.run_guard_state(str(vault), str(state_file), "2027-01-10", layout="v2")
        self.assertEqual(code_u, 0, out_u)
        self.assertEqual(
            json.loads(state_file.read_text(encoding="utf-8"))["trusted"]["demo-v2"]["versions"]["./spec-{version}.md"]["version"],
            "V1.1",
        )

        # Dual project roots MUST be blocked
        (vault / "projects").mkdir()
        with self.assertRaisesRegex(ValueError, "DUAL_PROJECT_ROOTS"):
            gap_check.inspect(vault, None, today=self.TODAY, init=True, layout="v2")

    def test_v2_layout_mismatch_index_mismatch_and_unreadable_root(self):
        v2_vault, _ = self._build_v2_project("v2-mm")
        # Pure V2 vault with wrong requested layout MUST fail (never emit empty BASELINE)
        for wrong_lay in ("classic", "community", "legacy"):
            with self.assertRaisesRegex(ValueError, "LAYOUT_MISMATCH"):
                gap_check.inspect(v2_vault, None, today=self.TODAY, init=True, layout=wrong_lay)
            sf = self.work / f"mm-{wrong_lay}.json"
            out, code = guard_state.run_guard_state(str(v2_vault), str(sf), "2027-01-01", init=True, layout=wrong_lay)
            self.assertEqual(code, 2, wrong_lay)
            self.assertIn("LAYOUT_MISMATCH", out["reason"])
            self.assertFalse(sf.exists())

        # Reverse mismatch: pure community vault with layout="v2"
        comm_vault = self.work / "comm-mm"
        (comm_vault / "projects/demo").mkdir(parents=True)
        (comm_vault / "AI-POLICY.md").write_text("# p\n", encoding="utf-8")
        (comm_vault / "AI-INDEX.md").write_text("[demo](projects/demo/README.md)\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "LAYOUT_MISMATCH"):
            gap_check.inspect(comm_vault, None, today=self.TODAY, init=True, layout="v2")

        # Valid legacy alias works on pure community vault
        leg_res = gap_check.inspect(comm_vault, None, today=self.TODAY, init=True, layout="legacy")
        self.assertEqual(leg_res["status"], "BASELINE")
        self.assertEqual(leg_res["next_state"]["layout"], "legacy-public")

        # Index pointing to another layout's project root rejected (split, single-page, ./ prefix, CURRENT)
        for label, idx_line in (
            ("split", "[old](projects/old/README.md)\n"),
            ("single", "[old](projects/old.md)\n"),
            ("dot-slash", "[old](./projects/old/README.md)\n"),
            ("current", "[old](projects/old/CURRENT.md)\n"),
        ):
            idx_mm = self.work / f"idx-mm-{label}"
            (idx_mm / "02-Projects-项目/a").mkdir(parents=True)
            (idx_mm / "AI-POLICY.md").write_text("# p\n", encoding="utf-8")
            (idx_mm / "AI-INDEX.md").write_text(idx_line, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "INDEX_LAYOUT_MISMATCH", msg=label):
                gap_check.inspect(idx_mm, None, today=self.TODAY, init=True, layout="v2")
            sf_new = self.work / f"idx-mm-new-{label}.json"
            out_n, code_n = guard_state.run_guard_state(str(idx_mm), str(sf_new), "2027-01-01", init=True, layout="v2")
            self.assertEqual(code_n, 2, label)
            self.assertIn("INDEX_LAYOUT_MISMATCH", out_n["reason"], label)
            self.assertFalse(sf_new.exists(), label)

        # Pre-existing valid state bytes are untouched when index later becomes mismatched
        v2_ok_mm, _ = self._build_v2_project("v2-preexist-mm")
        sf_pre = self.work / "preexist-mm.json"
        self.assertEqual(guard_state.run_guard_state(str(v2_ok_mm), str(sf_pre), "2027-01-01", init=True, layout="v2")[1], 0)
        pre_bytes = sf_pre.read_bytes()
        (v2_ok_mm / "AI-INDEX.md").write_text("[old](projects/old.md)\n", encoding="utf-8")
        out_p, code_p = guard_state.run_guard_state(str(v2_ok_mm), str(sf_pre), "2027-01-02", layout="v2")
        self.assertEqual(code_p, 2)
        self.assertIn("INDEX_LAYOUT_MISMATCH", out_p["reason"])
        self.assertEqual(sf_pre.read_bytes(), pre_bytes)

        # Same-layout V2 single-page link is allowed and excluded from G1 split trusted projects
        v2_solo, _ = self._build_v2_project("v2-solo")
        (v2_solo / "02-Projects-项目/solo.md").write_text("# Solo\n", encoding="utf-8")
        (v2_solo / "AI-INDEX.md").write_text(
            "[demo-v2](02-Projects-项目/demo-v2/README.md)\n[solo](02-Projects-项目/solo.md)\n",
            encoding="utf-8",
        )
        solo_res = gap_check.inspect(v2_solo, None, today=self.TODAY, init=True, layout="v2")
        self.assertEqual(solo_res["status"], "BASELINE")
        self.assertEqual(solo_res["next_state"]["known"], ["demo-v2"])

        # Same split project via normalized link variants (plain, ./, #anchor, ?query, empty label, titles)
        for vlabel, idx_entry in (
            ("plain", "[demo-v2](02-Projects-项目/demo-v2/README.md)\n"),
            ("dot-slash", "[demo-v2](./02-Projects-项目/demo-v2/README.md)\n"),
            ("anchor", "[demo-v2](02-Projects-项目/demo-v2/README.md#intro)\n"),
            ("query", "[demo-v2](02-Projects-项目/demo-v2/README.md?view=1)\n"),
            ("empty-label", "[](02-Projects-项目/demo-v2/README.md)\n"),
            ("titled-dquote", '[demo-v2](02-Projects-项目/demo-v2/README.md "Intro")\n'),
            ("empty-angle-title", "[](<02-Projects-项目/demo-v2/README.md#intro> 'Intro')\n"),
            ("empty-paren-title", "[](02-Projects-项目/demo-v2/README.md (Intro))\n"),
            ("empty-dquote-paren-title", '[](02-Projects-项目/demo-v2/README.md "Intro (v2)")\n'),
        ):
            v_norm, _ = self._build_v2_project(f"v2-norm-{vlabel}")
            (v_norm / "AI-INDEX.md").write_text(idx_entry, encoding="utf-8")
            res_n = gap_check.inspect(v_norm, None, today=self.TODAY, init=True, layout="v2")
            self.assertEqual(res_n["status"], "BASELINE", vlabel)
            self.assertEqual(res_n["next_state"]["known"], ["demo-v2"], vlabel)
            sf_n = self.work / f"norm-{vlabel}.json"
            out_sn, code_sn = guard_state.run_guard_state(str(v_norm), str(sf_n), "2027-01-01", init=True, layout="v2")
            self.assertEqual(code_sn, 0, (vlabel, out_sn))
            saved_n = json.loads(sf_n.read_text(encoding="utf-8"))
            self.assertEqual(saved_n["known"], ["demo-v2"], vlabel)
            self.assertIn("demo-v2", saved_n["trusted"], vlabel)

        # Empty-label cross-layout links MUST still be rejected (no state created)
        for elabel, eline in (
            ("empty-cross", "[](projects/old/README.md)\n"),
            ("empty-cross-paren-title", "[](projects/old/README.md (Intro))\n"),
        ):
            v_ec, _ = self._build_v2_project(f"v2-{elabel}")
            (v_ec / "AI-INDEX.md").write_text(eline, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "INDEX_LAYOUT_MISMATCH", msg=elabel):
                gap_check.inspect(v_ec, None, today=self.TODAY, init=True, layout="v2")
            sf_ec = self.work / f"{elabel}.json"
            out_ec, code_ec = guard_state.run_guard_state(str(v_ec), str(sf_ec), "2027-01-01", init=True, layout="v2")
            self.assertEqual(code_ec, 2, elabel)
            self.assertIn("INDEX_LAYOUT_MISMATCH", out_ec["reason"], elabel)
            self.assertFalse(sf_ec.exists(), elabel)

        # Malformed nested README link & unclosed title under current project root fail closed (no empty baseline)
        for mlabel, mline in (
            ("nested-readme", "[bad](02-Projects-项目/a/b/README.md)\n"),
            ("unclosed-title", '[demo-v2](02-Projects-项目/demo-v2/README.md "unclosed)\n'),
            ("angle-unclosed-title", '[](<02-Projects-项目/demo-v2/README.md> "unclosed)\n'),
        ):
            v_bad_r, _ = self._build_v2_project(f"v2-{mlabel}")
            (v_bad_r / "AI-INDEX.md").write_text(mline, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "INDEX_PROJECT_LINK_UNRECOGNIZED", msg=mlabel):
                gap_check.inspect(v_bad_r, None, today=self.TODAY, init=True, layout="v2")
            sf_br = self.work / f"{mlabel}.json"
            out_br, code_br = guard_state.run_guard_state(str(v_bad_r), str(sf_br), "2027-01-01", init=True, layout="v2")
            self.assertEqual(code_br, 2, mlabel)
            self.assertIn("INDEX_PROJECT_LINK_UNRECOGNIZED", out_br["reason"], mlabel)
            self.assertFalse(sf_br.exists(), mlabel)

        # Unreadable vault root enumeration fails closed (never swallowed)
        sf_unr = self.work / "unr-state.json"
        with mock.patch("os.scandir", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(ValueError, "VAULT_UNREADABLE"):
                gap_check.inspect(v2_vault, None, today=self.TODAY, init=True, layout="v2")
            out_u, code_u = guard_state.run_guard_state(str(v2_vault), str(sf_unr), "2027-01-01", init=True, layout="v2")
        self.assertEqual(code_u, 2)
        self.assertIn("VAULT_UNREADABLE", out_u["reason"])
        self.assertFalse(sf_unr.exists())


def main() -> int:
    global WORKDIR
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True, help="包目录内显式临时测试目录")
    args = parser.parse_args()
    wd = Path(args.workdir)
    WORKDIR = wd.resolve()
    if not WORKDIR.is_relative_to(REPO_ROOT):
        print("workdir must be inside the package directory", file=sys.stderr)
        return 2
    created = [d for d in WORKDIR.parents if not d.exists()]
    WORKDIR.mkdir(parents=True, exist_ok=False)
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    try:
        WORKDIR.rmdir()
        for directory in created:
            directory.rmdir()
    except OSError:
        pass
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
