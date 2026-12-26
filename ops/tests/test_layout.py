"""Unit and counterexample tests for P2a `ops/layout.py` (Codex Contract 1)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ops import FAIL, PASS, UNKNOWN  # noqa: E402
from ops.layout import (  # noqa: E402
    LAYOUT_CLASSIC,
    LAYOUT_LEGACY,
    LAYOUT_V2,
    V2_ROOTS,
    detect_layout,
    normalize_requested_layout,
    parse_index_projects,
)


def _make_work_root() -> Path:
    base = Path(os.environ.get("OPS_TEST_WORKDIR", str(REPO_ROOT / ".ops-test-work")))
    base.mkdir(parents=True, exist_ok=True)
    case_dir = base / ("case-" + uuid.uuid4().hex[:12])
    case_dir.mkdir()
    return case_dir


def _cleanup_work_root(case_dir: Path) -> None:
    shutil.rmtree(case_dir, ignore_errors=True)
    parent = case_dir.parent
    try:
        if parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass


class LayoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = _make_work_root()
        self.addCleanup(_cleanup_work_root, self.work)

    def _make_v2(self, name: str) -> Path:
        root = self.work / name
        root.mkdir()
        for dname in V2_ROOTS.values():
            (root / dname).mkdir()
        return root

    def test_repo_vault_detected_as_legacy_public(self) -> None:
        res = detect_layout(str(REPO_ROOT / "vault"))
        self.assertEqual(res["status"], PASS)
        self.assertEqual(res["layout"], LAYOUT_LEGACY)
        self.assertTrue(res["index_present"])
        self.assertTrue(res["entry_ready"])
        self.assertEqual(res["user_file"], "personal/USER.md")
        projs = {p["id"]: p for p in res["projects"]}
        self.assertEqual(set(projs.keys()), {"community", "reading-plan"})
        self.assertEqual(projs["community"]["kind"], "split")
        self.assertEqual(projs["community"]["status"], "active")
        self.assertEqual(projs["reading-plan"]["kind"], "single")
        self.assertEqual(projs["reading-plan"]["status"], "active")
        # Alias `legacy` normalizes cleanly
        self.assertEqual(normalize_requested_layout("legacy"), LAYOUT_LEGACY)
        self.assertEqual(detect_layout(str(REPO_ROOT / "vault"), requested="legacy")["status"], PASS)

    def test_pure_v2_with_split_single_and_frozen_projects(self) -> None:
        v2 = self._make_v2("v2-ok")
        idx = (
            "# 索引\n\n"
            "## 活跃项目\n"
            "| 名称 | 类型 | 入口 |\n"
            "|---|---|---|\n"
            "| 演示拆分 | 拆分 | [README](02-Projects-项目/alpha/README.md) |\n"
            "| 演示单页 | 单页 | [page](02-Projects-项目/beta.md) |\n"
            "| 新增项目 | 单页 | [newp](02-Projects-项目/gamma.md) |\n\n"
            "## 冻结项目\n"
            "- [旧调研](02-Projects-项目/frozen-demo.md)\n"
        )
        (v2 / "AI-INDEX.md").write_text(idx, encoding="utf-8")
        res = detect_layout(str(v2))
        self.assertEqual(res["status"], PASS)
        self.assertEqual(res["layout"], LAYOUT_V2)
        self.assertEqual(res["user_file"], "01-Profile-个人档案/USER.md")
        projs = {p["id"]: p for p in res["projects"]}
        self.assertEqual(set(projs.keys()), {"alpha", "beta", "gamma", "frozen-demo"})
        self.assertEqual(projs["alpha"]["status"], "active")
        self.assertEqual(projs["beta"]["status"], "active")
        self.assertEqual(projs["gamma"]["status"], "active")
        self.assertEqual(projs["frozen-demo"]["status"], "frozen")

    def test_pure_classic_has_no_inferred_user_file(self) -> None:
        croot = self.work / "classic"
        (croot / "10-项目" / "demo").mkdir(parents=True)
        (croot / "AI-INDEX.md").write_text("[demo](10-项目/demo/README.md)\n", encoding="utf-8")
        res = detect_layout(str(croot))
        self.assertEqual(res["status"], PASS)
        self.assertEqual(res["layout"], LAYOUT_CLASSIC)
        self.assertIsNone(res["user_file"])
        self.assertEqual([p["id"] for p in res["projects"]], ["demo"])

    def test_v2_missing_required_root_fails_without_fallback(self) -> None:
        v2 = self._make_v2("v2-miss")
        (v2 / V2_ROOTS["profile"]).rmdir()
        res = detect_layout(str(v2))
        self.assertEqual(res["status"], FAIL)
        self.assertEqual(res["reason"], "REQUIRED_ROOT_MISSING")
        self.assertEqual(res["missing_roots"], [V2_ROOTS["profile"]])

    def test_mixed_and_dual_roots_fail_even_with_explicit_flags(self) -> None:
        cases = (
            ("dual-profile", ["personal", V2_ROOTS["profile"]]),
            ("dual-projects", ["projects", V2_ROOTS["projects"]]),
            ("classic-plus-legacy", ["10-项目", "projects"]),
        )
        for cname, dirs in cases:
            root = self.work / cname
            root.mkdir()
            for d in dirs:
                (root / d).mkdir()
            for kwargs in ({}, {"requested": "v2"}, {"requested": "legacy"}, {"legacy_only": True}):
                res = detect_layout(str(root), **kwargs)
                self.assertEqual(res["status"], FAIL, (cname, kwargs))
                self.assertEqual(res["reason"], "MIXED_LAYOUT_ROOTS", (cname, kwargs))
            # Empty recognized roots are surfaced as diagnostics
            codes = {d["code"] for d in res["diagnostics"]}
            self.assertIn("SUSPECTED_LEFTOVER_EMPTY_ROOT", codes)

    def test_legacy_only_mismatch_and_unknown(self) -> None:
        v2 = self._make_v2("v2-legonly")
        res_lo = detect_layout(str(v2), legacy_only=True)
        self.assertEqual(res_lo["status"], FAIL)
        self.assertEqual(res_lo["reason"], "LEGACY_ONLY_REJECTED")

        res_mm = detect_layout(str(REPO_ROOT / "vault"), requested="v2")
        self.assertEqual(res_mm["status"], FAIL)
        self.assertEqual(res_mm["reason"], "LAYOUT_MISMATCH")

        empty = self.work / "empty-dir"
        empty.mkdir()
        res_unk = detect_layout(str(empty))
        self.assertEqual(res_unk["status"], UNKNOWN)
        self.assertEqual(res_unk["reason"], "LAYOUT_UNKNOWN")

    def test_index_layout_mismatch_and_escape_links_rejected(self) -> None:
        projects, diags = parse_index_projects(
            "- [wrong](02-Projects-项目/x.md)\n- [esc](../outside.md)\n- [ok](projects/a.md)\n",
            LAYOUT_LEGACY,
        )
        self.assertEqual([p["id"] for p in projects], ["a"])
        self.assertTrue(any(d["code"] == "INDEX_LAYOUT_MISMATCH" for d in diags))

        leg = self.work / "leg-mismatch"
        (leg / "projects").mkdir(parents=True)
        (leg / "AI-INDEX.md").write_text("- [wrong](02-Projects-项目/x.md)\n", encoding="utf-8")
        res = detect_layout(str(leg))
        self.assertEqual(res["status"], FAIL)
        self.assertEqual(res["reason"], "INDEX_LAYOUT_MISMATCH")

    def test_unc_drive_relative_zero_io_and_windows_junction(self) -> None:
        for bad in (r"\\192.0.2.1\share\v", "//192.0.2.1/share/v", "/\\example.invalid/v", "\\/example.invalid/v"):
            with mock.patch("os.lstat", side_effect=AssertionError("lstat must not run")) as m_lstat:
                res = detect_layout(bad)
                self.assertEqual(res["reason"], "UNC_PATH_REJECTED")
                self.assertEqual(m_lstat.call_count, 0)
        if os.name == "nt":
            for bad in (r"\vault", "/vault", "C:vault"):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not run")) as m_lstat:
                    res = detect_layout(bad)
                    self.assertEqual(res["reason"], "UNSUPPORTED_PATH_FORM")
                    self.assertEqual(m_lstat.call_count, 0)

            real_dir = self.work / "real-proj"
            real_dir.mkdir()
            root = self.work / "junc-vault"
            root.mkdir()
            junc = root / "projects"
            mk = subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(real_dir)], capture_output=True, text=True)
            if mk.returncode != 0:
                self.skipTest(f"mklink /J unavailable: {mk.returncode}")
            try:
                res_j = detect_layout(str(root))
                self.assertEqual(res_j["status"], FAIL)
                self.assertEqual(res_j["reason"], "UNSAFE_LINK_DETECTED")
            finally:
                subprocess.run(["cmd", "/c", "rmdir", str(junc)], capture_output=True)
                self.assertFalse(junc.exists())

    def test_frozen_status_and_heading_hierarchy(self) -> None:
        # Counterexample 1a: "frozen" inside link path MUST stay active
        projs, diags = parse_index_projects("[普通](projects/frozen-demo.md)\n", LAYOUT_LEGACY)
        self.assertEqual(diags, [])
        self.assertEqual(len(projs), 1)
        self.assertEqual(projs[0]["id"], "frozen-demo")
        self.assertEqual(projs[0]["status"], "active")

        # Counterexample 1b: subheading under `## 冻结项目` inherits frozen until peer/higher heading
        text_hier = (
            "## 冻结项目\n"
            "### 子组\n"
            "[p](projects/p.md)\n"
            "#### 更深子组\n"
            "- [p2](projects/p2.md)\n"
            "### 冻结项目\n"
            "- [p3](projects/p3.md)\n"
            "### 另一子组\n"
            "- [p4](projects/p4.md)\n"
            "## 活跃项目\n"
            "- [q](projects/q.md)\n"
            "## 冻结项目\n"
            "- [r](projects/r.md)\n"
            "# 总览\n"
            "- [s](projects/s.md)\n"
        )
        projs_h, diags_h = parse_index_projects(text_hier, LAYOUT_LEGACY)
        self.assertEqual(diags_h, [])
        by_id = {p["id"]: p["status"] for p in projs_h}
        self.assertEqual(
            by_id,
            {
                "p": "frozen",
                "p2": "frozen",
                "p3": "frozen",
                "p4": "frozen",
                "q": "active",
                "r": "frozen",
                "s": "active",
            },
        )

        # Explicit row markers & table cell vs prose/exception keywords
        text_markers = (
            "- [m1](projects/m1.md) 状态: 冻结\n"
            "- [m2](projects/m2.md) status: frozen\n"
            "| 表格冻结 | 单页 | [m3](projects/m3.md) | 冻结 |\n"
            "| 表格活跃 | 单页 | [a1](projects/a1.md) | 活跃 | 例外：历史曾称 frozen |\n"
            "- [a2](projects/a2.md) 说明：非 frozen 项目\n"
            "- [a3](projects/a3.md) 例外：状态: 冻结（仅历史别名）\n"
            "## 6. 冻结项目与例外声明约定\n"
            "- [a4](projects/a4.md)\n"
        )
        projs_m, diags_m = parse_index_projects(text_markers, LAYOUT_LEGACY)
        self.assertEqual(diags_m, [])
        self.assertEqual(
            {p["id"]: p["status"] for p in projs_m},
            {
                "m1": "frozen",
                "m2": "frozen",
                "m3": "frozen",
                "a1": "active",
                "a2": "active",
                "a3": "active",
                "a4": "active",
            },
        )

    def test_registration_conflicts_duplicate_ids_and_code_fences(self) -> None:
        # Order-independent active/frozen conflict
        fwd = "[p](projects/p.md)\n[p](projects/p.md) 状态: 冻结\n"
        rev = "[p](projects/p.md) 状态: 冻结\n[p](projects/p.md)\n"
        p_fwd, d_fwd = parse_index_projects(fwd, LAYOUT_LEGACY)
        p_rev, d_rev = parse_index_projects(rev, LAYOUT_LEGACY)
        self.assertEqual(p_fwd, [])
        self.assertEqual(p_rev, [])
        self.assertEqual(d_fwd, d_rev)
        self.assertEqual(d_fwd[0]["code"], "INDEX_REGISTRATION_CONFLICT")

        # Exception conflict in both orders
        exc_fwd = "- [e](projects/e.md) 例外：A\n- [e](projects/e.md) 例外：B\n"
        exc_rev = "- [e](projects/e.md) 例外：B\n- [e](projects/e.md) 例外：A\n"
        pe_f, de_f = parse_index_projects(exc_fwd, LAYOUT_LEGACY)
        pe_r, de_r = parse_index_projects(exc_rev, LAYOUT_LEGACY)
        self.assertEqual(pe_f, [])
        self.assertEqual(pe_r, [])
        self.assertEqual(de_f, de_r)
        self.assertEqual(de_f[0]["code"], "INDEX_REGISTRATION_CONFLICT")

        # One ID mapped to both single-page and split entry (same line & separate lines, both orders)
        same_line = "[s](projects/demo.md) [p](projects/demo/README.md)\n"
        same_line_rev = "[p](projects/demo/README.md) [s](projects/demo.md)\n"
        sep_lines = "[s](projects/demo.md)\n[p](projects/demo/README.md)\n"
        sep_lines_rev = "[p](projects/demo/README.md)\n[s](projects/demo.md)\n"
        for text in (same_line, same_line_rev, sep_lines, sep_lines_rev):
            ps, ds = parse_index_projects(text, LAYOUT_LEGACY)
            self.assertEqual(ps, [], text)
            self.assertEqual(len(ds), 1, text)
            self.assertEqual(ds[0]["code"], "INDEX_REGISTRATION_CONFLICT")
            self.assertEqual(ds[0]["entries"], ["projects/demo.md", "projects/demo/README.md"])

        # detect_layout must FAIL on registration conflicts
        for idx_name, content in (("conflict-status", fwd), ("conflict-id", same_line), ("conflict-exc", exc_fwd)):
            v = self.work / idx_name
            (v / "projects").mkdir(parents=True)
            (v / "AI-INDEX.md").write_text(content, encoding="utf-8")
            res = detect_layout(str(v))
            self.assertEqual(res["status"], FAIL, idx_name)
            self.assertEqual(res["reason"], "INDEX_REGISTRATION_CONFLICT", idx_name)
            self.assertTrue(res["index_present"])
            self.assertFalse(res["entry_ready"])

        # Identical duplicate deduplicates cleanly
        dup_ok, dup_diags = parse_index_projects(
            "- [ok](projects/ok.md)\n- [ok](projects/ok.md)\n",
            LAYOUT_LEGACY,
        )
        self.assertEqual(dup_diags, [])
        self.assertEqual([p["id"] for p in dup_ok], ["ok"])

        # Fenced code blocks (` ``` ` and `~~~`) and inline code are ignored; real table/list retained
        fenced = (
            "```markdown\n"
            "- [fake1](projects/fake1.md)\n"
            "| 假项目 | 单页 | [fake2](projects/fake2.md) |\n"
            "```\n"
            "~~~\n"
            "[fake3](projects/fake3/README.md)\n"
            "~~~\n"
            "说明示例：`[fake4](projects/fake4.md)` 不应登记。\n"
            "| 真实表格 | 拆分 | [real1](projects/real1/README.md) | [状态](projects/real1/CURRENT.md) |\n"
            "- [真实列表](projects/real2.md)\n"
        )
        pf, df = parse_index_projects(fenced, LAYOUT_LEGACY)
        self.assertEqual(df, [])
        self.assertEqual([p["id"] for p in pf], ["real1", "real2"])

    def test_cross_layout_status_links_and_valid_pairing(self) -> None:
        bad_pair = "[p](projects/p/README.md) [状态](10-项目/p/CURRENT.md)\n"
        ps, ds = parse_index_projects(bad_pair, LAYOUT_LEGACY)
        self.assertEqual(ps, [])
        self.assertTrue(any(d["code"] == "INDEX_LAYOUT_MISMATCH" for d in ds))

        v = self.work / "cross-status-link"
        (v / "projects").mkdir(parents=True)
        (v / "AI-INDEX.md").write_text(bad_pair, encoding="utf-8")
        for kwargs in ({}, {"requested": "legacy"}, {"legacy_only": True}):
            res = detect_layout(str(v), **kwargs)
            self.assertEqual(res["status"], FAIL, kwargs)
            self.assertEqual(res["reason"], "INDEX_LAYOUT_MISMATCH", kwargs)
            self.assertTrue(res["index_present"])
            self.assertFalse(res["entry_ready"])

        # Valid same-layout pairing, single-page "同左", and non-project doc links ignored
        good_text = (
            "- [规范](AGENTS.md)\n"
            "- [收件](inbox/README.md)\n"
            "- [手册](../docs/workflow.md)\n"
            "| 拆分表 | 拆分 | [p](projects/p/README.md) | [状态](projects/p/CURRENT.md) |\n"
            "- [q](projects/q/README.md) [状态](projects/q/CURRENT.md)\n"
            "| 单页表 | 单页 | [r](projects/r.md) | 同左（单页承载） |\n"
        )
        pg, dg = parse_index_projects(good_text, LAYOUT_LEGACY)
        self.assertEqual(dg, [])
        by_id = {p["id"]: p for p in pg}
        self.assertEqual(set(by_id.keys()), {"p", "q", "r"})
        self.assertEqual(by_id["p"]["current"], "projects/p/CURRENT.md")
        self.assertEqual(by_id["q"]["current"], "projects/q/CURRENT.md")
        self.assertEqual(by_id["r"]["current"], "projects/r.md")

        # Same-layout invalid status link pairing must block as INDEX_REGISTRATION_CONFLICT
        for label, bad_same in (
            ("wrong-slug", "[p](projects/p/README.md) [状态](projects/other/CURRENT.md)\n"),
            ("single-with-current", "[r](projects/r.md) [状态](projects/r/CURRENT.md)\n"),
        ):
            pv = self.work / f"bad-pair-{label}"
            (pv / "projects").mkdir(parents=True)
            (pv / "AI-INDEX.md").write_text(bad_same, encoding="utf-8")
            res_bp = detect_layout(str(pv))
            self.assertEqual(res_bp["status"], FAIL, label)
            self.assertEqual(res_bp["reason"], "INDEX_REGISTRATION_CONFLICT", label)
            self.assertEqual(res_bp["projects"], [], label)

    def test_missing_index_vs_valid_empty_index(self) -> None:
        no_idx = self.work / "no-index"
        (no_idx / "projects").mkdir(parents=True)
        res_miss = detect_layout(str(no_idx))
        self.assertEqual(res_miss["status"], PASS)
        self.assertEqual(res_miss["reason"], "OK_LAYOUT_ONLY_INDEX_MISSING")
        self.assertFalse(res_miss["index_present"])
        self.assertFalse(res_miss["entry_ready"])
        self.assertEqual(res_miss["projects"], [])
        self.assertTrue(any(d["code"] == "INDEX_MISSING" for d in res_miss["diagnostics"]))

        empty_idx = self.work / "empty-index"
        (empty_idx / "projects").mkdir(parents=True)
        (empty_idx / "AI-INDEX.md").write_text("# 空索引\n\n暂无项目。\n", encoding="utf-8")
        res_empty = detect_layout(str(empty_idx))
        self.assertEqual(res_empty["status"], PASS)
        self.assertEqual(res_empty["reason"], "OK")
        self.assertTrue(res_empty["index_present"])
        self.assertTrue(res_empty["entry_ready"])
        self.assertEqual(res_empty["projects"], [])
        self.assertFalse(any(d["code"] == "INDEX_MISSING" for d in res_empty["diagnostics"]))

    def test_atx_closing_hashes_and_standalone_status_field(self) -> None:
        # Codex review #2 §3.1: closing ATX hashes on frozen heading
        v_hash = self.work / "frozen-atx-hash"
        (v_hash / "projects").mkdir(parents=True)
        (v_hash / "AI-INDEX.md").write_text(
            "## 冻结项目 ##\n"
            "[p](projects/p.md)\n"
            "### 子组 ###\n"
            "- [p2](projects/p2.md)\n"
            "## 活跃项目 ##\n"
            "- [q](projects/q.md)\n"
            "## 6. 冻结项目与例外声明约定 ##\n"
            "- [r](projects/r.md)\n",
            encoding="utf-8",
        )
        res_hash = detect_layout(str(v_hash))
        self.assertEqual(res_hash["status"], PASS)
        self.assertEqual(res_hash["reason"], "OK")
        self.assertTrue(res_hash["entry_ready"])
        self.assertEqual(
            {p["id"]: p["status"] for p in res_hash["projects"]},
            {"p": "frozen", "p2": "frozen", "q": "active", "r": "active"},
        )

        # Codex review #2 §3.1: prose containing `状态: 冻结` must stay active; standalone field stays frozen
        v_prose = self.work / "status-in-prose"
        (v_prose / "projects").mkdir(parents=True)
        (v_prose / "AI-INDEX.md").write_text(
            "[p](projects/p.md) 说明：历史状态: 冻结\n"
            "[p2](projects/p2.md) 历史状态: 冻结\n"
            "| 项 | 单页 | [p3](projects/p3.md) | 活跃 | 历史备忘（冻结） |\n"
            "[f1](projects/f1.md) 说明：旧案；状态: 冻结\n",
            encoding="utf-8",
        )
        res_prose = detect_layout(str(v_prose))
        self.assertEqual(res_prose["status"], PASS)
        self.assertTrue(res_prose["entry_ready"])
        self.assertEqual(
            {p["id"]: p["status"] for p in res_prose["projects"]},
            {"p": "active", "p2": "active", "p3": "active", "f1": "frozen"},
        )

    def test_multi_backtick_inline_code_spans(self) -> None:
        # Codex review #2 §3.2: equal-length multi-backtick inline code must be skipped
        v_empty = self.work / "double-backtick-only"
        (v_empty / "projects").mkdir(parents=True)
        (v_empty / "AI-INDEX.md").write_text("``[p](projects/p.md)``\n", encoding="utf-8")
        res_empty = detect_layout(str(v_empty))
        self.assertEqual(res_empty["status"], PASS)
        self.assertEqual(res_empty["reason"], "OK")
        self.assertTrue(res_empty["entry_ready"])
        self.assertEqual(res_empty["projects"], [])

        mixed = (
            "``[fake](projects/fake.md)`` [real](projects/real.md)\n"
            "```[fake2](projects/fake2.md)``` [real2](projects/real2.md)\n"
        )
        ps, ds = parse_index_projects(mixed, LAYOUT_LEGACY)
        self.assertEqual(ds, [])
        self.assertEqual([p["id"] for p in ps], ["real", "real2"])

    def test_dot_slash_windows_case_and_rejected_status_links(self) -> None:
        # Codex review #2 §3.3: leading ./ cross-layout status link must fail even with explicit flags
        v_cross = self.work / "dot-slash-cross"
        (v_cross / "projects").mkdir(parents=True)
        (v_cross / "AI-INDEX.md").write_text(
            "[p](projects/p/README.md) [状态](./10-项目/p/CURRENT.md)\n",
            encoding="utf-8",
        )
        for kwargs in ({}, {"requested": "legacy"}, {"legacy_only": True}):
            res = detect_layout(str(v_cross), **kwargs)
            self.assertEqual(res["status"], FAIL, kwargs)
            self.assertEqual(res["reason"], "INDEX_LAYOUT_MISMATCH", kwargs)
            self.assertFalse(res["entry_ready"])
            self.assertEqual(res["projects"], [])

        # Codex review #2 §3.3: ./ wrong-slug, Windows-case wrong-slug, and rejected escape/backslash links
        bad_cases = (
            ("dot-slash-wrong-slug", "[p](projects/p/README.md) [状态](./projects/q/CURRENT.md)\n"),
            ("case-wrong-slug", "[p](projects/p/README.md) [状态](Projects/q/CURRENT.md)\n"),
            ("escape-status", "[p](projects/p/README.md) [状态](../10-项目/p/CURRENT.md)\n"),
            ("backslash-status", r"[p](projects/p/README.md) [状态](projects\q\CURRENT.md)" + "\n"),
        )
        for cname, content in bad_cases:
            v = self.work / cname
            (v / "projects").mkdir(parents=True)
            (v / "AI-INDEX.md").write_text(content, encoding="utf-8")
            res = detect_layout(str(v))
            self.assertEqual(res["status"], FAIL, cname)
            self.assertEqual(res["reason"], "INDEX_REGISTRATION_CONFLICT", cname)
            self.assertFalse(res["entry_ready"], cname)
            self.assertEqual(res["projects"], [], cname)

        # Adjacent positive cases: same-project ./ status link and ./ entry link
        for pname, content in (
            ("dot-slash-ok-status", "[p](projects/p/README.md) [状态](./projects/p/CURRENT.md)\n"),
            ("dot-slash-ok-both", "[p](./projects/p/README.md) [状态](./projects/p/CURRENT.md)\n"),
        ):
            v = self.work / pname
            (v / "projects").mkdir(parents=True)
            (v / "AI-INDEX.md").write_text(content, encoding="utf-8")
            res = detect_layout(str(v))
            self.assertEqual(res["status"], PASS, pname)
            self.assertEqual(res["reason"], "OK", pname)
            self.assertTrue(res["entry_ready"], pname)
            self.assertEqual(len(res["projects"]), 1, pname)
            self.assertEqual(res["projects"][0]["current"], "projects/p/CURRENT.md", pname)

    def test_index_hardlink_rejected(self) -> None:
        v = self.work / "idx-hardlink"
        (v / "projects").mkdir(parents=True)
        idx = v / "AI-INDEX.md"
        idx.write_text("# 索引\n", encoding="utf-8")
        hl = v / "AI-INDEX-hardlink.md"
        os.link(idx, hl)
        self.addCleanup(lambda: hl.unlink() if hl.exists() else None)
        res = detect_layout(str(v))
        self.assertEqual(res["status"], FAIL)
        self.assertEqual(res["reason"], "HARDLINK_DETECTED")
        self.assertTrue(res["index_present"])
        self.assertFalse(res["entry_ready"])


if __name__ == "__main__":
    unittest.main()
