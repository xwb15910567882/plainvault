"""Unit and CLI tests for P4b (`profile`, `reader`, `archive`, `locks`)."""

from __future__ import annotations

import json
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

from ops import FAIL, PASS, UNKNOWN, WARN  # noqa: E402
from ops.archive import run_archive_old, run_archive_plan, trace_active_dependencies  # noqa: E402
from ops.layout import detect_layout  # noqa: E402
from ops.locks import WATCHED_PROCESSES, run_check_locks  # noqa: E402
from ops.profile import run_read_user  # noqa: E402
from ops.reader import MAX_FILE_BYTES, run_outline, run_read_section, run_search  # noqa: E402
from ops.safe_io import sha256_bytes  # noqa: E402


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


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "ops", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


class P4bTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = _make_work_root()
        self.addCleanup(_cleanup_work_root, self.work)
        self.vault = self.work / "vault"
        shutil.copytree(REPO_ROOT / "vault", self.vault)
        self.l2_sentinel = "SENTINEL_USER_L2_SECRET_554433"
        user_file = self.vault / "personal" / "USER.md"
        user_file.write_text(
            user_file.read_text(encoding="utf-8").replace("[SYNTHETIC-L2-PLACEHOLDER]", self.l2_sentinel),
            encoding="utf-8",
        )

    def test_profile_l1_map_exact_section_and_rejections(self) -> None:
        # Default returns ONLY L1 map, no body, no L2 sentinel
        p_map, c_map = run_read_user(str(self.vault))
        self.assertEqual(c_map, 0, p_map)
        self.assertEqual(p_map["status"], PASS)
        self.assertEqual(p_map["l1_map"], ["工作语言与输出偏好", "常用工作节奏", "长期关注主题"])
        self.assertNotIn(self.l2_sentinel, json.dumps(p_map, ensure_ascii=False))
        self.assertNotIn("中文（虚构占位）", json.dumps(p_map, ensure_ascii=False))

        # Exact allowed L1 section succeeds without L2 sentinel
        p_sec, c_sec = run_read_user(str(self.vault), section="工作语言与输出偏好")
        self.assertEqual(c_sec, 0, p_sec)
        self.assertIn("中文（虚构占位）", str(p_sec["content"]))
        self.assertNotIn(self.l2_sentinel, json.dumps(p_sec, ensure_ascii=False))

        # Prefix, unknown, and L2 section all rejected without leaking sentinel
        for bad_sec in ("工作语言", "L2 敏感分区（默认禁读占位）", "未知标题"):
            p_bad, c_bad = run_read_user(str(self.vault), section=bad_sec)
            self.assertEqual(c_bad, 1, bad_sec)
            self.assertEqual(p_bad["reason"], "SECTION_NOT_ALLOWED", bad_sec)
            self.assertNotIn(self.l2_sentinel, json.dumps(p_bad, ensure_ascii=False))

        # Classic layout declares no USER.md
        classic = self.work / "classic"
        (classic / "10-项目" / "demo").mkdir(parents=True)
        (classic / "AI-INDEX.md").write_text("- [demo](10-项目/demo/README.md)\n", encoding="utf-8")
        p_cl, c_cl = run_read_user(str(classic))
        self.assertEqual(c_cl, 1)
        self.assertEqual(p_cl["reason"], "USER_FILE_NOT_DECLARED")

        # Duplicate heading, nested L2 escalation, missing L1 map, and hardlink rejected
        user_file = self.vault / "personal" / "USER.md"
        orig_user = user_file.read_text(encoding="utf-8")
        user_file.write_text(orig_user + "\n## 工作语言与输出偏好\n\n重复\n", encoding="utf-8")
        p_dup, c_dup = run_read_user(str(self.vault), section="工作语言与输出偏好")
        self.assertEqual(c_dup, 1)
        self.assertEqual(p_dup["reason"], "DUPLICATE_HEADING")

        user_file.write_text(
            orig_user.replace(
                "## 常用工作节奏\n\n- 常用工作节奏：待用户自行填写（虚构占位）",
                "## 常用工作节奏\n\n### L2 敏感说明\n\n" + self.l2_sentinel,
            ),
            encoding="utf-8",
        )
        p_esc, c_esc = run_read_user(str(self.vault), section="常用工作节奏")
        self.assertEqual(c_esc, 1)
        self.assertEqual(p_esc["reason"], "NESTED_SECTION_ESCALATION_REJECTED")
        self.assertNotIn(self.l2_sentinel, json.dumps(p_esc, ensure_ascii=False))

        user_file.write_text("# 无地图\n\n## 工作语言与输出偏好\n正文\n", encoding="utf-8")
        p_nomap, c_nomap = run_read_user(str(self.vault))
        self.assertEqual(c_nomap, 1)
        self.assertEqual(p_nomap["reason"], "USER_L1_MAP_INVALID")

        user_file.write_text(orig_user, encoding="utf-8")
        hl = self.vault / "personal" / "USER-link.md"
        os.link(user_file, hl)
        self.addCleanup(lambda: hl.unlink() if hl.exists() else None)
        p_hl, c_hl = run_read_user(str(self.vault))
        self.assertEqual(c_hl, 1)
        self.assertEqual(p_hl["reason"], "HARDLINK_DETECTED")

    def test_reader_outline_exact_section_search_and_isolation(self) -> None:
        idx = self.vault / "AI-INDEX.md"
        idx.write_text(
            idx.read_text(encoding="utf-8")
            + "\n## 冻结项目\n- [冰封](projects/frozen-one.md)\n",
            encoding="utf-8",
        )
        (self.vault / "projects" / "frozen-one.md").write_text("# 冰封\n秘密词\n", encoding="utf-8")
        (self.vault / "projects" / "unreg.md").write_text("# 未登记\n秘密词\n", encoding="utf-8")

        doc_rel = "projects/community/docs/guide.md"
        doc_path = self.vault / doc_rel
        doc_path.write_text(
            "# 指南标题\n"
            "```markdown\n"
            "# 围栏内假标题\n"
            "```\n"
            "## 报名截止核查 ##\n"
            "报名 截止 锁 中文双字测试。\n"
            + ("长行填充内容" * 80)
            + "\n"
            "## 重复标题\nA\n"
            "## 重复标题\nB\n",
            encoding="utf-8",
        )

        # Outline ignores fenced `#` and strips ATX closing hashes
        p_ol, c_ol = run_outline(str(self.vault), "community", doc_rel)
        self.assertEqual(c_ol, 0, p_ol)
        titles = [h["title"] for h in p_ol["headings"]]
        self.assertEqual(titles, ["指南标题", "报名截止核查", "重复标题", "重复标题"])

        # read-section requires EXACT match (no prefix fallback)
        p_pref, c_pref = run_read_section(str(self.vault), "community", doc_rel, "报名截止")
        self.assertEqual(c_pref, 1)
        self.assertEqual(p_pref["reason"], "HEADING_NOT_FOUND")

        p_amb, c_amb = run_read_section(str(self.vault), "community", doc_rel, "重复标题")
        self.assertEqual(c_amb, 1)
        self.assertEqual(p_amb["reason"], "AMBIGUOUS_HEADING")

        p_ok, c_ok = run_read_section(str(self.vault), "community", doc_rel, "报名截止核查", max_output_bytes=40)
        self.assertEqual(c_ok, 0)
        self.assertTrue(p_ok["truncated"])
        self.assertLessEqual(p_ok["returned_bytes"], 40)

        # Search: two-char & single-char CJK, snippet truncation, oversized file skipped
        big_file = self.vault / "projects" / "community" / "docs" / "big.md"
        big_file.write_bytes(b"a" * (MAX_FILE_BYTES + 1))
        p_s2, c_s2 = run_search(str(self.vault), "community", "报名", max_snippet_chars=24)
        self.assertEqual(c_s2, 0)
        self.assertGreaterEqual(p_s2["hit_count"], 1)
        self.assertEqual(p_s2["skipped_oversized"], 1)
        self.assertFalse(p_s2["coverage_complete"])

        p_s1, c_s1 = run_search(str(self.vault), "community", "锁")
        self.assertEqual(c_s1, 0)
        self.assertGreaterEqual(p_s1["hit_count"], 1)

        # Hit cap truncation (50 hits)
        many = self.vault / "projects" / "community" / "docs" / "many.md"
        many.write_text("\n".join(f"命中词 行{i}" for i in range(60)) + "\n", encoding="utf-8")
        p_cap, c_cap = run_search(str(self.vault), "community", "命中词")
        self.assertEqual(c_cap, 0)
        self.assertEqual(p_cap["hit_count"], 50)
        self.assertTrue(p_cap["truncated"])

        # Isolation: single-page cannot read sibling, frozen/unregistered rejected, multi-seg id rejected
        p_sib, c_sib = run_outline(str(self.vault), "reading-plan", "projects/community/README.md")
        self.assertEqual(c_sib, 1)
        self.assertEqual(p_sib["reason"], "OUTSIDE_PROJECT_SCOPE")
        for bad_proj, exp in (("frozen-one", "PROJECT_FROZEN"), ("unreg", "PROJECT_NOT_REGISTERED"), ("a/b", "INVALID_PROJECT_ID")):
            p_b, c_b = run_search(str(self.vault), bad_proj, "秘密词")
            self.assertEqual(c_b, 1, bad_proj)
            self.assertEqual(p_b["reason"], exp, bad_proj)

    def test_archive_hops_cycles_ambiguity_single_move_and_cold_plan(self) -> None:
        v = self.work / "arch-vault"
        (v / "projects" / "alpha" / "docs").mkdir(parents=True)
        (v / "projects" / "beta").mkdir(parents=True)
        (v / "projects" / "archive-dest").mkdir(parents=True)
        (v / "AI-INDEX.md").write_text(
            "| Alpha | 拆分 | [README](projects/alpha/README.md) | [CURRENT](projects/alpha/CURRENT.md) |\n"
            "| Beta | 单页 | [beta](projects/beta/beta.md) | 同左 |\n",
            encoding="utf-8",
        )
        # 5-hop chain with a cycle: hop0 -> hop1 -> hop2 -> hop3 -> hop4 -> hop5 (plus hop2 -> hop1)
        (v / "projects" / "alpha" / "README.md").write_text("See [[hop1#sec|alias]]\n", encoding="utf-8")
        (v / "projects" / "alpha" / "CURRENT.md").write_text("Current\n", encoding="utf-8")
        (v / "projects" / "beta" / "beta.md").write_text("Beta\n", encoding="utf-8")
        (v / "projects" / "alpha" / "docs" / "hop1.md").write_text("Link [h2](hop2.md)\n", encoding="utf-8")
        (v / "projects" / "alpha" / "docs" / "hop2.md").write_text("Cycle [h1](hop1.md) and [h3](hop3.md)\n", encoding="utf-8")
        (v / "projects" / "alpha" / "docs" / "hop3.md").write_text("Next [h4](hop4.md)\n", encoding="utf-8")
        (v / "projects" / "alpha" / "docs" / "hop4.md").write_text("Edge [h5](hop5.md)\n", encoding="utf-8")
        (v / "projects" / "alpha" / "docs" / "hop5.md").write_text("Deep\n", encoding="utf-8")

        layout_res = detect_layout(str(v))
        self.assertEqual(layout_res["status"], PASS)
        deps = trace_active_dependencies(v.resolve(strict=True), layout_res)
        self.assertTrue(deps["boundary_exceeded"])
        self.assertFalse(deps["safe_to_judge"])
        self.assertIn("projects/alpha/docs/hop4.md", deps["reachable"])
        self.assertNotIn("projects/alpha/docs/hop5.md", deps["reachable"])

        # Remove hop5 link -> clean 4-hop graph; add final/old version pair & orphan file
        (v / "projects" / "alpha" / "docs" / "hop4.md").write_text("End\n", encoding="utf-8")
        old_v = v / "projects" / "alpha" / "docs" / "spec-v1.0.md"
        new_v = v / "projects" / "alpha" / "docs" / "spec-v2.0.md"
        old_bytes = b"# Old v1.0 2026-01-01\n"
        old_v.write_bytes(old_bytes)
        new_v.write_bytes(b"# New v2.0 2026-02-01\n")

        # Final version protected
        p_fin, c_fin = run_archive_old(str(v), "projects/alpha/docs/spec-v2.0.md")
        self.assertEqual(c_fin, 1)
        self.assertIn("FINAL_EVIDENCE_PROTECTED", p_fin["blockers"])
        self.assertFalse(p_fin["can_move"])

        # Active dependency protected
        p_dep, c_dep = run_archive_old(str(v), "projects/alpha/docs/hop2.md")
        self.assertEqual(c_dep, 1)
        self.assertIn("ACTIVE_DEPENDENCY_BLOCKED", p_dep["blockers"])

        # Preview old unreferenced version succeeds with can_move=False
        p_pre, c_pre = run_archive_old(
            str(v), "projects/alpha/docs/spec-v1.0.md", dest_dir_rel="projects/archive-dest"
        )
        self.assertEqual(c_pre, 0, p_pre)
        self.assertEqual(p_pre["reason"], "PREVIEW_OK")
        self.assertFalse(p_pre["can_move"])
        self.assertTrue(p_pre["eligible_if_approved"])

        # Single approved apply with isolated backup + reversible receipt
        bak_dir = self.work / "arch-bak"
        bak_dir.mkdir()
        p_mov, c_mov = run_archive_old(
            str(v),
            "projects/alpha/docs/spec-v1.0.md",
            dest_dir_rel="projects/archive-dest",
            backup_dir_str=str(bak_dir),
            expected_sha256=sha256_bytes(old_bytes),
            apply=True,
        )
        self.assertEqual(c_mov, 0, p_mov)
        self.assertEqual(p_mov["reason"], "MOVED_WITH_RECEIPT")
        self.assertFalse(old_v.exists())
        self.assertEqual((v / "projects" / "archive-dest" / "spec-v1.0.md").read_bytes(), old_bytes)
        self.assertEqual((bak_dir / str(p_mov["backup_name"])).read_bytes(), old_bytes)
        self.assertTrue((bak_dir / str(p_mov["receipt_name"])).exists())

        # Ambiguous bare wikilink blocks archive-old
        (v / "projects" / "alpha" / "docs" / "dup.md").write_text("d1\n", encoding="utf-8")
        (v / "projects" / "beta" / "dup.md").write_text("d2\n", encoding="utf-8")
        (v / "projects" / "alpha" / "README.md").write_text("Ambig [[dup]]\n", encoding="utf-8")
        orphan = v / "projects" / "alpha" / "docs" / "orphan.md"
        orphan.write_text("o\n", encoding="utf-8")
        p_amb, c_amb = run_archive_old(str(v), "projects/alpha/docs/orphan.md", dest_dir_rel="projects/archive-dest")
        self.assertEqual(c_amb, 1)
        self.assertIn("AMBIGUOUS_WIKILINK_BLOCKED", p_amb["blockers"])

        # Cold archive plan: missing evidence -> UNKNOWN, complete evidence -> PASS, can_move ALWAYS False
        plan_out1 = self.work / "plan-incomplete.json"
        p_pi, c_pi = run_archive_plan(str(v), "projects/archive-dest", str(plan_out1))
        self.assertEqual(c_pi, 1)
        self.assertEqual(p_pi["status"], UNKNOWN)
        self.assertFalse(p_pi["can_move"])
        plan_data1 = json.loads(plan_out1.read_text(encoding="utf-8"))
        self.assertFalse(plan_data1["can_move"])
        self.assertTrue(all(it["can_move"] is False for it in plan_data1["items"]))

        plan_out2 = self.work / "plan-complete.json"
        p_pc, c_pc = run_archive_plan(
            str(v), "projects/archive-dest", str(plan_out2),
            today_str="2026-12-26", media_id="DISK-OFFLINE-01", copy_verified=True,
        )
        self.assertEqual(c_pc, 0, p_pc)
        self.assertEqual(p_pc["status"], PASS)
        self.assertFalse(p_pc["can_move"])
        self.assertTrue((v / "projects" / "archive-dest" / "spec-v1.0.md").exists())

    def test_locks_and_cli_smoke(self) -> None:
        # Non-Windows returns UNKNOWN
        with mock.patch("ops.locks.os.name", "posix"):
            p_nw, c_nw = run_check_locks()
            self.assertEqual(c_nw, 1)
            self.assertEqual(p_nw["status"], UNKNOWN)
            self.assertEqual(p_nw["reason"], "UNSUPPORTED_PLATFORM")
            self.assertFalse(p_nw["directory_lock_verified"])

        # Snapshot failure returns UNKNOWN
        if os.name == "nt":
            with mock.patch("ops.locks._snapshot_process_counts_windows", side_effect=OSError("boom")):
                p_sf, c_sf = run_check_locks()
                self.assertEqual(c_sf, 1)
                self.assertEqual(p_sf["status"], UNKNOWN)
                self.assertEqual(p_sf["reason"], "SNAPSHOT_FAILED")
                self.assertFalse(p_sf["directory_lock_verified"])

            # Real Windows snapshot
            p_real, c_real = run_check_locks()
            self.assertEqual(c_real, 0, p_real)
            self.assertIn(p_real["status"], (PASS, WARN))
            self.assertFalse(p_real["directory_lock_verified"])
            self.assertTrue(p_real["manual_confirmation_required"])
            self.assertEqual(set(p_real["counts"].keys()), set(WATCHED_PROCESSES))  # type: ignore[union-attr]

        # CLI smoke checks
        proc_ru = _run_cli("read-user", "--root", str(self.vault))
        self.assertEqual(proc_ru.returncode, 0, proc_ru.stderr)
        self.assertNotIn(self.l2_sentinel, proc_ru.stdout + proc_ru.stderr)

        proc_cl = _run_cli("check-locks", "--json")
        self.assertEqual(proc_cl.returncode, 0, proc_cl.stderr)
        cl_json = json.loads(proc_cl.stdout)
        self.assertFalse(cl_json["directory_lock_verified"])
        self.assertNotIn("pid", proc_cl.stdout.casefold())

        proc_ol = _run_cli("outline", "--root", str(self.vault), "--project", "community", "--file", "projects/community/README.md")
        self.assertEqual(proc_ol.returncode, 0, proc_ol.stderr)

        proc_ao = _run_cli("archive-old", "--root", str(self.vault), "--target", "projects/community/README.md")
        self.assertEqual(proc_ao.returncode, 1)
        self.assertFalse(json.loads(proc_ao.stdout)["can_move"])


if __name__ == "__main__":
    unittest.main()
