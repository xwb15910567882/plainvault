"""Unit and CLI tests for P4b (`profile`, `reader`, `archive`, `locks`) incl. all 8 review fixes."""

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
from ops import archive as archive_mod  # noqa: E402
from ops.archive import run_archive_old, run_archive_plan, trace_active_dependencies  # noqa: E402
from ops.layout import detect_layout  # noqa: E402
from ops.locks import WATCHED_PROCESSES, run_check_locks  # noqa: E402
from ops.profile import run_read_user  # noqa: E402
from ops.reader import MAX_FILE_BYTES, MAX_OUTPUT_BYTES, run_outline, run_read_section, run_search  # noqa: E402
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
        [sys.executable, "-B", "-X", "utf8", "-m", "ops", *args],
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
        self.addCleanup(lambda: setattr(archive_mod, "_move_id_hook", None))

    def test_profile_l1_map_exact_section_and_rejections(self) -> None:
        # Default returns ONLY L1 map, no body, no L2 sentinel
        p_map, c_map = run_read_user(str(self.vault))
        self.assertEqual(c_map, 0, p_map)
        self.assertEqual(p_map["status"], PASS)
        self.assertEqual(p_map["l1_map"], sorted(["工作语言与输出偏好", "常用工作节奏", "长期关注主题", "非敏感个人背景", "AI使用习惯", "工作方式与协作偏好"]))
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

        # Duplicate heading, missing L1 map, and hardlink rejected
        user_file = self.vault / "personal" / "USER.md"
        orig_user = user_file.read_text(encoding="utf-8")
        user_file.write_text(orig_user + "\n## 工作语言与输出偏好\n\n重复\n", encoding="utf-8")
        p_dup, c_dup = run_read_user(str(self.vault), section="工作语言与输出偏好")
        self.assertEqual(c_dup, 1)
        self.assertEqual(p_dup["reason"], "DUPLICATE_HEADING")

        user_file.write_text("# 无地图\n\n## 工作语言与输出偏好\n正文\n", encoding="utf-8")
        p_nomap, c_nomap = run_read_user(str(self.vault))
        self.assertEqual(c_nomap, 1)
        self.assertEqual(p_nomap["reason"], "USER_L1_MAP_INVALID")

        # Review #1: CJK immediately after L2 (`### L2个人信息`), fenced map entry, duplicate & unapproved map entries
        user_file.write_text(
            "## L1 标题地图\n- 常用工作节奏\n\n"
            "## 常用工作节奏\n\n### L2个人信息\n\n" + self.l2_sentinel + "\n",
            encoding="utf-8",
        )
        p_cjk, c_cjk = run_read_user(str(self.vault), section="常用工作节奏")
        self.assertEqual(c_cjk, 1)
        self.assertEqual(p_cjk["reason"], "NESTED_SECTION_ESCALATION_REJECTED")
        self.assertNotIn(self.l2_sentinel, json.dumps(p_cjk, ensure_ascii=False))
        proc_cjk = _run_cli("read-user", "--root", str(self.vault), "--section", "常用工作节奏")
        self.assertEqual(proc_cjk.returncode, 1)
        self.assertNotIn(self.l2_sentinel, proc_cjk.stdout + proc_cjk.stderr)

        # Fenced map entry must be ignored -> empty map
        user_file.write_text(
            "## L1 标题地图\n```markdown\n- 常用工作节奏\n```\n\n## 常用工作节奏\n正文\n",
            encoding="utf-8",
        )
        p_fence, c_fence = run_read_user(str(self.vault), section="常用工作节奏")
        self.assertEqual(c_fence, 1)
        self.assertEqual(p_fence["reason"], "USER_L1_MAP_EMPTY")

        # Duplicate map entry rejected
        user_file.write_text(
            "## L1 标题地图\n- 常用工作节奏\n- 常用工作节奏\n\n## 常用工作节奏\n正文\n",
            encoding="utf-8",
        )
        p_dmap, c_dmap = run_read_user(str(self.vault), section="常用工作节奏")
        self.assertEqual(c_dmap, 1)
        self.assertEqual(p_dmap["reason"], "USER_L1_MAP_DUPLICATE")

        # Unapproved map entry rejected
        user_file.write_text(
            "## L1 标题地图\n- 常用工作节奏\n- 未获批分区\n\n## 常用工作节奏\n正文\n",
            encoding="utf-8",
        )
        p_umap, c_umap = run_read_user(str(self.vault))
        self.assertEqual(c_umap, 1)
        self.assertEqual(p_umap["reason"], "USER_L1_MAP_UNAPPROVED_ENTRY")

        # Hardlink rejected
        user_file.write_text(orig_user, encoding="utf-8")
        hl = self.vault / "personal" / "USER-link.md"
        os.link(user_file, hl)
        self.addCleanup(lambda: hl.unlink() if hl.exists() else None)
        p_hl, c_hl = run_read_user(str(self.vault))
        self.assertEqual(c_hl, 1)
        self.assertEqual(p_hl["reason"], "HARDLINK_DETECTED")

    def test_search_window_and_coverage(self) -> None:
        doc = self.vault / "projects/community/window.md"
        line = "ß" * 300 + "Straße 编号K93" + "尾" * 60
        doc.write_text(line + "\n" + line, encoding="utf-8")
        def search(query):
            return run_search(str(self.vault), "community", query,
                              max_hits=1, max_snippet_chars=24)

        result, code = search("编号K93 STRASSE")
        self.assertEqual(code, 0)
        hit = result["hits"][0]
        self.assertIn("Straße 编号K93", hit["snippet"])
        self.assertIn(hit["snippet"], line)
        self.assertLessEqual(len(hit["snippet"]), 24)
        self.assertEqual(hit["line"], 1)
        self.assertTrue(result["snippet_truncated"])
        self.assertTrue(result["hit_limit_reached"])
        self.assertFalse(result["coverage_complete"])
        doc.write_text("K93start" + "甲" * 100 + "K93end", encoding="utf-8")
        far, _ = search("K93end K93start")
        self.assertIn("K93end", far["hits"][0]["snippet"])
        self.assertTrue(far["coverage_complete"])
        self.assertTrue(far["snippet_truncated"])
        missing, _ = search("neverK93")
        self.assertEqual(missing["hits"], [])
        self.assertTrue(missing["coverage_complete"])
        self.assertNotEqual(search("  ")[1], 0)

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

        # Project-relative paths (primary contract form) AND vault-relative compatible form
        for f_arg in ("docs/guide.md", doc_rel):
            p_ol, c_ol = run_outline(str(self.vault), "community", f_arg)
            self.assertEqual(c_ol, 0, (f_arg, p_ol))
            self.assertEqual([h["title"] for h in p_ol["headings"]], ["指南标题", "报名截止核查", "重复标题", "重复标题"])

        p_rel_rm, c_rel_rm = run_outline(str(self.vault), "community", "README.md")
        self.assertEqual(c_rel_rm, 0, p_rel_rm)
        p_single_rel, c_single_rel = run_outline(str(self.vault), "reading-plan", "reading-plan.md")
        self.assertEqual(c_single_rel, 0, p_single_rel)

        # Review #2: strasse MUST NOT read unregistered straße (casefold collision)
        ss_vault = self.work / "strasse-vault"
        (ss_vault / "projects" / "strasse").mkdir(parents=True)
        (ss_vault / "projects" / "straße").mkdir(parents=True)
        (ss_vault / "projects" / "strasse" / "README.md").write_text("# OK\n合法内容\n", encoding="utf-8")
        (ss_vault / "projects" / "straße" / "README.md").write_text("# NO\nUNREG_SHARP_S_SENTINEL\n", encoding="utf-8")
        (ss_vault / "AI-INDEX.md").write_text("- [strasse](projects/strasse/README.md)\n", encoding="utf-8")
        p_ss, c_ss = run_read_section(str(ss_vault), "strasse", "projects/straße/README.md", "NO")
        self.assertEqual(c_ss, 1)
        self.assertEqual(p_ss["reason"], "OUTSIDE_PROJECT_SCOPE")
        self.assertNotIn("UNREG_SHARP_S_SENTINEL", json.dumps(p_ss, ensure_ascii=False))

        # read-section requires EXACT match (no prefix fallback)
        p_pref, c_pref = run_read_section(str(self.vault), "community", "docs/guide.md", "报名截止")
        self.assertEqual(c_pref, 1)
        self.assertEqual(p_pref["reason"], "HEADING_NOT_FOUND")

        p_amb, c_amb = run_read_section(str(self.vault), "community", "docs/guide.md", "重复标题")
        self.assertEqual(c_amb, 1)
        self.assertEqual(p_amb["reason"], "AMBIGUOUS_HEADING")

        p_ok, c_ok = run_read_section(str(self.vault), "community", "docs/guide.md", "报名截止核查", max_output_bytes=40)
        self.assertEqual(c_ok, 0)
        self.assertTrue(p_ok["truncated"])
        self.assertLessEqual(p_ok["returned_bytes"], 40)

        # Review #3: outline 64 KiB JSON budget with 1100 headings
        huge_doc = self.vault / "projects" / "community" / "docs" / "many-heads.md"
        huge_doc.write_text("\n".join(f"## 标题编号{i:04d} 内容示例" for i in range(1100)) + "\n", encoding="utf-8")
        p_huge, c_huge = run_outline(str(self.vault), "community", "docs/many-heads.md")
        self.assertEqual(c_huge, 0)
        serialized = json.dumps(p_huge, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.assertLessEqual(len(serialized), MAX_OUTPUT_BYTES)
        self.assertTrue(p_huge["truncated"])
        self.assertEqual(p_huge["total_headings"], 1100)
        self.assertLess(p_huge["returned_headings"], 1100)

        # Search: two-char & single-char CJK, snippet truncation vs early stop coverage_complete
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

        # Early stop on max_hits=1 across multiple files MUST set coverage_complete=False
        big_file.unlink()
        (self.vault / "projects" / "community" / "docs" / "m1.md").write_text("早停词 A\n", encoding="utf-8")
        (self.vault / "projects" / "community" / "docs" / "m2.md").write_text("早停词 B\n", encoding="utf-8")
        p_early, c_early = run_search(str(self.vault), "community", "早停词", max_hits=1)
        self.assertEqual(c_early, 0)
        self.assertEqual(p_early["hit_count"], 1)
        self.assertTrue(p_early["hit_limit_reached"])
        self.assertTrue(p_early["truncated"])
        self.assertFalse(p_early["coverage_complete"])

        # Snippet truncation alone with full scan keeps coverage_complete=True
        (self.vault / "projects" / "community" / "docs" / "longsnip.md").write_text(
            "短检词 " + ("填充" * 60) + "\n", encoding="utf-8"
        )
        p_sn, c_sn = run_search(str(self.vault), "community", "短检词", max_snippet_chars=24)
        self.assertEqual(c_sn, 0)
        self.assertEqual(p_sn["hit_count"], 1)
        self.assertTrue(p_sn["snippet_truncated"])
        self.assertFalse(p_sn["hit_limit_reached"])
        self.assertTrue(p_sn["coverage_complete"])

        # Hit cap truncation (50 hits)
        many = self.vault / "projects" / "community" / "docs" / "many.md"
        many.write_text("\n".join(f"命中词 行{i}" for i in range(60)) + "\n", encoding="utf-8")
        p_cap, c_cap = run_search(str(self.vault), "community", "命中词")
        self.assertEqual(c_cap, 0)
        self.assertEqual(p_cap["hit_count"], 50)
        self.assertTrue(p_cap["truncated"])
        self.assertFalse(p_cap["coverage_complete"])

        # Isolation: single-page cannot read sibling, frozen/unregistered rejected, multi-seg id rejected
        p_sib, c_sib = run_outline(str(self.vault), "reading-plan", "projects/community/README.md")
        self.assertEqual(c_sib, 1)
        self.assertEqual(p_sib["reason"], "OUTSIDE_PROJECT_SCOPE")
        for bad_proj, exp in (("frozen-one", "PROJECT_FROZEN"), ("unreg", "PROJECT_NOT_REGISTERED"), ("a/b", "INVALID_PROJECT_ID")):
            p_b, c_b = run_search(str(self.vault), bad_proj, "秘密词")
            self.assertEqual(c_b, 1, bad_proj)
            self.assertEqual(p_b["reason"], exp, bad_proj)

    def test_archive_deps_embeds_frozen_versions_receipts_and_cold_plan(self) -> None:
        v = self.work / "arch-vault"
        (v / "projects" / "alpha" / "docs").mkdir(parents=True)
        (v / "inbox").mkdir(parents=True)
        (v / "projects" / "archive-dest").mkdir(parents=True)
        # Register alpha (split), beta (valid single-page directly under projects/), and f (frozen)
        (v / "AI-INDEX.md").write_text(
            "| Alpha | 拆分 | [README](projects/alpha/README.md) | [CURRENT](projects/alpha/CURRENT.md) |\n"
            "| Beta | 单页 | [beta](projects/beta.md) | 同左 |\n"
            "## 冻结项目\n"
            "- [frozen](projects/f.md)\n",
            encoding="utf-8",
        )
        (v / "inbox" / "quick-notes.md").write_text("Inbox note\n", encoding="utf-8")
        (v / "projects" / "beta.md").write_text("Beta refs [bref](alpha/docs/beta-ref.md)\n", encoding="utf-8")
        (v / "projects" / "alpha" / "docs" / "beta-ref.md").write_text("Referenced by beta\n", encoding="utf-8")
        (v / "projects" / "f.md").write_text("FROZEN_SECRET_BODY\n", encoding="utf-8")

        # 5-hop chain with cycle: hop0 -> hop1 -> hop2 -> hop3 -> hop4 -> hop5 (plus hop2 -> hop1)
        (v / "projects" / "alpha" / "README.md").write_text("See [[hop1#sec|alias]]\n", encoding="utf-8")
        (v / "projects" / "alpha" / "CURRENT.md").write_text("Current\n", encoding="utf-8")
        (v / "projects" / "alpha" / "docs" / "hop1.md").write_text("Link [h2](hop2.md)\n", encoding="utf-8")
        (v / "projects" / "alpha" / "docs" / "hop2.md").write_text("Cycle [h1](hop1.md) and [h3](hop3.md)\n", encoding="utf-8")
        (v / "projects" / "alpha" / "docs" / "hop3.md").write_text("Next [h4](hop4.md)\n", encoding="utf-8")
        (v / "projects" / "alpha" / "docs" / "hop4.md").write_text("Edge [h5](hop5.md)\n", encoding="utf-8")
        (v / "projects" / "alpha" / "docs" / "hop5.md").write_text("Deep\n", encoding="utf-8")

        layout_res = detect_layout(str(v))
        self.assertEqual(layout_res["status"], PASS)
        deps = trace_active_dependencies(v.resolve(strict=True), layout_res)
        self.assertIn("projects/alpha/README.md", deps["seeds"])
        self.assertIn("projects/beta.md", deps["seeds"])
        self.assertTrue(deps["boundary_exceeded"])
        self.assertFalse(deps["safe_to_judge"])
        self.assertIn("projects/alpha/docs/hop4.md", deps["reachable"])
        self.assertNotIn("projects/alpha/docs/hop5.md", deps["reachable"])
        self.assertIn("projects/alpha/docs/beta-ref.md", deps["reachable"])

        # Trim hop5 link so graph is clean 4-hop
        (v / "projects" / "alpha" / "docs" / "hop4.md").write_text("End\n", encoding="utf-8")

        # Review #4: embed ![[x]], cross-zone [[inbox/quick-notes]], missing md, unresolved [[unknown]], beta-ref
        (v / "projects" / "alpha" / "docs" / "emb.md").write_text("Embed body\n", encoding="utf-8")
        (v / "projects" / "alpha" / "CURRENT.md").write_text("![[emb]]\n[[inbox/quick-notes]]\n", encoding="utf-8")
        p_emb, c_emb = run_archive_old(str(v), "projects/alpha/docs/emb.md", dest_dir_rel="projects/archive-dest")
        self.assertEqual(c_emb, 1)
        self.assertIn("ACTIVE_DEPENDENCY_BLOCKED", p_emb["blockers"])
        p_inb, c_inb = run_archive_old(str(v), "inbox/quick-notes.md", dest_dir_rel="projects/archive-dest")
        self.assertEqual(c_inb, 1)
        self.assertIn("ACTIVE_DEPENDENCY_BLOCKED", p_inb["blockers"])
        p_bref, c_bref = run_archive_old(str(v), "projects/alpha/docs/beta-ref.md", dest_dir_rel="projects/archive-dest")
        self.assertEqual(c_bref, 1)
        self.assertIn("ACTIVE_DEPENDENCY_BLOCKED", p_bref["blockers"])

        orphan = v / "projects" / "alpha" / "docs" / "orphan.md"
        orphan.write_text("orphan\n", encoding="utf-8")
        for bad_link in ("[m](missing.md)", "[[unknown]]"):
            (v / "projects" / "alpha" / "CURRENT.md").write_text(bad_link + "\n", encoding="utf-8")
            p_unv, c_unv = run_archive_old(str(v), "projects/alpha/docs/orphan.md", dest_dir_rel="projects/archive-dest")
            self.assertEqual(c_unv, 1, bad_link)
            self.assertIn("DEPENDENCY_CHECK_INCOMPLETE", p_unv["blockers"], bad_link)
        (v / "projects" / "alpha" / "CURRENT.md").write_text("Current\n", encoding="utf-8")

        # Review #5: frozen target rejected with ZERO body reads
        orig_read_restricted = archive_mod.read_restricted_bytes
        read_targets: list[str] = []

        def _spy_read(root_p: Path, rel_p: str, **kwargs: object):
            read_targets.append(rel_p)
            return orig_read_restricted(root_p, rel_p, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(archive_mod, "read_restricted_bytes", side_effect=_spy_read):
            p_frz, c_frz = run_archive_old(str(v), "projects/f.md", dest_dir_rel="projects/archive-dest")
        self.assertEqual(c_frz, 1)
        self.assertEqual(p_frz["reason"], "FROZEN_PROJECT_TARGET_BLOCKED")
        self.assertFalse(any("f.md" in t for t in read_targets))

        # Review #5: fake higher-version directory MUST NOT satisfy successor check; sole rollback window protected
        s1 = v / "projects" / "alpha" / "docs" / "s-v1.0.md"
        s1.write_bytes(b"v1 content\n")
        (v / "projects" / "alpha" / "docs" / "s-v2.0.md").mkdir()
        p_fake_dir, c_fake_dir = run_archive_old(str(v), "projects/alpha/docs/s-v1.0.md", dest_dir_rel="projects/archive-dest")
        self.assertEqual(c_fake_dir, 1)
        self.assertIn("FINAL_EVIDENCE_PROTECTED", p_fake_dir["blockers"])
        (v / "projects" / "alpha" / "docs" / "s-v2.0.md").rmdir()

        # Real v2.0 + v1.0: v2.0 is final, v1.0 is sole direct rollback fallback
        s2 = v / "projects" / "alpha" / "docs" / "s-v2.0.md"
        s2.write_bytes(b"v2 content\n")
        p_win, c_win = run_archive_old(str(v), "projects/alpha/docs/s-v1.0.md", dest_dir_rel="projects/archive-dest")
        self.assertEqual(c_win, 1)
        self.assertIn("ROLLBACK_WINDOW_OPEN_PROTECTED", p_win["blockers"])
        p_fin, c_fin = run_archive_old(str(v), "projects/alpha/docs/s-v2.0.md", dest_dir_rel="projects/archive-dest")
        self.assertEqual(c_fin, 1)
        self.assertIn("FINAL_EVIDENCE_PROTECTED", p_fin["blockers"])

        # Add v3.0 real file -> now v1.0 has >=2 higher real versions and can preview/move
        s3 = v / "projects" / "alpha" / "docs" / "s-v3.0.md"
        s3.write_bytes(b"v3 content\n")
        s1_bytes = s1.read_bytes()
        s1_sha = sha256_bytes(s1_bytes)
        p_pre, c_pre = run_archive_old(str(v), "projects/alpha/docs/s-v1.0.md", dest_dir_rel="projects/archive-dest")
        self.assertEqual(c_pre, 0, p_pre)
        self.assertEqual(p_pre["reason"], "PREVIEW_OK")
        self.assertFalse(p_pre["can_move"])

        # Review #6: prepare receipt conflict preserves source & pre-existing receipt
        bak_dir = self.work / "arch-bak"
        bak_dir.mkdir()
        archive_mod._move_id_hook = lambda: "conflict1"
        pre_rec = bak_dir / "archive-prepare-conflict1.json"
        pre_rec.write_bytes(b'{"keep":true}\n')
        p_pf, c_pf = run_archive_old(
            str(v), "projects/alpha/docs/s-v1.0.md",
            dest_dir_rel="projects/archive-dest", backup_dir_str=str(bak_dir),
            expected_sha256=s1_sha, apply=True,
        )
        self.assertEqual(c_pf, 1)
        self.assertEqual(p_pf["reason"], "RECEIPT_PREPARE_FAILED")
        self.assertEqual(p_pf["state"], "SOURCE_PRESERVED_COPY_CREATED")
        self.assertTrue(s1.exists())
        self.assertEqual(pre_rec.read_bytes(), b'{"keep":true}\n')
        self.assertTrue((v / "projects" / "archive-dest" / "s-v1.0.md").exists())
        # Clean dest copy before next receipt test
        (v / "projects" / "archive-dest" / "s-v1.0.md").unlink()

        # Review #6: complete receipt failure still leaves persisted PREPARED receipt
        orig_wne = archive_mod.write_new_exclusive

        def _fail_arec(path: Path, data: bytes, *, temp_prefix: str = "safe"):
            if temp_prefix == "arec":
                return False, "INJECTED_COMPLETE_FAILURE"
            return orig_wne(path, data, temp_prefix=temp_prefix)

        archive_mod._move_id_hook = lambda: "compfail1"
        with mock.patch.object(archive_mod, "write_new_exclusive", side_effect=_fail_arec):
            p_cf, c_cf = run_archive_old(
                str(v), "projects/alpha/docs/s-v1.0.md",
                dest_dir_rel="projects/archive-dest", backup_dir_str=str(bak_dir),
                expected_sha256=s1_sha, apply=True,
            )
        self.assertEqual(c_cf, 1)
        self.assertEqual(p_cf["reason"], "COMPLETE_RECEIPT_FAILED")
        self.assertTrue((bak_dir / "archive-prepare-compfail1.json").exists())
        self.assertEqual(p_cf["target_rel"], "projects/alpha/docs/s-v1.0.md")
        self.assertEqual(p_cf["sha256"], s1_sha)

        # Normal single move with two-phase receipts
        s1.write_bytes(s1_bytes)
        (v / "projects" / "archive-dest" / "s-v1.0.md").unlink()
        archive_mod._move_id_hook = lambda: "okmove1"
        p_ok, c_ok = run_archive_old(
            str(v), "projects/alpha/docs/s-v1.0.md",
            dest_dir_rel="projects/archive-dest", backup_dir_str=str(bak_dir),
            expected_sha256=s1_sha, apply=True,
        )
        self.assertEqual(c_ok, 0, p_ok)
        self.assertEqual(p_ok["state"], "MOVED_COMPLETED")
        self.assertFalse(s1.exists())
        self.assertEqual((v / "projects" / "archive-dest" / "s-v1.0.md").read_bytes(), s1_bytes)
        self.assertEqual((bak_dir / str(p_ok["backup_name"])).read_bytes(), s1_bytes)
        self.assertTrue((bak_dir / str(p_ok["prepare_receipt_name"])).exists())
        self.assertTrue((bak_dir / str(p_ok["receipt_name"])).exists())

        # Review #7: cold archive plan rejects future prose date & missing succession; passes explicit structured meta
        cold_bad = v / "projects" / "cold-bad"
        cold_bad.mkdir()
        (cold_bad / "temp-card.md").write_text("# 会议纪要\n下次会议时间：2027-05-01\n", encoding="utf-8")
        out_bad = self.work / "plan-bad.json"
        p_cb, c_cb = run_archive_plan(
            str(v), "projects/cold-bad", str(out_bad),
            today_str="2026-12-26", media_id="DISK-01", copy_verified=True,
        )
        self.assertEqual(c_cb, 1)
        self.assertEqual(p_cb["status"], UNKNOWN)
        self.assertFalse(p_cb["can_move"])
        self.assertIn("DATE_BASIS_MISSING", p_cb["evidence_issues"])
        self.assertIn("DIRECT_SUCCESSOR_MISSING", p_cb["evidence_issues"])

        # Future structured date rejected
        cold_fut = v / "projects" / "cold-fut"
        cold_fut.mkdir()
        (cold_fut / "temp-card.md").write_text("接替日期: 2027-05-01\n直接接替: v2\n", encoding="utf-8")
        out_fut = self.work / "plan-fut.json"
        p_cfut, c_cfut = run_archive_plan(
            str(v), "projects/cold-fut", str(out_fut),
            today_str="2026-12-26", media_id="DISK-01", copy_verified=True,
        )
        self.assertEqual(c_cfut, 1)
        self.assertEqual(p_cfut["status"], UNKNOWN)
        self.assertIn("FUTURE_DATE_BASIS", p_cfut["evidence_issues"])

        # Complete structured metadata >=90d old version & >=30d direct-successor temp card
        cold_good = v / "projects" / "cold-good"
        cold_good.mkdir()
        (cold_good / "doc-v1.0.md").write_text("接替日期: 2026-08-01\n后续批次: B-2026-08\n", encoding="utf-8")
        (cold_good / "temp-card-01.md").write_text("接替日期: 2026-11-01\n直接接替: summary-v1.0.md\n", encoding="utf-8")
        out_good = self.work / "plan-good.json"
        p_cg, c_cg = run_archive_plan(
            str(v), "projects/cold-good", str(out_good),
            today_str="2026-12-26", media_id="DISK-OFFLINE-01", copy_verified=True,
        )
        self.assertEqual(c_cg, 0, p_cg)
        self.assertEqual(p_cg["status"], PASS)
        self.assertFalse(p_cg["can_move"])
        plan_json = json.loads(out_good.read_text(encoding="utf-8"))
        self.assertTrue(all(it["can_move"] is False for it in plan_json["items"]))
        stages = {Path(it["rel_path"]).name: it["retention_stage"] for it in plan_json["items"]}
        self.assertEqual(stages["doc-v1.0.md"], "STAGE_90D_ELIGIBLE_FOR_REVIEW")
        self.assertEqual(stages["temp-card-01.md"], "TEMP_CARD_30D_ELIGIBLE_FOR_REVIEW")

    def test_archive_review2_identity_frozen_plan_equiv_versions_and_cold_meta(self) -> None:
        v = self.work / "arch-r2-vault"
        (v / "projects" / "community" / "docs").mkdir(parents=True)
        (v / "projects" / "fsplit" / "docs").mkdir(parents=True)
        (v / "projects" / "archive-dest").mkdir(parents=True)
        (v / "AI-INDEX.md").write_text(
            "| Community | 拆分 | [README](projects/community/README.md) | [CURRENT](projects/community/CURRENT.md) |\n"
            "## 冻结项目\n"
            "- [frozen-single](projects/f.md)\n"
            "- [frozen-split](projects/fsplit/README.md)\n",
            encoding="utf-8",
        )
        (v / "projects" / "community" / "README.md").write_text("[x](old.md)\n", encoding="utf-8")
        (v / "projects" / "community" / "CURRENT.md").write_text("Current\n", encoding="utf-8")
        old_file = v / "projects" / "community" / "old.md"
        old_bytes = b"active referenced target\n"
        old_file.write_bytes(old_bytes)
        old_sha = sha256_bytes(old_bytes)

        (v / "projects" / "f.md").write_text("FROZEN_SINGLE_SECRET\n", encoding="utf-8")
        (v / "projects" / "fsplit" / "README.md").write_text("FROZEN_SPLIT_SECRET\n", encoding="utf-8")
        (v / "projects" / "fsplit" / "docs" / "note.md").write_text("FROZEN_SPLIT_DOC_SECRET\n", encoding="utf-8")

        bak_dir = self.work / "arch-r2-bak"
        bak_dir.mkdir()
        dest_dir = v / "projects" / "archive-dest"

        # §3.1: target identity None on first lookup only MUST fail closed on BOTH preview and --apply
        orig_fid = archive_mod._file_identity

        def _make_first_none():
            state = {"n": 0}

            def _wrapped(st: os.stat_result):
                state["n"] += 1
                if state["n"] == 1:
                    return None
                return orig_fid(st)

            return _wrapped

        with mock.patch.object(archive_mod, "_file_identity", side_effect=_make_first_none()):
            p_prev_none, c_prev_none = run_archive_old(
                str(v), "projects/community/old.md", dest_dir_rel="projects/archive-dest"
            )
        self.assertEqual(c_prev_none, 1)
        self.assertEqual(p_prev_none["reason"], "FILE_IDENTITY_UNAVAILABLE")
        self.assertFalse(p_prev_none["can_move"])

        with mock.patch.object(archive_mod, "_file_identity", side_effect=_make_first_none()):
            p_app_none, c_app_none = run_archive_old(
                str(v),
                "projects/community/old.md",
                dest_dir_rel="projects/archive-dest",
                backup_dir_str=str(bak_dir),
                expected_sha256=old_sha,
                apply=True,
            )
        self.assertEqual(c_app_none, 1)
        self.assertEqual(p_app_none["reason"], "FILE_IDENTITY_UNAVAILABLE")
        self.assertFalse(p_app_none["can_move"])
        self.assertEqual(old_file.read_bytes(), old_bytes)
        self.assertEqual(list(dest_dir.iterdir()), [])
        self.assertEqual(list(bak_dir.iterdir()), [])

        # Real identity control still detects ACTIVE_DEPENDENCY_BLOCKED
        p_ctrl, c_ctrl = run_archive_old(str(v), "projects/community/old.md", dest_dir_rel="projects/archive-dest")
        self.assertEqual(c_ctrl, 1)
        self.assertIn("ACTIVE_DEPENDENCY_BLOCKED", p_ctrl["blockers"])

        # §3.2a: archive-plan skips frozen single & split entries with ZERO body reads and marks coverage incomplete
        orig_read_restricted = archive_mod.read_restricted_bytes
        read_targets: list[str] = []

        def _spy_read(root_p: Path, rel_p: str, **kwargs: object):
            read_targets.append(rel_p)
            return orig_read_restricted(root_p, rel_p, **kwargs)  # type: ignore[arg-type]

        out_proj = self.work / "plan-proj.json"
        with mock.patch.object(archive_mod, "read_restricted_bytes", side_effect=_spy_read):
            p_plan_proj, c_plan_proj = run_archive_plan(
                str(v), "projects", str(out_proj), today_str="2026-12-26", media_id="DISK-01", copy_verified=True
            )
        self.assertEqual(c_plan_proj, 1)
        self.assertEqual(p_plan_proj["status"], UNKNOWN)
        self.assertFalse(p_plan_proj["can_move"])
        self.assertIn("FROZEN_ITEMS_EXCLUDED_COVERAGE_INCOMPLETE", p_plan_proj["evidence_issues"])
        self.assertFalse(any(t.endswith("f.md") or "fsplit/" in t for t in read_targets), read_targets)
        proj_plan_json = json.loads(out_proj.read_text(encoding="utf-8"))
        skipped = [it for it in proj_plan_json["items"] if it.get("status") == "SKIPPED_FROZEN"]
        self.assertGreaterEqual(len(skipped), 3)
        self.assertTrue(all(it["can_move"] is False for it in proj_plan_json["items"]))

        # Directly targeting a frozen split project dir fails immediately with zero body reads
        read_targets.clear()
        out_fsplit = self.work / "plan-fsplit.json"
        with mock.patch.object(archive_mod, "read_restricted_bytes", side_effect=_spy_read):
            p_fsplit, c_fsplit = run_archive_plan(
                str(v), "projects/fsplit", str(out_fsplit), today_str="2026-12-26", media_id="DISK-01", copy_verified=True
            )
        self.assertEqual(c_fsplit, 1)
        self.assertEqual(p_fsplit["status"], FAIL)
        self.assertEqual(p_fsplit["reason"], "FROZEN_PROJECT_TARGET_BLOCKED")
        self.assertFalse(p_fsplit["can_move"])
        self.assertEqual(read_targets, [])
        self.assertFalse(out_fsplit.exists())

        # §3.2b: equivalent versions (s-v2.0.md & s-v02.0.md) MUST block as AMBIGUOUS_VERSION_FAMILY
        s1 = v / "projects" / "community" / "docs" / "s-v1.0.md"
        s2 = v / "projects" / "community" / "docs" / "s-v2.0.md"
        s02 = v / "projects" / "community" / "docs" / "s-v02.0.md"
        s1.write_bytes(b"v1 content\n")
        s2.write_bytes(b"v2 content\n")
        s02.write_bytes(b"v02 content\n")
        p_eq, c_eq = run_archive_old(str(v), "projects/community/docs/s-v1.0.md", dest_dir_rel="projects/archive-dest")
        self.assertEqual(c_eq, 1)
        self.assertIn("AMBIGUOUS_VERSION_FAMILY", p_eq["blockers"])
        self.assertFalse(p_eq["can_move"])

        # Remove duplicate s-v02.0.md and add real s-v3.0.md -> PREVIEW_OK
        s02.unlink()
        s3 = v / "projects" / "community" / "docs" / "s-v3.0.md"
        s3.write_bytes(b"v3 content\n")
        p_eq_ok, c_eq_ok = run_archive_old(
            str(v), "projects/community/docs/s-v1.0.md", dest_dir_rel="projects/archive-dest"
        )
        self.assertEqual(c_eq_ok, 0, p_eq_ok)
        self.assertEqual(p_eq_ok["reason"], "PREVIEW_OK")
        self.assertFalse(p_eq_ok["can_move"])

        # §3.3: 3 cold-archive counterexamples on versioned doc-v1.0.md
        cases = [
            (
                "no-batch",
                "接替日期: 2026-01-01\n直接接替: v2.0\n",
                ["SUBSEQUENT_BATCH_MISSING"],
            ),
            (
                "conflict-date",
                "接替日期: 2026-01-01\n后续批次: B1\n接替日期: 2027-01-01\n",
                ["CONFLICTING_DATE_BASIS"],
            ),
            (
                "fenced-only",
                "```markdown\n接替日期: 2026-01-01\n后续批次: B1\n```\n",
                ["DATE_BASIS_MISSING", "SUBSEQUENT_BATCH_MISSING"],
            ),
        ]
        for name, body, expected_issues in cases:
            cdir = v / "projects" / f"cold-r2-{name}"
            cdir.mkdir()
            (cdir / "doc-v1.0.md").write_text(body, encoding="utf-8")
            out_c = self.work / f"plan-r2-{name}.json"
            p_c, c_c = run_archive_plan(
                str(v),
                f"projects/cold-r2-{name}",
                str(out_c),
                today_str="2026-12-26",
                media_id="DISK-01",
                copy_verified=True,
            )
            self.assertEqual(c_c, 1, (name, p_c))
            self.assertEqual(p_c["status"], UNKNOWN, (name, p_c))
            self.assertEqual(p_c["reason"], "INSUFFICIENT_COLD_ARCHIVE_EVIDENCE", (name, p_c))
            self.assertFalse(p_c["can_move"], name)
            for issue in expected_issues:
                self.assertIn(issue, p_c["evidence_issues"], (name, p_c))
            plan_c = json.loads(out_c.read_text(encoding="utf-8"))
            self.assertFalse(plan_c["can_move"], name)
            self.assertTrue(all(it["can_move"] is False for it in plan_c["items"]), name)

        # Boundary controls: 29/30/59/60/89/90 days on versioned docs with valid date + batch
        from datetime import date as _date, timedelta as _td

        today = _date(2026, 12, 26)
        bdir = v / "projects" / "cold-r2-bounds"
        bdir.mkdir()
        expected_stages = {
            29: "UNDER_30D",
            30: "STAGE_30D",
            59: "STAGE_30D",
            60: "STAGE_60D",
            89: "STAGE_60D",
            90: "STAGE_90D_ELIGIBLE_FOR_REVIEW",
        }
        for days in expected_stages:
            dt_s = (today - _td(days=days)).isoformat()
            (bdir / f"d{days:02d}-v1.0.md").write_text(f"接替日期: {dt_s}\n后续批次: B-OK\n", encoding="utf-8")
        out_b = self.work / "plan-r2-bounds.json"
        p_b, c_b = run_archive_plan(
            str(v), "projects/cold-r2-bounds", str(out_b), today_str="2026-12-26", media_id="DISK-01", copy_verified=True
        )
        self.assertEqual(c_b, 1, p_b)
        self.assertEqual(p_b["status"], UNKNOWN)
        self.assertFalse(p_b["can_move"])
        self.assertIn("RETENTION_PERIOD_NOT_MET", p_b["evidence_issues"])
        plan_b = json.loads(out_b.read_text(encoding="utf-8"))
        self.assertTrue(all(it["can_move"] is False for it in plan_b["items"]))
        stage_map = {Path(it["rel_path"]).name: it["retention_stage"] for it in plan_b["items"]}
        for days, exp_stage in expected_stages.items():
            self.assertEqual(stage_map[f"d{days:02d}-v1.0.md"], exp_stage)

        # Valid 90d single file passes
        gdir = v / "projects" / "cold-r2-pass"
        gdir.mkdir()
        (gdir / "doc-v1.0.md").write_text("接替日期: 2026-09-27\n后续批次: B-90\n", encoding="utf-8")
        out_g = self.work / "plan-r2-pass.json"
        p_g, c_g = run_archive_plan(
            str(v), "projects/cold-r2-pass", str(out_g), today_str="2026-12-26", media_id="DISK-01", copy_verified=True
        )
        self.assertEqual(c_g, 0, p_g)
        self.assertEqual(p_g["status"], PASS)
        self.assertFalse(p_g["can_move"])

    def test_archive_plan_full_body_conflict_scan_after_8192_bytes(self) -> None:
        v = self.work / "arch-r3-vault"
        (v / "projects" / "alpha").mkdir(parents=True)
        (v / "AI-INDEX.md").write_text(
            "| Alpha | 拆分 | [README](projects/alpha/README.md) | [CURRENT](projects/alpha/CURRENT.md) |\n",
            encoding="utf-8",
        )
        (v / "projects" / "alpha" / "README.md").write_text("Alpha\n", encoding="utf-8")
        (v / "projects" / "alpha" / "CURRENT.md").write_text("Current\n", encoding="utf-8")

        filler = ("x" * 8300) + "\n"
        conflict_cases = [
            (
                "late-date-conflict",
                "doc-v1.0.md",
                "接替日期: 2026-01-01\n后续批次: B1\n" + filler + "接替日期: 2027-01-01\n",
                "CONFLICTING_DATE_BASIS",
            ),
            (
                "late-batch-conflict",
                "doc-v1.0.md",
                "接替日期: 2026-01-01\n后续批次: B1\n" + filler + "后续批次: B2\n",
                "CONFLICTING_BATCH_METADATA",
            ),
            (
                "late-successor-conflict",
                "temp-card-01.md",
                "接替日期: 2026-01-01\n直接接替: B1\n" + filler + "直接接替: B2\n",
                "CONFLICTING_SUCCESSION_METADATA",
            ),
        ]
        for case_name, fname, body, exp_issue in conflict_cases:
            cdir = v / "projects" / f"cold-r3-{case_name}"
            cdir.mkdir()
            (cdir / fname).write_text(body, encoding="utf-8")
            out_p = self.work / f"plan-r3-{case_name}.json"
            p_res, code = run_archive_plan(
                str(v),
                f"projects/cold-r3-{case_name}",
                str(out_p),
                today_str="2026-12-26",
                media_id="DISK-01",
                copy_verified=True,
            )
            self.assertEqual(code, 1, (case_name, p_res))
            self.assertEqual(p_res["status"], UNKNOWN, (case_name, p_res))
            self.assertEqual(p_res["reason"], "INSUFFICIENT_COLD_ARCHIVE_EVIDENCE", (case_name, p_res))
            self.assertFalse(p_res["can_move"], case_name)
            self.assertIn(exp_issue, p_res["evidence_issues"], (case_name, p_res))
            plan_doc = json.loads(out_p.read_text(encoding="utf-8"))
            self.assertFalse(plan_doc["can_move"], case_name)
            self.assertTrue(all(it["can_move"] is False for it in plan_doc["items"]), case_name)

        # Same-length non-conflicting positive control
        ok_dir = v / "projects" / "cold-r3-ok"
        ok_dir.mkdir()
        (ok_dir / "doc-v1.0.md").write_text("接替日期: 2026-01-01\n后续批次: B1\n" + filler, encoding="utf-8")
        (ok_dir / "temp-card-01.md").write_text("接替日期: 2026-01-01\n直接接替: B1\n" + filler, encoding="utf-8")
        out_ok = self.work / "plan-r3-ok.json"
        p_ok, c_ok = run_archive_plan(
            str(v),
            "projects/cold-r3-ok",
            str(out_ok),
            today_str="2026-12-26",
            media_id="DISK-01",
            copy_verified=True,
        )
        self.assertEqual(c_ok, 0, p_ok)
        self.assertEqual(p_ok["status"], PASS)
        self.assertEqual(p_ok["evidence_issues"], [])
        self.assertFalse(p_ok["can_move"])
        plan_ok = json.loads(out_ok.read_text(encoding="utf-8"))
        self.assertFalse(plan_ok["can_move"])
        self.assertTrue(all(it["can_move"] is False for it in plan_ok["items"]))

        # Undecodable bytes after 8192 bytes must fail closed
        bad_dir = v / "projects" / "cold-r3-undecodable"
        bad_dir.mkdir()
        (bad_dir / "doc-v1.0.md").write_bytes(
            "接替日期: 2026-01-01\n后续批次: B1\n".encode("utf-8") + filler.encode("ascii") + b"\xff\xfe\n"
        )
        out_bad = self.work / "plan-r3-undecodable.json"
        p_bad, c_bad = run_archive_plan(
            str(v),
            "projects/cold-r3-undecodable",
            str(out_bad),
            today_str="2026-12-26",
            media_id="DISK-01",
            copy_verified=True,
        )
        self.assertEqual(c_bad, 1, p_bad)
        self.assertEqual(p_bad["status"], UNKNOWN)
        self.assertEqual(p_bad["reason"], "INSUFFICIENT_COLD_ARCHIVE_EVIDENCE")
        self.assertIn("UNDECODABLE_TEXT", p_bad["evidence_issues"])
        self.assertFalse(p_bad["can_move"])
        plan_bad = json.loads(out_bad.read_text(encoding="utf-8"))
        self.assertFalse(plan_bad["can_move"])
        self.assertTrue(all(it["can_move"] is False for it in plan_bad["items"]))

    def test_locks_interrupted_enum_and_cli_smoke(self) -> None:
        # Non-Windows returns UNKNOWN
        with mock.patch("ops.locks.os.name", "posix"):
            p_nw, c_nw = run_check_locks()
            self.assertEqual(c_nw, 1)
            self.assertEqual(p_nw["status"], UNKNOWN)
            self.assertEqual(p_nw["reason"], "UNSUPPORTED_PLATFORM")
            self.assertFalse(p_nw["directory_lock_verified"])

        if os.name == "nt":
            # Review #8: Process32NextW returns 0 with last_error=5 (NOT ERROR_NO_MORE_FILES=18) -> UNKNOWN
            import ctypes

            class _FakeKernel:
                def __init__(self, end_err: int) -> None:
                    self._end_err = end_err
                    self.closed = False
                    self.CreateToolhelp32Snapshot = mock.Mock(return_value=42)
                    self.Process32FirstW = mock.Mock(return_value=1)
                    self.Process32NextW = mock.Mock(side_effect=self._next)
                    self.CloseHandle = mock.Mock(side_effect=self._close)

                def _next(self, *_a: object) -> int:
                    ctypes.set_last_error(self._end_err)
                    return 0

                def _close(self, *_a: object) -> int:
                    self.closed = True
                    return 1

            fake_err = _FakeKernel(5)
            with mock.patch.object(ctypes, "WinDLL", return_value=fake_err):
                p_int, c_int = run_check_locks()
            self.assertTrue(fake_err.closed)
            self.assertEqual(c_int, 1)
            self.assertEqual(p_int["status"], UNKNOWN)
            self.assertEqual(p_int["reason"], "SNAPSHOT_FAILED")
            self.assertIsNone(p_int["counts"])
            self.assertFalse(p_int["directory_lock_verified"])

            # Normal end (ERROR_NO_MORE_FILES=18) succeeds
            fake_ok = _FakeKernel(18)
            with mock.patch.object(ctypes, "WinDLL", return_value=fake_ok):
                p_ok, c_ok = run_check_locks()
            self.assertTrue(fake_ok.closed)
            self.assertEqual(c_ok, 0)
            self.assertEqual(p_ok["status"], PASS)
            self.assertFalse(p_ok["directory_lock_verified"])

            # Real Windows snapshot
            p_real, c_real = run_check_locks()
            self.assertEqual(c_real, 0, p_real)
            self.assertIn(p_real["status"], (PASS, WARN))
            self.assertFalse(p_real["directory_lock_verified"])
            self.assertTrue(p_real["manual_confirmation_required"])
            self.assertEqual(set(p_real["counts"].keys()), set(WATCHED_PROCESSES))  # type: ignore[union-attr]

        # CLI smoke checks (including project-relative file)
        proc_ru = _run_cli("read-user", "--root", str(self.vault))
        self.assertEqual(proc_ru.returncode, 0, proc_ru.stderr)
        self.assertNotIn(self.l2_sentinel, proc_ru.stdout + proc_ru.stderr)

        proc_cl = _run_cli("check-locks", "--json")
        self.assertEqual(proc_cl.returncode, 0, proc_cl.stderr)
        cl_json = json.loads(proc_cl.stdout)
        self.assertFalse(cl_json["directory_lock_verified"])
        self.assertNotIn("pid", proc_cl.stdout.casefold())

        proc_ol = _run_cli("outline", "--root", str(self.vault), "--project", "community", "--file", "README.md")
        self.assertEqual(proc_ol.returncode, 0, proc_ol.stderr)

        proc_ao = _run_cli("archive-old", "--root", str(self.vault), "--target", "projects/community/README.md")
        self.assertEqual(proc_ao.returncode, 1)
        self.assertFalse(json.loads(proc_ao.stdout)["can_move"])


if __name__ == "__main__":
    unittest.main()
