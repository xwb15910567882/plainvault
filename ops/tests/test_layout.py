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


if __name__ == "__main__":
    unittest.main()
